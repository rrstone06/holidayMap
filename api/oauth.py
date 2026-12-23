"""OAuth 2.1 for the admin agent's MCP connector (/mcp).

Claude registers itself as a client, the admin signs in with Google through the usual /auth/callback, and only
accounts in admin_users get a code, after they agree on a page that says what Claude
may do. Codes need PKCE (S256). Tokens are random strings; only their hashes are stored.
"""
import base64
import hashlib
import secrets
import time
from typing import Annotated
from urllib.parse import urlencode, urlparse

from fastapi import APIRouter, Body, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse

from api.auth import on_login, start_login
from api.deps import GoogleUser, write_limit
from api.templating import message, templates
from shared import config, db

router = APIRouter()
ACCESS_TTL, REFRESH_TTL, CODE_TTL = 3600, 30 * 86400, 300
CONSENT_TTL = 600
SCOPE = "admin"


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def issuer() -> str:
    return config.public_url()


def resource() -> str:
    return f"{issuer()}/mcp"


def resource_metadata_url() -> str:
    return f"{issuer()}/.well-known/oauth-protected-resource"


def redirect_allowed(uri: str) -> bool:
    """Claude's own callback hosts only, so a stranger who registers a client can't receive codes."""
    try:
        p = urlparse(uri)
    except ValueError:
        return False
    if p.fragment or not p.hostname:
        return False
    hosts = [h.strip().lower() for h in config.get("MCP_REDIRECT_HOSTS", "claude.ai,claude.com").split(",") if h.strip()]
    if p.scheme == "https" and any(p.hostname == h or p.hostname.endswith(f".{h}") for h in hosts):
        return True
    local = config.get("MCP_ALLOW_LOCALHOST") == "1" and p.hostname in ("localhost", "127.0.0.1")
    return local and p.scheme in ("http", "https")


def _with_query(uri: str, params: dict) -> str:
    return f"{uri}{'&' if '?' in uri else '?'}{urlencode(params)}"


def _error(code: str, description: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": code, "error_description": description}, status,
                        headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


# ---------- Discovery ----------

@router.get("/.well-known/oauth-protected-resource")
@router.get("/.well-known/oauth-protected-resource/mcp")
def protected_resource():
    return {"resource": resource(), "authorization_servers": [issuer()], "bearer_methods_supported": ["header"],
            "scopes_supported": [SCOPE], "resource_name": "Holiday Map admin"}


@router.get("/.well-known/oauth-authorization-server")
def authorization_server():
    base = issuer()
    return {"issuer": base, "authorization_endpoint": f"{base}/oauth/authorize", "token_endpoint": f"{base}/oauth/token",
            "registration_endpoint": f"{base}/oauth/register", "revocation_endpoint": f"{base}/oauth/revoke",
            "response_types_supported": ["code"], "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"], "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": [SCOPE]}


# ---------- Registration ----------

@router.post("/oauth/register", dependencies=[write_limit])
def register(body: Annotated[dict, Body()]):
    uris = body.get("redirect_uris")
    if not isinstance(uris, list) or not uris or len(uris) > 5 or not all(isinstance(u, str) and len(u) < 500 for u in uris):
        return _error("invalid_redirect_uri", "Give one to five redirect_uris.")
    if not all(redirect_allowed(u) for u in uris):
        return _error("invalid_redirect_uri", "Only Claude's callback addresses can register.")
    name = str(body.get("client_name") or "")[:100] or None
    client_id = f"hm_{secrets.token_urlsafe(18)}"
    with db.connection() as conn:
        conn.execute("INSERT INTO oauth_clients (client_id, client_name, redirect_uris) VALUES (%s, %s, %s)",
                     (client_id, name, uris))
    return JSONResponse({"client_id": client_id, "client_name": name, "redirect_uris": uris,
                         "token_endpoint_auth_method": "none", "grant_types": ["authorization_code", "refresh_token"],
                         "response_types": ["code"]}, 201)


# ---------- Authorization ----------

@router.get("/oauth/authorize", dependencies=[write_limit])
def authorize(request: Request, client_id: str = "", redirect_uri: str = "", response_type: str = "", state: str = "",
              code_challenge: str = "", code_challenge_method: str = "", scope: str = ""):
    with db.connection() as conn:
        client = conn.execute("SELECT redirect_uris FROM oauth_clients WHERE client_id = %s", (client_id,)).fetchone()
    # Before the redirect URI is known to be good, errors are shown here, never sent to it.
    if not client or redirect_uri not in client["redirect_uris"]:
        return message(request, "Can't connect",
                       "This connector isn't registered for that address. Remove it in Claude and add it again.", 400)

    def back(**params) -> RedirectResponse:
        return RedirectResponse(_with_query(redirect_uri, {**params, "state": state}), 303)
    if len(state) > 1000:  # it travels in the session cookie
        return message(request, "Can't connect", "The request is too long.", 400)
    if response_type != "code":
        return back(error="unsupported_response_type")
    if code_challenge_method != "S256" or not 43 <= len(code_challenge) <= 128:
        return back(error="invalid_request", error_description="PKCE with S256 is required.")
    return start_login(request, "mcp", client_id=client_id, redirect_uri=redirect_uri, state=state, challenge=code_challenge)


@on_login("mcp")
def _finish_login(request: Request, user: GoogleUser, data: dict):
    with db.connection() as conn:
        admin = conn.execute("""UPDATE admin_users SET google_sub = %s WHERE lower(email) = %s
                                AND (google_sub IS NULL OR google_sub = %s) RETURNING email""",
                             (user.sub, user.email, user.sub)).fetchone()
        if not admin:
            return message(request, "Not an admin account", f"{user.email} can't connect the admin agent.", 403)
    client = _client_name(data["client_id"])
    # Being signed in to Google isn't consent: a stranger's link must not connect their Claude with one click.
    grant = {**data, "email": admin["email"], "sub": user.sub, "csrf": secrets.token_urlsafe(24), "at": int(time.time())}
    request.session["mcp_grant"] = grant
    return templates.TemplateResponse(request, "consent.html", {"client": client, "email": admin["email"], "csrf": grant["csrf"]},
                                      headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


def _client_name(client_id: str) -> str:
    with db.connection() as conn:
        row = conn.execute("SELECT client_name FROM oauth_clients WHERE client_id = %s", (client_id,)).fetchone()
    return (row and row["client_name"]) or "An app"


@router.post("/oauth/consent", dependencies=[write_limit])
def consent(request: Request, csrf_token: Annotated[str, Form()] = ""):
    grant = request.session.pop("mcp_grant", None)
    if (not grant or not secrets.compare_digest(grant["csrf"].encode(), csrf_token.encode())
            or time.time() - grant["at"] > CONSENT_TTL):
        return message(request, "Can't connect", "This page expired. Start again from Claude.", 400)
    code = secrets.token_urlsafe(32)
    with db.connection() as conn:
        if not _still_admin(conn, grant["email"], grant["sub"]):
            return message(request, "Not an admin account", "This account can't connect the admin agent.", 403)
        conn.execute("DELETE FROM oauth_codes WHERE expires_at < now() - interval '1 day'")
        conn.execute("""INSERT INTO oauth_codes
                            (code_hash, client_id, redirect_uri, code_challenge, email, google_sub, expires_at)
                        VALUES (%s, %s, %s, %s, %s, %s, now() + make_interval(secs => %s))""",
                     (_hash(code), grant["client_id"], grant["redirect_uri"], grant["challenge"], grant["email"], grant["sub"],
                      CODE_TTL))
    return RedirectResponse(_with_query(grant["redirect_uri"], {"code": code, "state": grant["state"]}), 303)


# ---------- Tokens ----------

def _issue(conn, client_id: str, email: str, sub: str) -> JSONResponse:
    access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    for token, kind, ttl in ((access, "access", ACCESS_TTL), (refresh, "refresh", REFRESH_TTL)):
        conn.execute("""INSERT INTO oauth_tokens (token_hash, kind, client_id, email, google_sub, expires_at)
                        VALUES (%s, %s, %s, %s, %s, now() + make_interval(secs => %s))""",
                     (_hash(token), kind, client_id, email, sub, ttl))
    conn.execute("DELETE FROM oauth_tokens WHERE expires_at < now() - interval '1 day'")
    return JSONResponse({"access_token": access, "token_type": "Bearer", "expires_in": ACCESS_TTL,
                         "refresh_token": refresh, "scope": SCOPE}, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


def _still_admin(conn, email: str, sub: str) -> bool:
    return bool(conn.execute("SELECT 1 FROM admin_users WHERE email = %s AND google_sub = %s", (email, sub)).fetchone())


@router.post("/oauth/token", dependencies=[write_limit])
def token(grant_type: Annotated[str, Form()], client_id: Annotated[str, Form()] = "", code: Annotated[str, Form()] = "",
          redirect_uri: Annotated[str, Form()] = "", code_verifier: Annotated[str, Form()] = "",
          refresh_token: Annotated[str, Form()] = ""):
    with db.connection() as conn, conn.transaction():
        if grant_type == "authorization_code":
            row = conn.execute("""UPDATE oauth_codes SET used_at = now()
                                  WHERE code_hash = %s AND used_at IS NULL AND expires_at > now() RETURNING *""",
                               (_hash(code),)).fetchone()
            if not row or row["client_id"] != client_id or row["redirect_uri"] != redirect_uri:
                return _error("invalid_grant", "The code is wrong, used or expired.")
            challenge = base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode()).digest()).rstrip(b"=").decode()
            if not secrets.compare_digest(challenge, row["code_challenge"]):
                return _error("invalid_grant", "PKCE check failed.")
            if not _still_admin(conn, row["email"], row["google_sub"]):
                return _error("invalid_grant", "This account is no longer an admin.")
            return _issue(conn, client_id, row["email"], row["google_sub"])
        if grant_type == "refresh_token":
            # Rotation: each refresh token works once.
            row = conn.execute("""UPDATE oauth_tokens SET revoked_at = now()
                                  WHERE token_hash = %s AND kind = 'refresh' AND revoked_at IS NULL AND expires_at > now()
                                  RETURNING *""", (_hash(refresh_token),)).fetchone()
            if not row or row["client_id"] != client_id:
                return _error("invalid_grant", "The refresh token is wrong, used or expired.")
            if not _still_admin(conn, row["email"], row["google_sub"]):
                return _error("invalid_grant", "This account is no longer an admin.")
            return _issue(conn, client_id, row["email"], row["google_sub"])
    return _error("unsupported_grant_type", "Use authorization_code or refresh_token.")


@router.post("/oauth/revoke", dependencies=[write_limit])
def revoke(token: Annotated[str, Form()] = ""):
    with db.connection() as conn:
        conn.execute("UPDATE oauth_tokens SET revoked_at = now() WHERE token_hash = %s AND revoked_at IS NULL", (_hash(token),))
    return JSONResponse({}, 200)


# ---------- Checking a bearer token ----------

class Unauthorized(Exception):
    pass


def bearer_admin(request: Request) -> str:
    """The admin email behind a valid access token. Removing someone from admin_users cuts them off at once."""
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not value:
        raise Unauthorized
    with db.connection() as conn:
        row = conn.execute("""SELECT t.email FROM oauth_tokens t JOIN admin_users a
                              ON a.email = t.email AND a.google_sub = t.google_sub
                              WHERE t.token_hash = %s AND t.kind = 'access' AND t.revoked_at IS NULL AND t.expires_at > now()""",
                           (_hash(value.strip()),)).fetchone()
    if not row:
        raise Unauthorized
    return row["email"]


def unauthorized_response() -> JSONResponse:
    return JSONResponse({"error": "invalid_token", "error_description": "Connect the admin agent again."}, 401,
                        headers={"WWW-Authenticate": f'Bearer resource_metadata="{resource_metadata_url()}"'})

