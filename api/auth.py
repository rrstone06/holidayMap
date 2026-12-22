"""Google sign-in for pages served here. Every flow returns to /auth/callback; the session remembers which one it was."""
import secrets
from collections.abc import Callable
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import RedirectResponse

from api.deps import GoogleUser, verify_google, write_limit
from api.templating import message
from shared import config

router = APIRouter()
# purpose -> handler(request, user, data)
_handlers: dict[str, Callable[[Request, GoogleUser, dict], Response]] = {}


def on_login(purpose: str):
    def register(fn):
        _handlers[purpose] = fn
        return fn
    return register


def _redirect_uri() -> str:
    return f"{config.public_url()}/auth/callback"


def start_login(request: Request, purpose: str, **data) -> RedirectResponse:
    state = secrets.token_urlsafe(24)
    query = urlencode({"client_id": config.require("GOOGLE_CLIENT_ID"), "redirect_uri": _redirect_uri(), "response_type": "code",
                       "scope": "openid email", "state": state, "prompt": "select_account"})
    request.session["login"] = {"state": state, "purpose": purpose, "data": data}
    return RedirectResponse(f"https://accounts.google.com/o/oauth2/v2/auth?{query}", 303)


@router.get("/auth/callback", dependencies=[write_limit])
def callback(request: Request, code: str = "", state: str = ""):
    login = request.session.pop("login", None)
    if not login or not code or not secrets.compare_digest(login["state"].encode(), state.encode()):
        return message(request, "Sign-in didn't finish", "It expired or was canceled. Go back and try again.", 400)
    try:
        resp = httpx.post("https://oauth2.googleapis.com/token", timeout=20, data={
            "code": code, "client_id": config.require("GOOGLE_CLIENT_ID"), "redirect_uri": _redirect_uri(),
            "client_secret": config.require("GOOGLE_CLIENT_SECRET"), "grant_type": "authorization_code"})
        resp.raise_for_status()
        user = verify_google(resp.json()["id_token"])
    except httpx.HTTPError:
        return message(request, "Google sign-in failed", "Go back and try again.", 502)
    except HTTPException as e:
        return message(request, "Google sign-in failed", e.detail, e.status_code)
    return _handlers[login["purpose"]](request, user, login["data"])
