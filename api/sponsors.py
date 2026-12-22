"""/admin/sponsors: attractions, sponsorships, towns and the report for each sponsor."""

import csv
import datetime as dt
import io
import re
from typing import Annotated, Literal
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import psycopg
from fastapi import APIRouter, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from PIL import Image, UnidentifiedImageError

from api.admin import Admin, post_checks
from api.templating import templates
from shared import db, listings
from shared.geocode import GeocoderDown

router = APIRouter(prefix="/admin/sponsors", include_in_schema=False)
EVENTS = ("view", "ticket", "website", "directions")
MAX_LOGO = 1_000_000
Text = Annotated[str, Form(max_length=300)]


def _back(msg: str) -> RedirectResponse:
    return RedirectResponse(f"/admin/sponsors?{urlencode({'msg': msg})}", 303)


def _url(text: str) -> str | None:
    text = text.strip()
    if text and not re.match(r"https?://[^\s/]+\.[^\s]+$", text):
        raise ValueError(f"“{text[:60]}” isn't a web address. Start it with https://.")
    return text or None


@router.get("", response_class=HTMLResponse)
def page(request: Request, email: Admin, msg: str = ""):
    with db.connection() as conn:
        data = {
            "regions": conn.execute(
                "SELECT id, name, state FROM regions WHERE is_active ORDER BY state, name"
            ).fetchall(),
            "attractions": conn.execute(
                """SELECT l.id, l.title, p.venue_name, p.city, r.name AS region, e.season::text, e.year,
                    l.runs_until, l.status::text
                   FROM listings l JOIN places p ON p.id = l.place_id JOIN regions r ON r.id = p.region_id
                   JOIN events e ON e.id = l.event_id WHERE l.kind = 'attraction' ORDER BY e.year DESC, l.id DESC LIMIT 200"""
            ).fetchall(),
            "shows": conn.execute("""SELECT id, COALESCE(title, venue_name) AS title, venue_name, city,
                season::text FROM public_shows
                                     WHERE season <> 'july4' ORDER BY city, title LIMIT 500""").fetchall(),
            "venues": conn.execute("""SELECT id, COALESCE(title, venue_name) AS title, city, season::text, 'attraction' AS kind
                                      FROM public_attractions UNION ALL
                                      SELECT id, COALESCE(title, venue_name), city, season::text, 'show' FROM public_shows
                                      ORDER BY kind, city, title LIMIT 700""").fetchall(),
            "sponsorships": conn.execute(
                """SELECT s.id, s.business, s.contact, s.product, s.season::text, s.starts_on, s.ends_on,
                    s.amount_usd, s.status,
                          r.name AS region, COALESCE(l.title, p.venue_name, t.name) AS target, s.logo IS NOT NULL AS has_logo,
                          EXISTS (SELECT 1 FROM live_sponsorships v WHERE v.id = s.id) AS live
                   FROM sponsorships s JOIN regions r ON r.id = s.region_id LEFT JOIN listings l ON l.id = s.listing_id
                   LEFT JOIN places p ON p.id = l.place_id LEFT JOIN towns t ON t.id = s.town_id ORDER BY s.id DESC LIMIT 200"""
            ).fetchall(),
            "towns": conn.execute("SELECT * FROM towns ORDER BY status <> 'pending', name").fetchall(),
            "edits": conn.execute("""SELECT e.*, t.name, l.title FROM town_edits e JOIN towns t ON t.id = e.town_id
                                     LEFT JOIN listings l ON l.id = e.listing_id ORDER BY e.id DESC LIMIT 30""").fetchall(),
        }
    return templates.TemplateResponse(
        request,
        "sponsors.html",
        {**data, "email": email, "msg": msg[:200], "csrf": request.session["csrf"]},
        headers={"Cache-Control": "no-store"},
    )


@router.post("/attractions", dependencies=post_checks)
def add_attraction(
    name: Text,
    address: Text,
    season: Annotated[Literal["christmas", "halloween"], Form()],
    starts_on: Annotated[dt.date, Form()],
    runs_until: Annotated[dt.date, Form()],
    hours: Text = "",
    price: Text = "",
    ticket_url: Text = "",
    website_url: Text = "",
    notes: Text = "",
    opens: Annotated[str, Form(max_length=5)] = "",
):
    try:
        tickets, site = _url(ticket_url), _url(website_url)
        at = dt.time.fromisoformat(opens or "00:00")
        with db.connection() as conn:
            r = listings.resolve_typed(conn, address)
            if not r.match:
                raise ValueError("The geocoder doesn't know that address.")
            with conn.transaction():
                if listings.is_opted_out(conn, r.keys):
                    raise ValueError("That address is opted out.")
                place = listings.upsert_place(
                    conn, "venue", f"{r.best.line.title()}, {r.best.city.title()}, {r.best.state}", r, name.strip()
                )
                event = conn.execute(
                    """SELECT e.id, r.tz FROM events e, places p JOIN regions r ON r.id = p.region_id
                                        WHERE p.id = %s AND e.season = %s::season_type AND e.starts_on <= %s
                                            AND e.ends_on >= %s""",
                    (place, season, runs_until, starts_on),
                ).fetchone()
                if not event or runs_until < starts_on:
                    raise ValueError("Those dates are outside the season, or end before they start.")
                start = dt.datetime.combine(starts_on, at, ZoneInfo(event["tz"]))
                row = conn.execute(
                    """INSERT INTO listings (place_id, event_id, kind, status, title, viewing_notes, nightly_hours, starts_at,
                                          runs_until, show_status, price_range, ticket_url, website_url, last_checked_at)
                                      VALUES (%s, %s, 'attraction', 'verified', %s, %s, %s, %s, %s, 'scheduled', %s,
                                          %s, %s, now())
                                      ON CONFLICT (place_id, event_id) WHERE kind NOT IN ('house_display', 'public_show')
                                      DO UPDATE SET title = EXCLUDED.title, viewing_notes = EXCLUDED.viewing_notes,
                                          status = 'verified',
                                          nightly_hours = EXCLUDED.nightly_hours, starts_at = EXCLUDED.starts_at,
                                          runs_until = EXCLUDED.runs_until, price_range = EXCLUDED.price_range,
                                          ticket_url = EXCLUDED.ticket_url, website_url = EXCLUDED.website_url,
                                              last_checked_at = now()
                                      RETURNING id""",
                    (
                        place,
                        event["id"],
                        name.strip(),
                        notes.strip() or None,
                        hours.strip() or None,
                        start,
                        runs_until,
                        price.strip() or None,
                        tickets,
                        site,
                    ),
                ).fetchone()
                listings.hide_shows_under(conn, row["id"])
    except (ValueError, GeocoderDown) as e:
        return _back(str(e))
    except listings.NotListable as e:
        return _back(f"Can't list this one: {e}.")
    return _back("Attraction saved. It's on the map from its first day in season until its last night.")


@router.post("/convert", dependencies=post_checks)
def convert(listing_id: Annotated[int, Form()], ticket_url: Text = "", website_url: Text = "", price: Text = ""):
    """A show the scraper found becomes an attraction, with its place, dates and sources."""
    try:
        with db.connection() as conn, conn.transaction():
            row = conn.execute(
                """UPDATE listings SET kind = 'attraction', status = 'verified', ticket_url = %s, website_url = %s,
                                      price_range = %s WHERE id = %s AND kind = 'public_show' AND town_id IS NULL
                                      AND id IN (SELECT id FROM public_shows) RETURNING id""",
                (_url(ticket_url), _url(website_url), price.strip() or None, listing_id),
            ).fetchone()
            if not row:
                return _back("That show isn't on the map any more, or a town manages it.")
            listings.hide_shows_under(conn, row["id"])
    except ValueError as e:
        return _back(str(e))
    except psycopg.errors.UniqueViolation:
        return _back("There is already an attraction at that place this season.")
    except psycopg.errors.CheckViolation:
        return _back("July 4th shows stay public shows.")
    return _back("It's an attraction now.")


@router.post("/attractions/{listing_id}", dependencies=post_checks)
def hide_attraction(listing_id: int):
    with db.connection() as conn:
        conn.execute("UPDATE listings SET status = 'hidden' WHERE id = %s AND kind = 'attraction'", (listing_id,))
    return _back("Attraction hidden.")


def clean_logo(upload: UploadFile | None) -> bytes | None:
    """Re-encoded as a small PNG, so nothing but pixels is kept."""
    if not (upload and upload.filename):
        return None
    data = upload.file.read(MAX_LOGO + 1)
    if len(data) > MAX_LOGO:
        raise ValueError("The logo must be under 1 MB.")
    try:
        with Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "WEBP")) as img:
            if img.width * img.height > 20_000_000:
                raise ValueError("The logo has too many pixels.")
            img = img.convert("RGBA")
            img.thumbnail((400, 120))
            clean = Image.new("RGBA", img.size)
            clean.paste(img)
    except (UnidentifiedImageError, OSError) as e:
        raise ValueError("The logo must be a PNG, JPEG or WebP image.") from e
    out = io.BytesIO()
    clean.save(out, "PNG", optimize=True)
    return out.getvalue()


@router.post("", dependencies=post_checks)
def add_sponsorship(
    business: Text,
    contact: Text,
    product: Annotated[Literal["featured_pin", "season_sponsor", "verified_town"], Form()],
    season: Annotated[Literal["christmas", "halloween", "july4"], Form()],
    starts_on: Annotated[dt.date, Form()],
    ends_on: Annotated[dt.date, Form()],
    region_id: Annotated[int, Form()] = 0,
    listing_id: Annotated[int, Form()] = 0,
    town_id: Annotated[int, Form()] = 0,
    amount: Annotated[float, Form(ge=0, le=1_000_000)] = 0,
    link_url: Text = "",
    allowed: Annotated[bool, Form()] = False,
    logo: Annotated[UploadFile | None, File()] = None,
):
    if not allowed:
        return _back("Confirm that this isn't a political or adult advertiser. The terms don't allow those.")
    try:
        image, link = clean_logo(logo), _url(link_url)
        with db.connection() as conn:
            listing_id = listing_id if product == "featured_pin" else None
            town_id = town_id if product == "verified_town" else None
            if product == "featured_pin":
                row = conn.execute(
                    """SELECT p.region_id FROM listings l JOIN places p ON p.id = l.place_id
                                      WHERE l.id = %s AND p.kind = 'venue'""",
                    (listing_id,),
                ).fetchone()
                region_id = row["region_id"] if row else 0
            if not region_id or (product == "verified_town" and not town_id):
                raise ValueError("Choose what this sponsorship is for.")
            conn.execute(
                """INSERT INTO sponsorships (business, contact, region_id, season, product, listing_id, town_id,
                    starts_on, ends_on,
                                amount_usd, link_url, logo) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (
                    business.strip(),
                    contact.strip(),
                    region_id,
                    season,
                    product,
                    listing_id,
                    town_id,
                    starts_on,
                    ends_on,
                    amount,
                    link,
                    image,
                ),
            )
    except ValueError as e:
        return _back(str(e))
    except (psycopg.errors.CheckViolation, psycopg.errors.ForeignKeyViolation):
        return _back("That doesn't fit: check the season, the area and that the last day isn't before the first.")
    return _back("Saved as a draft. Turn it on when the sponsor has paid.")


@router.post("/{sponsorship_id:int}", dependencies=post_checks)
def switch(sponsorship_id: int, action: Annotated[Literal["active", "canceled"], Form()]):
    try:
        with db.connection() as conn:
            conn.execute("UPDATE sponsorships SET status = %s WHERE id = %s", (action, sponsorship_id))
    except psycopg.errors.CheckViolation:
        return _back("That area already has a season sponsor for some of those days.")
    return _back(
        "On. It shows from its first day to its last." if action == "active" else "Canceled. It's off the map."
    )


@router.post("/towns/{town_id}", dependencies=post_checks)
def review_town(
    town_id: int,
    action: Annotated[Literal["approved", "blocked"], Form()],
    name: Annotated[str, Form(min_length=2, max_length=80)],
):
    with db.connection() as conn, conn.transaction():
        conn.execute("UPDATE towns SET status = %s, name = %s WHERE id = %s", (action, name.strip(), town_id))
        if action == "blocked":  # its shows go back to what the pages said
            conn.execute("""UPDATE listings l SET starts_at = (x.b->>'starts_at')::timestamptz,
                                runs_until = (x.b->>'runs_until')::date, nightly_hours = x.b->>'nightly_hours',
                                rain_date = (x.b->>'rain_date')::date, show_status = (x.b->>'show_status')::show_status
                            FROM (SELECT DISTINCT ON (listing_id) listing_id, before AS b FROM town_edits
                                  WHERE town_id = %s AND action = 'edit' ORDER BY listing_id, id) x
                            WHERE l.id = x.listing_id AND l.town_id = %s""", (town_id, town_id))
            conn.execute("UPDATE listings SET town_id = NULL, source_starts_at = NULL WHERE town_id = %s", (town_id,))
    return _back("Town approved." if action == "approved" else "Town blocked. Its badge and its changes are gone.")


@router.get("/{sponsorship_id:int}/report.csv")
def report(sponsorship_id: int, _: Admin):
    with db.connection() as conn:
        s = conn.execute(
            """SELECT s.*, r.name AS region, r.state, local_today(r.tz) AS today FROM sponsorships s
                            JOIN regions r ON r.id = s.region_id WHERE s.id = %s""",
            (sponsorship_id,),
        ).fetchone()
        if not s:
            raise HTTPException(404)
        rows = conn.execute(
            """SELECT d.day, COALESCE(l.title, p.venue_name, %(business)s) AS item, d.event, SUM(d.n)::int AS n
               FROM daily_stats d LEFT JOIN listings l ON d.subject = 'listing' AND l.id = d.subject_id
                   LEFT JOIN places p ON p.id = l.place_id
               WHERE d.day BETWEEN %(from)s AND %(to)s AND ((d.subject = 'sponsor' AND d.subject_id = %(id)s)
                     OR (d.subject = 'listing' AND (l.id = %(listing)s OR l.town_id = %(town)s)))
               GROUP BY 1, 2, 3 ORDER BY 1, 2""",
            {
                "business": s["business"],
                "from": s["starts_on"],
                "to": s["ends_on"],
                "id": s["id"],
                "listing": s["listing_id"],
                "town": s["town_id"],
            },
        ).fetchall()
    days: dict = {}
    for r in rows:
        days.setdefault((r["day"], r["item"]), dict.fromkeys(EVENTS, 0))[r["event"]] = r["n"]
    out = io.StringIO()
    w = csv.writer(out)

    def line(*cells):  # a spreadsheet must not run a name that starts like a formula
        w.writerow(["'" + c if isinstance(c, str) and c.startswith(("=", "+", "-", "@", "\t", "\r")) else c for c in cells])

    line("Holiday Map sponsor report")
    line("Sponsor", s["business"])
    line("Placement", s["product"].replace("_", " "), f"{s['region']}, {s['state']}", s["season"])
    line("Dates", str(s["starts_on"]), str(s["ends_on"]))
    line("Totals count views and taps, not people. We don't track visitors.")
    line()
    line("Day", "Item", "Views", "Ticket clicks", "Website clicks", "Directions taps")
    for (day, item), n in days.items():
        line(str(day), item, *(n[e] for e in EVENTS))
    line("Total", "", *(sum(n[e] for n in days.values()) for e in EVENTS))
    return Response(
        out.getvalue(),
        media_type="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="holiday-map-sponsor-{s["id"]}.csv"',
            "Cache-Control": "no-store",
        },
    )
