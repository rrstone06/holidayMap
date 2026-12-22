"""Public read API. Every query runs as hm_public, which can read only the public views."""
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query, Response

from api.deps import read_limit
from shared import db

router = APIRouter(dependencies=[read_limit])
Season = Literal["christmas", "halloween", "july4"]
MAX_PINS = 5000
SPONSORED = "Sponsored"


def _cache(response: Response) -> None:
    response.headers["Cache-Control"] = "public, max-age=60"  # short: opt-outs must disappear quickly


def parse_bbox(text: str) -> tuple[float, float, float, float]:
    try:
        w, s, e, n = (float(x) for x in text.split(","))
    except ValueError:
        raise HTTPException(422, "bbox is west,south,east,north") from None
    if not (-180 <= w < e <= 180 and -90 <= s < n <= 90):
        raise HTTPException(422, "bbox is west,south,east,north")
    return w, s, e, n


@router.get("/regions")
def regions(response: Response):
    _cache(response)
    with db.public_connection() as conn:
        rows = conn.execute("SELECT * FROM public_regions ORDER BY name").fetchall()
        sponsors: dict[int, list] = {}
        for s in conn.execute("SELECT region_id, id, season, name, link, left(md5(logo), 12) AS v "
                              "FROM public_sponsors ORDER BY id"):
            sponsors.setdefault(s["region_id"], []).append(
                {"id": s["id"], "season": s["season"], "name": s["name"], "link": s["link"], "label": SPONSORED,
                 "logo": s["v"] and f"/sponsors/{s['id']}/logo.png?v={s['v']}"})
    return {"regions": [{"id": r["id"], "name": r["name"], "state": r["state"], "seasons": r["seasons"],
                         "display_count": r["display_count"], "show_count": r["show_count"],
                         "sponsors": sponsors.get(r["id"], []),
                         "bbox": [r["min_lng"], r["min_lat"], r["max_lng"], r["max_lat"]]} for r in rows]}


@router.get("/pins")
def pins(response: Response, season: Season, bbox: str = Query(description="west,south,east,north")):
    w, s, e, n = parse_bbox(bbox)
    _cache(response)
    with db.public_connection() as conn:
        rows = conn.execute(
            """SELECT block_id, region_id, season, year, street, city, lat, lng, display_count, verified_count,
                      any_music_show, any_candy, last_checked_at
               FROM public_block_pins WHERE season = %s AND lng BETWEEN %s AND %s AND lat BETWEEN %s AND %s
               ORDER BY display_count DESC, block_id LIMIT %s""", (season, w, e, s, n, MAX_PINS + 1)).fetchall()
    return {"pins": rows[:MAX_PINS], "truncated": len(rows) > MAX_PINS}


COLUMNS = """id, region_id, season, year, title, venue_name, address, city, lat, lng, starts_at, runs_until, nightly_hours,
             rain_date, show_status, viewing_notes, parking_notes, last_checked_at, tz, official, featured"""


def _venues(response: Response, season: str, view: str, extra: str = "") -> list[dict]:
    """Featured ones first, and never without their label."""
    _cache(response)
    with db.public_connection() as conn:
        rows = conn.execute(f"SELECT {COLUMNS}{extra} FROM {view} WHERE season = %s ORDER BY featured DESC, starts_at, id",
                            (season,)).fetchall()
    for r in rows:  # the offset people see is the venue's own
        r["starts_at"] = r["starts_at"].astimezone(ZoneInfo(r["tz"]))
        r["label"] = SPONSORED if r["featured"] else None
    return rows


@router.get("/shows")
def shows(response: Response, season: Season):
    return {"shows": _venues(response, season, "public_shows")}


@router.get("/attractions")
def attractions(response: Response, season: Season):
    return {"attractions": _venues(response, season, "public_attractions", ", ticket_url, website_url, price_range")}


@router.get("/sponsors/{sponsor_id}/logo.png")
def logo(sponsor_id: int):
    with db.public_connection() as conn:
        row = conn.execute("SELECT logo FROM public_sponsors WHERE id = %s AND logo IS NOT NULL", (sponsor_id,)).fetchone()
    if not row:
        raise HTTPException(404)
    return Response(bytes(row["logo"]), media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})
