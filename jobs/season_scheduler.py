"""Daily: create events, load blocks for new regions, finish delayed opt-outs, delete what the privacy policy says expires."""
import logging

from shared import config, retention, tiger
from shared.geocode import GeocoderDown
from shared.listings import retry_opt_outs
from shared.runs import due_discovery, job_main, job_run, live_events

log = logging.getLogger("season_scheduler")


def run(conn) -> None:
    with job_run(conn, "season_scheduler") as r:
        # The year can turn in one region before another, so take every region's current year and the next.
        conn.execute("""SELECT ensure_events(y::smallint) FROM (
                            SELECT DISTINCT extract(year FROM d)::int + n AS y
                            FROM (SELECT current_date AS d UNION SELECT local_today(tz) FROM regions) t,
                                 generate_series(0, 1) n) z""")
        for label, pairs in (("live", live_events(conn)), ("discovery", due_discovery(conn))):
            log.info("%s: %s", label, [f"{e['season']} in {region['name']}" for e, region in pairs])
        try:
            retry_opt_outs(conn)
        except GeocoderDown as e:
            r.note(f"opt-out retry: {e}")
        try:
            log.info("deleted: %s", retention.purge(conn))
        except config.MissingConfig as e:
            r.note(f"photos not deleted: {e}")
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
