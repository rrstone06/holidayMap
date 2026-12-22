"""Daily: create events, load streets for new counties, finish delayed opt-outs, delete what the privacy policy says expires."""
import logging

from shared import areas, config, db, retention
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
    with db.advisory_lock(conn, "job:load_counties") as got:  # unless the admin page's own load is running
        if got:
            areas.load_pending(conn)


if __name__ == "__main__":
    job_main("season_scheduler", run)
