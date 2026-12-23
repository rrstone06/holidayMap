"""job_runs logging and the spend caps every Brave and Claude call must pass."""
import logging
import sys
from contextlib import contextmanager

from shared import config, db

log = logging.getLogger("jobs")
COUNTERS = {"items_found", "items_new", "items_blocked", "llm_tokens", "llm_cost_usd", "search_queries"}


class CapReached(Exception):
    """A spend cap is hit; the job stops cleanly."""


class Run:
    """One job_runs row. `invocation` is shared by all rows of one process, for the per-run token cap."""

    def __init__(self, conn, run_id: int, invocation: dict):
        self.conn, self.id, self.invocation = conn, run_id, invocation
        self.notes: list[str] = []

    def add(self, **counts) -> None:
        assert counts.keys() <= COUNTERS
        sets = ", ".join(f"{k} = {k} + %s" for k in counts)
        self.conn.execute(f"UPDATE job_runs SET {sets} WHERE id = %s", (*counts.values(), self.id))
        self.invocation["tokens"] = self.invocation.get("tokens", 0) + counts.get("llm_tokens", 0)

    def note(self, message: str) -> None:
        log.warning(message)
        self.notes.append(message)

    def _month(self) -> dict:
        return self.conn.execute(
            """SELECT COALESCE(SUM(search_queries), 0) AS queries, COALESCE(SUM(claude_usd), 0) AS usd
               FROM monthly_spend WHERE month = date_trunc('month', now())""").fetchone()

    def check_search(self) -> None:
        cap = int(db.setting(self.conn, "brave_monthly_query_cap"))
        if self._month()["queries"] + 1 > cap:
            raise CapReached(f"brave_monthly_query_cap ({cap}) reached")

    def check_llm(self, max_tokens: int, max_usd: float) -> None:
        """Checks the worst case of the next call, so a cap is never overshot by one."""
        usd_cap = float(db.setting(self.conn, "claude_monthly_usd_cap"))
        if float(self._month()["usd"]) + max_usd > usd_cap:
            raise CapReached(f"claude_monthly_usd_cap (${usd_cap:g}) reached")
        token_cap = int(db.setting(self.conn, "claude_run_token_cap"))
        if self.invocation.get("tokens", 0) + max_tokens > token_cap:
            raise CapReached(f"claude_run_token_cap ({token_cap}) reached")


@contextmanager
def job_run(conn, job: str, invocation: dict | None = None, region_id=None, event_id=None, county=None):
    row = conn.execute("INSERT INTO job_runs (job, region_id, event_id, county_fips) VALUES (%s, %s, %s, %s) RETURNING id",
                       (job, region_id, event_id, county)).fetchone()
    run = Run(conn, row["id"], {} if invocation is None else invocation)
    error = None
    try:
        yield run
    except CapReached as e:
        error = f"cap: {e}"
        raise
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        raise
    finally:
        text = "; ".join(filter(None, [error, *run.notes]))[:4000] or None
        done = conn.execute("""UPDATE job_runs SET finished_at = now(), error = %s WHERE id = %s
                               RETURNING region_id, county_fips, items_found, items_new, items_blocked, llm_tokens, llm_cost_usd,
                                         search_queries, error""", (text, run.id)).fetchone()
        log.info("%s finished: %s", job, ", ".join(f"{k} {v}" for k, v in done.items() if v))


def live_events(conn) -> list[tuple[dict, dict]]:
    """(event, region) for each active region where the season is on, by that region's clock."""
    return _with_regions(conn, "SELECT * FROM live_events")


def due_discovery(conn) -> list[tuple[dict, dict]]:
    """(event, region) inside the discovery window: from the lead time until the season ends."""
    return _with_regions(conn, """SELECT e.*, r.id AS region_id FROM events e JOIN season_windows w USING (season)
                                  JOIN regions r ON local_today(r.tz) BETWEEN e.starts_on - w.discovery_lead_days
                                                                          AND e.ends_on""")


def _with_regions(conn, sql: str) -> list[tuple[dict, dict]]:
    regions = {r["id"]: r for r in conn.execute("SELECT * FROM regions WHERE is_active")}
    rows = conn.execute(f"SELECT * FROM ({sql}) e ORDER BY starts_on, region_id").fetchall()
    return [(e, regions[e["region_id"]]) for e in rows if e["region_id"] in regions]


def job_main(name: str, fn, needs: tuple[str, ...] = ()) -> None:
    """Cron entry point: one instance at a time, clean exit on a cap or a missing key, non-zero exit on a crash."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    for name_ in ("httpx", "httpx2"):  # their INFO lines carry full URLs
        logging.getLogger(name_).setLevel(logging.WARNING)
    with db.connect() as conn, db.advisory_lock(conn, f"job:{name}") as got:
        if not got:
            log.info("%s is already running", name)
            return
        missing = [n for n in needs if not config.get(n)]
        if missing:  # shown under "Recent job runs" on the admin page
            with job_run(conn, name) as r:
                r.note(f"skipped: {', '.join(missing)} not set")
            return
        try:
            fn(conn)
        except CapReached as e:
            log.warning("%s stopped: %s", name, e)
        except Exception:
            log.exception("%s failed", name)
            sys.exit(1)
