"""/town: a town signs in with its own email domain, claims its public shows and keeps their times right."""

import datetime as dt
import json
import re
import secrets
from typing import Annotated, Literal
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from api.auth import on_login, start_login
from api.deps import GoogleUser, read_limit, write_limit
from api.templating import message, templates
from shared import db

router = APIRouter(prefix="/town", include_in_schema=False)
# Anyone can have one of these, so they prove nothing about a town.
FREE_MAIL = {
    "gmail.com",
    "googlemail.com",
    "yahoo.com",
    "ymail.com",
    "outlook.com",
    "hotmail.com",
    "live.com",
    "msn.com",
    "aol.com",
    "icloud.com",
    "me.com",
    "mac.com",
    "proton.me",
    "protonmail.com",
    "gmx.com",
    "mail.com",
    "zoho.com",
    "yandex.com",
    "comcast.net",
    "att.net",
    "bellsouth.net",
    "verizon.net",
    "charter.net",
    "sbcglobal.net",
    "cox.net",
    "earthlink.net",
    "fastmail.com",
    "hey.com",
    "duck.com",
    "tutanota.com",
}
FIELDS = ("starts_at", "runs_until", "nightly_hours", "rain_date", "show_status")


def _town(request: Request) -> tuple[dict, dict | None]:
    """The signed-in person and their town, looked up on every request so blocking a domain works at once."""
    person = request.session.get("town")
    if not person:
        raise HTTPException(401, "Sign in first.")
    with db.connection() as conn:
        return person, conn.execute("SELECT * FROM towns WHERE email_domain = %s", (person["domain"],)).fetchone()


def _checked(request: Request, csrf_token: Annotated[str, Form()] = "") -> tuple[dict, dict | None]:
    person, town = _town(request)
    if not secrets.compare_digest(person["csrf"].encode(), csrf_token.encode()):
        raise HTTPException(403, "This page is out of date. Reload it and try again.")
    return person, town


def _approved(found: Annotated[tuple, Depends(_checked)]) -> tuple[dict, dict]:
    if not found[1] or found[1]["status"] != "approved":
        raise HTTPException(403, "This town isn't approved.")
    return found


Checked = Annotated[tuple, Depends(_checked)]
Approved = Annotated[tuple, Depends(_approved)]
# A town's own shows: in its city and state, at a venue, this season.
SHOWS = """FROM listings l JOIN visible_listings v ON v.id = l.id JOIN regions r ON r.id = v.region_id
           WHERE l.kind = 'public_show' AND v.place_kind = 'venue' AND lower(v.city) = lower(%(city)s) AND r.state = %(state)s
             AND (l.town_id IS NULL OR l.town_id = %(town)s)"""


@router.get("", response_class=HTMLResponse, dependencies=[read_limit])
def page(request: Request, msg: str = ""):
    person = request.session.get("town")
    town, shows = None, []
    if person:
        person, town = _town(request)
        if town and town["status"] == "approved":
            with db.connection() as conn:
                shows = conn.execute(
                    f"""SELECT l.*, v.venue_name, v.address_raw AS address, v.tz,
                                                l.starts_at AT TIME ZONE v.tz AS local_start {SHOWS}
                                         ORDER BY l.town_id NULLS LAST, l.starts_at LIMIT 200""",
                    {"city": town["name"], "state": town["state"], "town": town["id"]},
                ).fetchall()
    return templates.TemplateResponse(
        request,
        "town.html",
        {"person": person, "town": town, "shows": shows, "msg": msg[:200]},
        headers={"Cache-Control": "no-store", "Referrer-Policy": "same-origin"},
    )


@router.get("/login", dependencies=[write_limit])
def login(request: Request):
    return start_login(request, "town")


@on_login("town")
def _signed_in(request: Request, user: GoogleUser, _: dict) -> Response:
    domain = user.email.rpartition("@")[2]
    if domain in FREE_MAIL:
        return message(
            request,
            "Use your town's email",
            "Sign in with an address on the town's own domain, such as you@yourtown.gov.",
            403,
        )
    request.session["town"] = {"email": user.email, "domain": domain, "csrf": secrets.token_urlsafe(24)}
    return RedirectResponse("/town", 303)


def _back(msg: str) -> RedirectResponse:
    return RedirectResponse(f"/town?{urlencode({'msg': msg})}", 303)


@router.post("/logout", dependencies=[write_limit])
def logout(request: Request, _: Checked):
    request.session.pop("town", None)
    return RedirectResponse("/town", 303)


@router.post("/request", dependencies=[write_limit])
def ask(
    found: Checked,
    name: Annotated[str, Form(min_length=2, max_length=80)],
    state: Annotated[str, Form(pattern="^[A-Za-z]{2}$")],
):
    person, _ = found
    with db.connection() as conn:
        conn.execute(
            """INSERT INTO towns (name, state, email_domain, requested_by) VALUES (%s, upper(%s), %s, %s)
                        ON CONFLICT (email_domain) DO NOTHING""",
            (name.strip(), state, person["domain"], person["email"]),
        )
    return _back("Sent. We check each town once, then you can claim your shows.")


def _log(conn, person, town, listing_id, action, before=None, after=None) -> None:
    conn.execute(
        "INSERT INTO town_edits (town_id, listing_id, email, action, before, after) VALUES (%s, %s, %s, %s, %s, %s)",
        (
            town["id"],
            listing_id,
            person["email"],
            action,
            *(v and json.dumps(v, default=str) for v in (before, after)),
        ),
    )


@router.post("/shows/{listing_id}/claim", dependencies=[write_limit])
def claim(listing_id: int, found: Approved):
    person, town = found
    with db.connection() as conn, conn.transaction():
        # The claim keeps the start pages give, so a scrape can still recognize the show after the town moves it.
        row = conn.execute(
            f"""UPDATE listings SET town_id = %(town)s, source_starts_at = COALESCE(source_starts_at, starts_at),
                                      status = 'verified' WHERE id = %(id)s AND id IN (SELECT l.id {SHOWS}) RETURNING id""",
            {"id": listing_id, "town": town["id"], "city": town["name"], "state": town["state"]},
        ).fetchone()
        if not row:
            raise HTTPException(404, "That show isn't in your town.")
        _log(conn, person, town, listing_id, "claim")
    return _back("Claimed. It now shows the Official badge.")


def _day(text: str, name: str) -> dt.date | None:
    try:
        return dt.date.fromisoformat(text) if text else None
    except ValueError:
        raise HTTPException(422, f"{name} isn't a date.") from None


@router.post("/shows/{listing_id}", dependencies=[write_limit])
def edit(
    listing_id: int,
    found: Approved,
    starts_at: Annotated[str, Form(max_length=20)],
    show_status: Annotated[Literal["scheduled", "delayed", "rain_date", "canceled"], Form()],
    runs_until: Annotated[str, Form(max_length=10)] = "",
    rain_date: Annotated[str, Form(max_length=10)] = "",
    nightly_hours: Annotated[str, Form(max_length=80)] = "",
):
    person, town = found
    if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d", starts_at):
        raise HTTPException(422, "Give the start date and time.")
    with db.connection() as conn, conn.transaction():
        old = conn.execute(
            f"""SELECT {", ".join(FIELDS)}, r.tz, e.starts_on, e.ends_on, l.place_id, l.event_id
                               FROM listings l JOIN places p ON p.id = l.place_id JOIN regions r ON r.id = p.region_id
                               JOIN events e ON e.id = l.event_id WHERE l.id = %s AND l.town_id = %s FOR UPDATE OF l""",
            (listing_id, town["id"]),
        ).fetchone()
        if not old:
            raise HTTPException(404, "Claim this show first.")
        try:
            start = dt.datetime.fromisoformat(starts_at).replace(tzinfo=ZoneInfo(old["tz"]))
        except ValueError:
            raise HTTPException(422, "Give the start date and time.") from None
        new = {
            "starts_at": start,
            "runs_until": _day(runs_until, "The last night"),
            "nightly_hours": nightly_hours.strip() or None,
            "rain_date": _day(rain_date, "The rain date"),
            "show_status": show_status,
        }
        last = new["runs_until"] or start.date()
        if last < start.date() or start.date() > old["ends_on"] or last < old["starts_on"]:
            raise HTTPException(422, "Those dates are outside the season, or end before they start.")
        if show_status == "rain_date" and not new["rain_date"]:
            raise HTTPException(422, "Give the rain date.")
        if conn.execute(
            """SELECT 1 FROM listings WHERE place_id = %s AND event_id = %s AND kind = 'public_show' AND starts_at = %s
                           AND id <> %s""",
            (old["place_id"], old["event_id"], start, listing_id),
        ).fetchone():
            raise HTTPException(409, "Another show at this place already starts then.")
        conn.execute(
            f"UPDATE listings SET {', '.join(f'{f} = %({f})s' for f in FIELDS)}, last_checked_at = now() WHERE id = %(id)s",
            {**new, "id": listing_id},
        )
        _log(conn, person, town, listing_id, "edit", {f: old[f] for f in FIELDS}, new)
    return _back("Saved. The map shows it within a minute.")
