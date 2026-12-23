"""Public writes: nominations, opt-outs, claims, reports."""
import hashlib
import logging
import secrets
from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field, ValidationError, model_validator

from api.auth import on_login, start_login
from api.deps import (GoogleUser, account_hash, device_hash, email_limit, google_user, optional_google_user, read_limit,
                      stored_photo, write_limit)
from api.templating import templates
from shared import config, db, listings, mail
from shared.geocode import GeocoderDown

log = logging.getLogger("api")
router = APIRouter()
LINK_HOURS = 48
AddressText = Annotated[str, Field(min_length=5, max_length=200)]
User = Annotated[GoogleUser, Depends(google_user)]


def _typed(conn, raw: str):
    try:
        return listings.parse_typed(conn, raw)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e


def _resolved(conn, raw: str):
    _typed(conn, raw)
    try:
        return listings.resolve_typed(conn, raw)
    except GeocoderDown as e:
        raise HTTPException(503, "Address lookup is unavailable. Try again shortly.") from e


@router.post("/nominations", status_code=201, dependencies=[write_limit])
def nominate(user: User, season: Annotated[Literal["christmas", "halloween"], Form()],
             address: Annotated[str, Form(min_length=5, max_length=200)],
             notes: Annotated[str, Form(max_length=1000)] = "", photo: Annotated[UploadFile | None, File()] = None):
    with db.connection() as conn:
        _typed(conn, address)
        event = listings.current_event(conn, season)
    if not event:
        raise HTTPException(409, "That season is not open yet.")
    with stored_photo(photo) as key, db.connection() as conn:
        row = conn.execute("""INSERT INTO nominations (event_id, address_raw, notes, photo_url, submitter_email,
                                                       submitter_google_sub)
                              VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""",
                           (event["id"], address, notes or None, key, user.email, user.sub)).fetchone()
    return {"id": row["id"], "status": "pending"}


def _nominate_page(request: Request, status: int = 200, **context) -> HTMLResponse:
    with db.connection() as conn:
        open_now = [e for s in ("christmas", "halloween") if (e := listings.current_event(conn, s))]
    seasons = [e["season"] for e in sorted(open_now, key=lambda e: e["starts_on"])]
    context |= {"person": request.session.get("visitor"), "seasons": seasons}
    return templates.TemplateResponse(request, "nominate.html", context, status_code=status,
                                      headers={"Referrer-Policy": "same-origin", "Cache-Control": "no-store"})


def _visitor(request: Request, csrf_token: Annotated[str, Form()] = "") -> GoogleUser:
    person = request.session.get("visitor")
    if not person:
        raise HTTPException(401, "Sign in first.")
    if not secrets.compare_digest(person["csrf"].encode(), csrf_token.encode()):
        raise HTTPException(403, "This page is out of date. Reload it and try again.")
    return GoogleUser(person["sub"], person["email"])


@router.get("/nominate", response_class=HTMLResponse, dependencies=[read_limit])
def nominate_form(request: Request):
    return _nominate_page(request)


@router.get("/nominate/login", dependencies=[write_limit])
def nominate_login(request: Request):
    return start_login(request, "nominate")


@on_login("nominate")
def _nominator(request: Request, user: GoogleUser, _: dict) -> RedirectResponse:
    request.session["visitor"] = {"email": user.email, "sub": user.sub, "csrf": secrets.token_urlsafe(24)}
    return RedirectResponse("/nominate", 303)


@router.post("/nominate/logout", dependencies=[write_limit])
def nominate_logout(request: Request, _: Annotated[GoogleUser, Depends(_visitor)]):
    request.session.pop("visitor")
    return RedirectResponse("/nominate", 303)


@router.post("/nominate", response_class=HTMLResponse, dependencies=[write_limit])
def nominate_send(request: Request, user: Annotated[GoogleUser, Depends(_visitor)],
                  season: Annotated[Literal["christmas", "halloween"], Form()],
                  address: Annotated[str, Form(max_length=200)] = "",
                  notes: Annotated[str, Form(max_length=1000)] = "", photo: Annotated[UploadFile | None, File()] = None):
    try:
        nominate(user, season, address, notes, photo)
    except HTTPException as e:
        return _nominate_page(request, e.status_code, error=e.detail, address=address, season=season, notes=notes)
    return _nominate_page(request, sent=True)


# ---------- Opt-out ----------

class OptOutIn(BaseModel):
    address: AddressText


class OptOutLinkIn(OptOutIn):
    email: str = Field(pattern=r"^[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+$", max_length=254)


@router.post("/opt-out", dependencies=[write_limit])
def opt_out(body: OptOutIn, user: User):
    with db.connection() as conn:
        _typed(conn, body.address)
        listings.opt_out(conn, body.address, user.email, google_sub=user.sub)
    return {"status": "opted_out"}


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _send_link(email: str, link: str) -> None:
    try:
        mail.send_opt_out_link(email, link, LINK_HOURS)
    except (httpx.HTTPError, config.MissingConfig) as e:
        log.error("opt-out email failed: %s", type(e).__name__)


@router.post("/opt-out/link", status_code=202, dependencies=[email_limit])
def opt_out_link(body: OptOutLinkIn, tasks: BackgroundTasks):
    _request_link(body, tasks)
    return {"status": "email_sent"}


def _request_link(body: OptOutLinkIn, tasks: BackgroundTasks) -> None:
    """For homeowners without Google. Nothing is blocked until the link is confirmed."""
    token = secrets.token_urlsafe(32)
    with db.connection() as conn, conn.transaction():
        _typed(conn, body.address)
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(lower(%s), 1))", (body.email,))
        recent = conn.execute("""SELECT count(*) AS n FROM opt_out_links WHERE lower(email) = lower(%s)
                                 AND created_at > now() - interval '1 day'""", (body.email,)).fetchone()["n"]
        if recent >= 5:  # don't let this endpoint flood someone's inbox
            raise HTTPException(429, "Too many links sent to that address today.")
        conn.execute("""INSERT INTO opt_out_links (token_hash, address_raw, email, expires_at)
                        VALUES (%s, %s, %s, now() + make_interval(hours => %s))""",
                     (_hash(token), body.address, body.email, LINK_HOURS))
    tasks.add_task(_send_link, body.email, f"{config.public_url()}/opt-out/confirm?token={token}")


def _page(request: Request, status: int = 200, **context) -> HTMLResponse:
    return templates.TemplateResponse(request, "opt_out.html", context, status_code=status,
                                      headers={"Referrer-Policy": "no-referrer", "Cache-Control": "no-store"})


@router.get("/opt-out", response_class=HTMLResponse, dependencies=[read_limit])
def opt_out_form(request: Request):
    return _page(request, state="form")


@router.post("/opt-out/google", response_class=HTMLResponse, dependencies=[write_limit])
def opt_out_google(request: Request, address: Annotated[str, Form(max_length=200)] = ""):
    with db.connection() as conn:
        try:
            listings.parse_typed(conn, address)
        except ValueError as e:
            return _page(request, 422, state="form", error=str(e), address=address)
    return start_login(request, "opt_out", address=address)


@on_login("opt_out")
def _finish_google(request: Request, user: GoogleUser, data: dict) -> HTMLResponse:
    with db.connection() as conn:
        listings.opt_out(conn, data["address"], user.email, google_sub=user.sub)
    return _page(request, state="done", address=data["address"])


@router.post("/opt-out/email", response_class=HTMLResponse, dependencies=[email_limit])
def opt_out_email(request: Request, tasks: BackgroundTasks, address: Annotated[str, Form(max_length=200)] = "",
                  email: Annotated[str, Form(max_length=254)] = ""):
    form = {"state": "form", "address": address, "email": email}
    try:
        _request_link(OptOutLinkIn(address=address, email=email.strip()), tasks)
    except ValidationError as e:
        wanted = {"email": "your email address", "address": "a full street address"}[e.errors()[0]["loc"][0]]
        return _page(request, 422, **form, error=f"Enter {wanted}.")
    except HTTPException as e:
        return _page(request, e.status_code, **form, error=e.detail)
    return _page(request, state="sent", email=email.strip())


LIVE_LINK = "SELECT * FROM opt_out_links WHERE token_hash = %s AND used_at IS NULL AND expires_at > now()"


@router.get("/opt-out/confirm", response_class=HTMLResponse, dependencies=[write_limit])
def opt_out_page(request: Request, token: str = ""):
    """Shows a button. Mail scanners open links, so a GET must not confirm anything."""
    with db.connection() as conn:
        row = conn.execute(LIVE_LINK, (_hash(token),)).fetchone()
    if not row:
        return _page(request, 410, state="expired")
    return _page(request, state="ask", address=row["address_raw"], token=token)


@router.post("/opt-out/confirm", response_class=HTMLResponse, dependencies=[write_limit])
def opt_out_confirm(request: Request, token: Annotated[str, Form()]):
    with db.connection() as conn, conn.transaction():
        row = conn.execute(LIVE_LINK + " FOR UPDATE", (_hash(token),)).fetchone()
        if not row:
            return _page(request, 410, state="expired")
        listings.opt_out(conn, row["address_raw"], row["email"], token_hash=row["token_hash"])
        conn.execute("UPDATE opt_out_links SET used_at = now() WHERE token_hash = %s", (row["token_hash"],))
    return _page(request, state="done", address=row["address_raw"])


# ---------- Claims ----------

@router.post("/claims", status_code=201, dependencies=[write_limit])
def claim(user: User, address: Annotated[str, Form(min_length=5, max_length=200)],
          photo: Annotated[UploadFile, File()]):
    with db.connection() as conn:
        r = _resolved(conn, address)
        try:
            place = listings.upsert_place(conn, "house", f"{r.best.line.title()}, {r.best.city.title()}, {r.best.state}", r)
        except listings.NotListable as e:
            raise HTTPException(422, "That address isn't in an area we cover yet.") from e
    with stored_photo(photo) as key, db.connection() as conn:
        row = conn.execute("""INSERT INTO claims (place_id, email, google_sub, photo_url)
                              VALUES (%s, %s, %s, %s) RETURNING id""", (place, user.email, user.sub, key)).fetchone()
    return {"id": row["id"], "status": "pending"}


# ---------- Reports ----------

class ReportIn(BaseModel):
    """A show by its public id; a house by its block, plus the address when the block has more than one display."""
    show_id: int | None = None
    block_id: int | None = None
    season: Literal["christmas", "halloween"] | None = None
    address: AddressText | None = None
    reason: Literal["not_decorated", "wrong_location", "privacy", "show_canceled", "other"]
    notes: str = Field("", max_length=1000)

    @model_validator(mode="after")
    def one_target(self):
        if (self.show_id is None) == (self.block_id is None and self.address is None):
            raise ValueError("send show_id, or block_id and/or address")
        return self


@router.post("/reports", status_code=202, dependencies=[write_limit])
def report(body: ReportIn, request: Request, user: Annotated[GoogleUser | None, Depends(optional_google_user)]):
    """A signed-in privacy report hides the listing at once; an anonymous one counts toward the threshold."""
    device = device_hash(request)
    with db.connection() as conn, conn.transaction():
        for listing_id in _report_targets(conn, body):
            if user:  # signing in replaces this device's anonymous report, so one person still counts once
                conn.execute("""DELETE FROM reports WHERE listing_id = %s AND reporter_hash = %s
                                AND reporter_google_sub IS NULL AND review = 'pending'""", (listing_id, device))
            conn.execute("""INSERT INTO reports (listing_id, reason, notes, reporter_hash, reporter_google_sub)
                            VALUES (%s, %s, %s, %s, %s) ON CONFLICT (listing_id, reporter_hash) DO NOTHING""",
                         (listing_id, body.reason, body.notes or None, account_hash(user.sub) if user else device,
                          user.sub if user else None))
    # Same answer either way, so a report can't be used to test whether an address is listed.
    return {"status": "received"}


def _report_targets(conn, body: ReportIn) -> list[int]:
    if body.show_id is not None:
        rows = conn.execute("SELECT id FROM visible_listings WHERE id = %s AND kind <> 'house_display'", (body.show_id,))
        return [r["id"] for r in rows]
    query = """SELECT id FROM visible_listings WHERE kind = 'house_display'
               AND (%(season)s::text IS NULL OR season::text = %(season)s)"""
    if body.address:
        typed = _typed(conn, body.address)
        try:
            keys = listings.resolve_typed(conn, body.address).keys
        except GeocoderDown:
            keys = [typed.key]  # a privacy report must not wait for the geocoder
        rows = conn.execute(query + " AND place_id IN (SELECT id FROM places WHERE address_norm = ANY(%(keys)s))",
                            {"season": body.season, "keys": keys})
        return [r["id"] for r in rows]
    ids = [r["id"] for r in conn.execute(query + " AND block_id = %(block)s", {"season": body.season, "block": body.block_id})]
    if len(ids) > 1:
        raise HTTPException(422, "This block has several displays. Add the address you're reporting.")
    return ids
