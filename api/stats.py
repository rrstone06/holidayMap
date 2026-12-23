"""POST /stats: daily totals of what people open and tap. No cookie, ID, address or browser detail is read or kept."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field

from api.deps import RateLimit
from shared import db

router = APIRouter()
# Only things on the map right now count, so nobody can fill the table with made-up rows. Read as hm_public.
FIND = {
    "listing": """SELECT region_id, tz, id FROM public_shows WHERE id = %s
                  UNION ALL SELECT region_id, tz, id FROM public_attractions WHERE id = %s""",
    "block": "SELECT region_id, NULL AS tz, 0 AS id FROM public_block_pins WHERE block_id = %s LIMIT 1",
    "sponsor": "SELECT region_id, NULL AS tz, id FROM public_sponsors WHERE id = %s",
}


class Tap(BaseModel):
    subject: Literal["listing", "block", "sponsor"]
    id: Annotated[int, Field(ge=1, le=2**62)]
    event: Literal["view", "ticket", "website", "directions"]


@router.post("/stats", status_code=204, dependencies=[Depends(RateLimit("stats", 60))])
def count(tap: Tap) -> Response:
    query = FIND[tap.subject]
    with db.public_connection() as conn:
        row = conn.execute(query, (tap.id,) * query.count("%s")).fetchone()
    if row:
        with db.connection() as conn:
            conn.execute(
                """INSERT INTO daily_stats (day, region_id, subject, subject_id, event)
                            SELECT local_today(tz), id, %s, %s, %s FROM regions WHERE id = %s
                            ON CONFLICT (day, region_id, subject, subject_id, event) DO UPDATE SET n = daily_stats.n + 1""",
                (tap.subject, row["id"], tap.event, row["region_id"]),
            )
    return Response(status_code=204)
