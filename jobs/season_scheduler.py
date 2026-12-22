"""Daily: create this year's and next year's events, load blocks for new regions, finish delayed opt-outs."""
import logging

from shared import tiger
from shared.geocode import GeocoderDown
from shared.listings import retry_opt_outs
from shared.runs import job_main, job_run, live_events

log = logging.getLogger("season_scheduler")


def due_discovery(conn) -> list[dict]:
    """Events inside their discovery window: from the lead time until the season ends."""
    return conn.execute("""SELECT e.* FROM events e JOIN season_windows w USING (season)
                           WHERE current_date BETWEEN e.starts_on - w.discovery_lead_days AND e.ends_on
                           ORDER BY e.starts_on""").fetchall()


def run(conn) -> None:
    with job_run(conn, "season_scheduler") as r:
        conn.execute("""SELECT ensure_events(y::smallint) FROM generate_series(
                            extract(year FROM current_date)::int, extract(year FROM current_date)::int + 1) y""")
        log.info("live: %s | discovery: %s", [e["season"] for e in live_events(conn)],
                 [e["season"] for e in due_discovery(conn)])
        try:
            retry_opt_outs(conn)
        except GeocoderDown as e:
            r.note(f"opt-out retry: {e}")
        pending = conn.execute("""SELECT id, name FROM regions WHERE blocks_loaded_at IS NULL
                                  AND (is_active OR load_requested_at IS NOT NULL) ORDER BY id""").fetchall()
    for region in pending:
        load(conn, region["id"])


def load(conn, region_id: int) -> None:
    """One region per job_runs row; a failure is logged and the next region still loads."""
    try:
        with job_run(conn, "region_load", region_id=region_id) as r:
            r.add(items_new=tiger.load_region(conn, region_id))
    except Exception:
        log.exception("region %s failed to load", region_id)


if __name__ == "__main__":
    job_main("season_scheduler", run)
