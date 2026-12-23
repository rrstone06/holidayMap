"""Admin page: every queue, region activation and spend. Google sign-in, limited to admin_users."""
import logging
import re
import secrets
import subprocess
import sys
from itertools import groupby
from typing import Annotated, Literal
from urllib.parse import urlencode
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.routing import APIRoute

from api.auth import on_login, start_login
from api.deps import GoogleUser, write_limit
from api.templating import message, templates
from shared import areas, db, listings, storage
from shared.geocode import GeocoderDown, find_block

log = logging.getLogger("admin")


class InlineRoute(APIRoute):
    """admin.js asks for the outcome alone, so a decision doesn't rebuild the whole page."""

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def inline(request: Request) -> Response:
            response = await handle(request)
            outcome = getattr(response, "outcome", None)
            return JSONResponse(outcome) if outcome and "x-inline" in request.headers else response
        return inline


router = APIRouter(prefix="/admin", route_class=InlineRoute)
PAGE = 100


# ---------- Sign-in ----------

class LoginNeeded(Exception):
    pass


def admin(request: Request) -> str:
    """Checked against admin_users on every request, so removing someone takes effect at once."""
    email, sub = request.session.get("email"), request.session.get("sub")
    if not email:
        raise LoginNeeded
    with db.connection() as conn:
        if not conn.execute("SELECT 1 FROM admin_users WHERE email = %s AND google_sub = %s", (email, sub)).fetchone():
            request.session.clear()
            raise LoginNeeded
    return email


def csrf(request: Request, csrf_token: Annotated[str, Form()] = "") -> None:
    expected = request.session.get("csrf", "")
    if not expected or not secrets.compare_digest(expected.encode(), csrf_token.encode()):
        raise HTTPException(403, "This page is out of date. Reload it and try again.")


Admin = Annotated[str, Depends(admin)]
post_checks = [Depends(admin), Depends(csrf)]


@router.get("/login", dependencies=[write_limit])
def login(request: Request):
    return start_login(request, "admin")


@on_login("admin")
def _finish_login(request: Request, user: GoogleUser, _: dict) -> Response:
    with db.connection() as conn:
        # The first sign-in ties the Google account to the email; a different account can't take it over later.
        row = conn.execute("""UPDATE admin_users SET google_sub = %s WHERE lower(email) = %s
                              AND (google_sub IS NULL OR google_sub = %s) RETURNING email""",
                           (user.sub, user.email, user.sub)).fetchone()
    if not row:
        return message(request, "Not an admin account", f"{user.email} can't open the admin page.", 403)
    request.session.clear()
    request.session.update(email=row["email"], sub=user.sub, csrf=secrets.token_urlsafe(24))
    return RedirectResponse("/admin", 303)


@router.post("/logout", dependencies=post_checks)
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/admin/login", 303)


# ---------- The page ----------

QUEUES = {
    "sources": """SELECT s.*, array_to_string(s.seasons, ', ') AS season_list, COALESCE(c.name, r.name) AS region
                  FROM source_registry s JOIN regions r ON r.id = s.region_id LEFT JOIN counties c ON c.fips = s.county_fips
                  WHERE s.status IN ('candidate', 'broken')
                  ORDER BY s.status, s.fail_count > 0, s.label_confidence DESC NULLS LAST, s.id""",
    "listings": """SELECT l.*, l.starts_at AT TIME ZONE r.tz AS local_start,
                          p.kind AS place_kind, p.address_raw, p.address_norm, p.venue_name,
                          p.geom_exact IS NOT NULL AS has_point,
                          (SELECT t.address_raw FROM places t WHERE t.geom_exact IS NOT NULL AND t.kind = 'venue'
                           AND p.kind = 'venue' AND t.id <> p.id AND t.region_id = p.region_id
                           AND lower(t.venue_name) = lower(p.venue_name) AND lower(t.city) = lower(p.city)
                           ORDER BY t.id LIMIT 1) AS known_address,
                          e.season, e.year, r.name AS region, s.url, s.excerpt,
                          EXISTS (SELECT 1 FROM opt_outs o WHERE o.address_norm = p.address_norm
                                  AND o.confirmed_at IS NOT NULL) AS opted_out
                   FROM listings l JOIN places p ON p.id = l.place_id JOIN events e ON e.id = l.event_id
                   JOIN regions r ON r.id = p.region_id
                   LEFT JOIN LATERAL (SELECT url, excerpt FROM listing_sources WHERE listing_id = l.id
                                      ORDER BY id LIMIT 1) s ON TRUE
                   WHERE e.ends_on >= local_today(r.tz) AND (l.status = 'review' OR (
                       -- published, but visitors can't see it without a point
                       l.status IN ('unverified', 'verified') AND l.kind = 'public_show' AND p.geom_exact IS NULL
                       AND COALESCE(l.runs_until, (l.starts_at AT TIME ZONE r.tz)::date) >= local_today(r.tz)))
                   ORDER BY l.status = 'review', l.confidence DESC NULLS LAST, l.id""",
    "nominations": """SELECT n.*, e.season, e.year FROM nominations n JOIN events e ON e.id = n.event_id
                      WHERE n.review = 'pending' ORDER BY n.id""",
    "claims": """SELECT c.*, p.address_raw,
                        (SELECT string_agg(DISTINCT CASE o.source WHEN 'admin' THEN 'an admin, after a privacy report'
                                                   ELSE o.email END, ', ')
                         FROM opt_outs o WHERE o.confirmed_at IS NOT NULL
                         AND (o.address_norm = p.address_norm OR o.canonical_norm = p.address_norm)) AS opted_out_by
                 FROM claims c JOIN places p ON p.id = c.place_id WHERE c.review = 'pending' ORDER BY c.id""",
    "reports": """SELECT l.id AS listing_id, l.status, l.title, p.address_raw, p.venue_name, e.season, e.year, count(*) AS n,
                         array_agg(DISTINCT t.reason::text) AS reasons, bool_or(t.reason = 'privacy') AS privacy,
                         string_agg(NULLIF(t.notes, ''), ' | ') AS notes
                  FROM reports t JOIN listings l ON l.id = t.listing_id JOIN places p ON p.id = l.place_id
                  JOIN events e ON e.id = l.event_id WHERE t.review = 'pending'
                  GROUP BY l.id, p.id, e.id ORDER BY bool_or(t.reason = 'privacy') DESC, count(*) DESC, l.id""",
}


@router.get("", response_class=HTMLResponse)
def page(request: Request, email: Admin, msg: str = "", state: str = ""):
    with db.connection() as conn:
        queues = {name: conn.execute(f"{sql} LIMIT {PAGE}").fetchall() for name, sql in QUEUES.items()}
        counts = {name: conn.execute(f"SELECT count(*) AS n FROM ({sql}) q").fetchone()["n"] for name, sql in QUEUES.items()}
        area_data = _areas(conn, state)
        seasons = conn.execute("""SELECT e.season, e.year, SUM(j.llm_tokens) AS tokens, SUM(j.llm_cost_usd) AS usd,
                                         SUM(j.search_queries) AS queries, SUM(j.items_blocked) AS blocked
                                  FROM job_runs j JOIN events e ON e.id = j.event_id
                                  GROUP BY e.id ORDER BY e.starts_on DESC LIMIT 6""").fetchall()
        month = conn.execute("SELECT * FROM monthly_spend WHERE month = date_trunc('month', now())").fetchone()
        settings = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings")}
        runs = conn.execute("""SELECT j.*, COALESCE(c.name, r.name) AS region FROM job_runs j
                               LEFT JOIN regions r ON r.id = j.region_id LEFT JOIN counties c ON c.fips = j.county_fips
                               ORDER BY j.id DESC LIMIT 15""").fetchall()
    return templates.TemplateResponse(request, "admin.html", {
        "email": email, "msg": msg[:200], "csrf": request.session["csrf"], "queues": queues, "counts": counts,
        **area_data, "seasons": seasons, "month": month, "settings": settings, "runs": runs},
        headers={"Cache-Control": "no-store"})


def _back(message: str, anchor: str, done: bool = True) -> RedirectResponse:
    """done=False: the item is still waiting in its queue."""
    response = RedirectResponse(f"/admin?{urlencode({'msg': message})}#{anchor}", 303)
    response.outcome = {"message": message, "done": done}
    return response


@router.get("/photos/{photo_id}.jpg", dependencies=[Depends(admin)])
def photo(photo_id: UUID):
    return RedirectResponse(storage.signed_url(f"photos/{photo_id}.jpg"), 302,
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


# ---------- Queue actions ----------

@router.post("/sources/{source_id}", dependencies=post_checks)
def review_source(source_id: int, action: Annotated[Literal["approve", "block"], Form()]):
    with db.connection() as conn:
        conn.execute("UPDATE source_registry SET status = %s::registry_status, fail_count = 0 WHERE id = %s",
                     ("active" if action == "approve" else "blocked", source_id))
    return _back("Source activated." if action == "approve" else "Source blocked.", "sources")


@router.post("/listings/{listing_id}", dependencies=post_checks)
def review_listing(listing_id: int, action: Annotated[Literal["publish", "verify", "reject", "locate"], Form()],
                   address: Annotated[str, Form(max_length=200)] = ""):
    if action == "locate":
        return _locate(listing_id, address)
    status = {"publish": "unverified", "verify": "verified", "reject": "hidden"}[action]
    with db.connection() as conn, conn.transaction():
        row = conn.execute("""SELECT l.place_id, l.kind = 'public_show' AND p.geom_exact IS NULL AS unmapped
                              FROM listings l JOIN places p ON p.id = l.place_id
                              WHERE l.id = %s AND (l.status = 'review' OR (l.status IN ('unverified', 'verified')
                                    AND l.kind = 'public_show' AND p.geom_exact IS NULL))""", (listing_id,)).fetchone()
        if not row:
            return _back("That listing was already reviewed.", "listings")
        if _opted_out(conn, row["place_id"]):
            # The guard refuses every update here, and the public views already leave it out. Nothing to keep.
            conn.execute("DELETE FROM listings WHERE id = %s", (listing_id,))
            return _back("That address is opted out. The listing was removed.", "listings")
        if row["unmapped"] and action != "reject":
            return _back("Give it an address first. Visitors can't see it without one.", "listings", done=False)
        conn.execute("UPDATE listings SET status = %s::listing_status WHERE id = %s", (status, listing_id))
    return _back({"publish": "Published.", "verify": "Published as verified.", "reject": "Rejected."}[action], "listings")


def _opted_out(conn, place_id: int) -> bool:
    key = conn.execute("SELECT address_norm FROM places WHERE id = %s", (place_id,)).fetchone()["address_norm"]
    return listings.is_opted_out(conn, [key])


POINT = re.compile(r"\(?\s*(-?\d{1,2}\.\d+)\s*,\s*(-?\d{1,3}\.\d+)\s*\)?")


def _locate(listing_id: int, address: str) -> RedirectResponse:
    """Puts a venue the geocoder didn't know on the map and publishes its show. Takes a street address, or a point
    for the parks and arenas whose address the geocoder doesn't know."""
    point = POINT.fullmatch(address.strip())
    with db.connection() as conn:
        try:
            r = None if point else listings.resolve_typed(conn, address)
        except (ValueError, GeocoderDown) as e:
            return _back(str(e), "listings", done=False)
        if r and not r.match:
            return _back("The geocoder doesn't know that address. Paste its Google Maps point instead.", "listings", done=False)
        with conn.transaction():
            row = conn.execute("""SELECT p.id, p.region_id
                                  FROM listings l JOIN places p ON p.id = l.place_id
                                  WHERE l.id = %s AND p.kind = 'venue' AND l.status IN ('review', 'unverified', 'verified')""",
                               (listing_id,)).fetchone()
            if not row:
                return _back("That listing was already reviewed.", "listings")
            if _opted_out(conn, row["id"]) or (r and listings.is_opted_out(conn, r.keys)):
                return _back("That address is opted out.", "listings", done=False)
            if point:
                hidden = False
                if not listings.set_point(conn, row["id"], row["region_id"], *map(float, point.groups())):
                    return _back("That point is outside this listing's region.", "listings", done=False)
            else:
                try:
                    hidden = listings.move_show(conn, listing_id, r)
                except listings.NotListable as e:
                    return _back(str(e), "listings", done=False)
            if hidden or (point and listings.hide_duplicates(conn, listing_id)):
                return _back("That show is already on the map, so this duplicate was hidden.", "listings")
            conn.execute("UPDATE listings SET status = 'unverified' WHERE id = %s AND status = 'review'", (listing_id,))
    return _back("Address set and published.", "listings")


@router.post("/nominations/{nomination_id}", dependencies=post_checks)
def review_nomination(nomination_id: int, action: Annotated[Literal["approve", "reject"], Form()],
                      end_a: Annotated[str, Form(max_length=60)] = "", end_b: Annotated[str, Form(max_length=60)] = ""):
    """end_a and end_b: the two ends of the block, for a street the Census doesn't have yet."""
    with db.connection() as conn:
        n = conn.execute("SELECT * FROM nominations WHERE id = %s AND review = 'pending'", (nomination_id,)).fetchone()
        if not n:
            return _back("That nomination was already reviewed.", "nominations")
        if action == "reject":
            conn.execute("UPDATE nominations SET review = 'rejected' WHERE id = %s", (nomination_id,))
            return _back("Nomination rejected.", "nominations")
        try:
            r = listings.resolve_typed(conn, n["address_raw"])
            with conn.transaction():
                if listings.is_opted_out(conn, r.keys):
                    raise listings.OptedOut
                if (end_a or end_b) and not find_block(conn, r):
                    points = [POINT.fullmatch(end.strip()) for end in (end_a, end_b)]
                    if not all(points):
                        raise ValueError("Paste both ends of the block as Google Maps points, such as 36.0957, -79.4378.")
                    listings.add_block(conn, r.best, [tuple(map(float, p.groups())) for p in points])
                raw = f"{r.best.line.title()}, {r.best.city.title()}, {r.best.state}"
                place = listings.upsert_place(conn, "house", raw, r)
                listing, _ = listings.upsert_listing(conn, place, n["event_id"], "house_display", None, {}, "unverified")
                listings.add_source(conn, listing, "nomination", None, n["notes"], None)
                conn.execute("UPDATE nominations SET review = 'approved', listing_id = %s WHERE id = %s",
                             (listing, nomination_id))
                status = conn.execute("SELECT status FROM listings WHERE id = %s", (listing,)).fetchone()["status"]
        except (ValueError, GeocoderDown) as e:
            return _back(str(e), "nominations", done=False)
        except listings.OptedOut:
            conn.execute("UPDATE nominations SET review = 'rejected' WHERE id = %s", (nomination_id,))
            return _back("That address is opted out, so the nomination was rejected.", "nominations")
        except listings.NotListable as e:
            hint = ("If the street is new, open New street and give the ends of its block" if "no street block" in str(e)
                    else "Reject it to clear it")
            return _back(f"Can't list this one: {e}. {hint}.", "nominations", done=False)
    if status == "hidden":
        return _back("Approved, but the listing stays hidden: it was reported or rejected earlier.", "nominations")
    return _back("Nomination approved and listed.", "nominations")


@router.post("/claims/{claim_id}", dependencies=post_checks)
def review_claim(claim_id: int, action: Annotated[Literal["approve", "reject"], Form()]):
    with db.connection() as conn, conn.transaction():
        c = conn.execute("SELECT * FROM claims WHERE id = %s AND review = 'pending' FOR UPDATE", (claim_id,)).fetchone()
        if not c:
            return _back("That claim was already reviewed.", "claims")
        conn.execute("UPDATE claims SET review = %s::review_status, reviewed_at = now() WHERE id = %s",
                     ("approved" if action == "approve" else "rejected", claim_id))
        if action == "reject":
            return _back("Claim rejected.", "claims")
        listings.lift_opt_out(conn, c["place_id"])
        event = conn.execute("""SELECT e.id FROM events e, places p JOIN regions r ON r.id = p.region_id
                                WHERE p.id = %s AND e.season <> 'july4' AND e.ends_on >= local_today(r.tz)
                                ORDER BY e.starts_on LIMIT 1""", (c["place_id"],)).fetchone()
        conn.execute(f"""INSERT INTO listings (place_id, event_id, kind, status, last_checked_at)
                         VALUES (%s, %s, 'house_display', 'claimed', now())
                         ON CONFLICT {listings.CONFLICT["house_display"]} DO UPDATE SET status = 'claimed'""",
                     (c["place_id"], event["id"]))
        conn.execute("""UPDATE reports SET review = 'rejected' WHERE review = 'pending' AND listing_id IN
                        (SELECT id FROM listings WHERE place_id = %s)""", (c["place_id"],))
    return _back("Claim approved. The house is listed again.", "claims")


@router.post("/reports/{listing_id}", dependencies=[Depends(csrf)])
def review_report(listing_id: int, email: Admin, action: Annotated[Literal["keep", "hide", "block"], Form()]):
    """block upholds a privacy report: the address is opted out for good. hide only covers this season, so it turns
    privacy reports down while accepting the others."""
    accepted = {"keep": "FALSE", "hide": "reason <> 'privacy'", "block": "TRUE"}[action]
    with db.connection() as conn, conn.transaction():
        reasons = conn.execute(f"""UPDATE reports
                                   SET review = (CASE WHEN {accepted} THEN 'approved' ELSE 'rejected' END)::review_status
                                   WHERE listing_id = %s AND review = 'pending' RETURNING reason""", (listing_id,)).fetchall()
        row = conn.execute("SELECT place_id FROM listings WHERE id = %s", (listing_id,)).fetchone()
        if not reasons or not row:
            return _back("Those reports were already reviewed.", "reports")
        if _opted_out(conn, row["place_id"]):
            return _back("That address is opted out. It stays off the map.", "reports")
        if action == "block":
            if not any(r["reason"] == "privacy" for r in reasons):
                raise HTTPException(422, "Only a privacy report can block an address.")
            listings.admin_opt_out(conn, row["place_id"], email)
            return _back("Address blocked in every season.", "reports")
        if action == "hide":
            conn.execute("UPDATE listings SET status = 'hidden' WHERE id = %s", (listing_id,))
            return _back("Listing hidden for this season.", "reports")
        conn.execute("""UPDATE listings SET status = CASE WHEN EXISTS (
                            SELECT 1 FROM claims WHERE place_id = listings.place_id AND review = 'approved')
                            THEN 'claimed' ELSE 'unverified' END::listing_status
                        WHERE id = %s AND status = 'hidden'""", (listing_id,))
    return _back("Reports dismissed. The listing is visible.", "reports")


# ---------- States, areas and counties ----------

@router.post("/sources", dependencies=post_checks)
def activate_sources():
    """Every candidate that could be read. The ones that couldn't still need a look."""
    with db.connection() as conn:
        n = conn.execute("UPDATE source_registry SET status = 'active' WHERE status = 'candidate' AND fail_count = 0").rowcount
    return _back(f"{n:,} sources activated.", "sources")


def _areas(conn, state: str = "") -> dict:
    """Every state with something on, plus the one asked for, as states > areas > counties."""
    rows = conn.execute(
        """SELECT c.*, COALESCE(v.n, 0) AS listings, COALESCE(s.n, 0) AS sources, s.read_at
           FROM counties c
           LEFT JOIN (SELECT county, count(*) AS n FROM visible_listings GROUP BY 1) v ON v.county = c.fips
           LEFT JOIN (SELECT county_fips, count(*) FILTER (WHERE status = 'active') AS n, max(last_ok_at) AS read_at
                      FROM source_registry GROUP BY 1) s ON s.county_fips = c.fips
           WHERE c.state = %s OR c.state IN (SELECT state FROM counties WHERE is_on)
           ORDER BY c.state, c.area, c.name""", (state,)).fetchall()

    def tally(counties):
        return {"total": len(counties), "on": sum(c["is_on"] for c in counties), "listings": sum(c["listings"] for c in counties),
                "loading": sum(c["is_on"] and not c["blocks_loaded_at"] and not c["load_error"] for c in counties),
                "failed": sum(c["is_on"] and bool(c["load_error"]) for c in counties)}
    states = []
    for key, in_state in groupby(rows, key=lambda c: c["state"]):
        in_state = list(in_state)
        areas_ = [(name, list(cs)) for name, cs in groupby(in_state, key=lambda c: c["area"])]
        states.append({"key": key, "n": tally(in_state),
                       "areas": [{"name": name, "n": tally(cs), "counties": cs} for name, cs in areas_]})
    shown = {s["key"] for s in states}
    others = [r["state"] for r in conn.execute("SELECT DISTINCT state FROM counties ORDER BY state") if r["state"] not in shown]
    return {"states": states, "other_states": others, "opened": state or (states[0]["key"] if len(states) == 1 else "")}


@router.get("/areas", response_class=HTMLResponse, dependencies=[Depends(admin)])
def areas_part(request: Request, state: str = ""):
    with db.connection() as conn:
        data = _areas(conn, state)
    return templates.TemplateResponse(request, "areas.html", {**data, "csrf": request.session["csrf"]},
                                      headers={"Cache-Control": "no-store"})


def _load_streets() -> None:
    """In its own process, so a long load doesn't slow the site. If a deploy stops it, the daily scheduler finishes it."""
    subprocess.run([sys.executable, "-m", "jobs.load_counties"], check=False)


@router.post("/areas", dependencies=post_checks)
def switch_area(tasks: BackgroundTasks, level: Annotated[Literal["state", "area", "county"], Form()],
                key: Annotated[str, Form(max_length=120)], action: Annotated[Literal["on", "off"], Form()]):
    where = {"state": "state = %s", "area": "state || '|' || area = %s", "county": "fips = %s"}[level]
    with db.connection() as conn:
        fips = [r["fips"] for r in conn.execute(f"SELECT fips FROM counties WHERE {where}", (key,))]
        if not fips:
            raise HTTPException(404)
        areas.switch(conn, fips, action == "on")
        waiting = conn.execute("SELECT count(*) AS n FROM counties WHERE is_on AND blocks_loaded_at IS NULL").fetchone()["n"]
    what = "1 county" if len(fips) == 1 else f"{len(fips)} counties"
    if action == "off":
        return _back(f"{what} off. Their places are off the map and their jobs stop.", "regions")
    if waiting:
        tasks.add_task(_load_streets)
        return _back(f"{what} on. Loading streets for {waiting}; each one starts when its streets are in.", "regions")
    return _back(f"{what} on.", "regions")
