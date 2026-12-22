"""Shared request helpers: client address, rate limits, Google sign-in, photo uploads."""
import hashlib
import hmac
import io
import logging
import threading
import time
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass

import google.auth.exceptions
import google.auth.transport.requests
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import Depends, Header, HTTPException, Request, UploadFile
from google.oauth2 import id_token
from PIL import Image, ImageOps, UnidentifiedImageError

from shared import config, storage

log = logging.getLogger("api")
MAX_PHOTO = 5 * 1024 * 1024
MAX_PIXELS = 50_000_000
_google = google.auth.transport.requests.Request()


def client_ip(request: Request) -> str:
    """Railway's edge sets X-Real-IP. Elsewhere the header could be forged, so it is ignored."""
    if config.get("RAILWAY_ENVIRONMENT_ID"):
        return request.headers.get("x-real-ip", "") or request.client.host
    return request.client.host if request.client else "unknown"


def device_hash(request: Request) -> str:
    return _keyed_hash(f"{client_ip(request)}|{request.headers.get('user-agent', '')}")


def account_hash(sub: str) -> str:
    return _keyed_hash(f"google:{sub}")


def _keyed_hash(message: str) -> str:
    """Keyed, because a plain hash of an IP address can be reversed by trying them all."""
    return hmac.new(config.require("SESSION_SECRET").encode(), message.encode(), hashlib.sha256).hexdigest()


class RateLimit:
    """Fixed window per client, in memory: the API runs as one replica."""
    _hits: dict[tuple, int] = defaultdict(int)
    _lock = threading.Lock()

    def __init__(self, name: str, limit: int, seconds: int = 60):
        self.name, self.limit, self.seconds = name, limit, seconds

    def __call__(self, request: Request) -> None:
        now = int(time.time())
        key = (self.name, client_ip(request), now // self.seconds, self.seconds)
        with self._lock:
            if len(self._hits) > 50_000:
                for k in [k for k in self._hits if (k[2] + 1) * k[3] <= now]:
                    del self._hits[k]
            self._hits[key] += 1
            over = self._hits[key] > self.limit
        if over:
            raise HTTPException(429, "Too many requests. Try again shortly.",
                                headers={"Retry-After": str(self.seconds - now % self.seconds)})


read_limit = Depends(RateLimit("read", 120))
write_limit = Depends(RateLimit("write", 10))
email_limit = Depends(RateLimit("email", 5, 3600))


@dataclass(frozen=True)
class GoogleUser:
    sub: str
    email: str


def verify_google(token: str) -> GoogleUser:
    try:
        claims = id_token.verify_oauth2_token(token, _google, config.require("GOOGLE_CLIENT_ID"))
    except google.auth.exceptions.TransportError as e:
        raise HTTPException(503, "Google sign-in is unavailable. Try again shortly.") from e
    except (ValueError, google.auth.exceptions.GoogleAuthError) as e:
        raise HTTPException(401, "Sign in with Google again.") from e
    if not claims.get("email_verified") or not claims.get("email"):
        raise HTTPException(401, "Your Google email is not verified.")
    return GoogleUser(claims["sub"], claims["email"].lower())


def google_user(authorization: str = Header("")) -> GoogleUser:
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(401, "Sign in with Google.", headers={"WWW-Authenticate": "Bearer"})
    return verify_google(token)


def optional_google_user(authorization: str = Header("")) -> GoogleUser | None:
    """No header means anonymous. A bad token is still refused, so nobody thinks they are signed in when they aren't."""
    return google_user(authorization) if authorization else None


@contextmanager
def stored_photo(photo: UploadFile | None):
    """Yields the object key of the cleaned photo, or None. If the block fails, the photo is deleted again."""
    if not (photo and photo.filename):
        yield None
        return
    jpeg = _clean(photo)
    try:
        key = storage.put_photo(jpeg)
    except (BotoCoreError, ClientError) as e:
        log.error("photo upload failed: %s", e)
        raise HTTPException(503, "Photo uploads are unavailable. Try again shortly.") from e
    try:
        yield key
    except Exception:
        try:
            storage.delete(key)
        except (BotoCoreError, ClientError) as e:
            log.error("orphaned photo %s: %s", key, e)
        raise


def _clean(photo: UploadFile) -> bytes:
    """Re-encodes as JPEG, which drops EXIF, GPS included."""
    data = photo.file.read(MAX_PHOTO + 1)
    if len(data) > MAX_PHOTO:
        raise HTTPException(413, "Photos can be up to 5 MB.")
    try:
        with Image.open(io.BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as img:
            if img.width * img.height > MAX_PIXELS:
                raise HTTPException(413, "That photo has too many pixels.")
            img = ImageOps.exif_transpose(img).convert("RGB")
            img.thumbnail((1600, 1600))
            clean = Image.new("RGB", img.size)
            clean.paste(img)
            out = io.BytesIO()
            clean.save(out, "JPEG", quality=82)
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as e:
        raise HTTPException(422, "Upload a JPEG, PNG or WebP photo.") from e
    return out.getvalue()
