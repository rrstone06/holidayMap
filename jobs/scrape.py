"""Every 6 hours: read each active source for live seasons and turn new pages into listings."""
import datetime as dt
import logging
import re

from shared import extract, llm, venues
from shared.fetch import Doc, Fetcher, FetchError, NotAllowed, text_hash
from shared.geocode import GeocoderDown
from shared.runs import CapReached, job_main, job_run, live_events

log = logging.getLogger("scrape")
BROKEN_AFTER = 5
# A page whose text changes on every load (clocks, ads) is read by Claude at most this often.
REREAD_HOURS = 20
FEED_LOOKBACK_DAYS = 45
KEYWORDS = {
    "christmas": re.compile(r"christmas|holiday|lights|santa|festive|decorat|yuletide", re.I),
    "halloween": re.compile(r"halloween|haunt|spook|pumpkin|trick.or.treat|decorat", re.I),
    "july4": re.compile(r"firework|july\s*(4|fourth)|(4th|fourth) of july|independence day", re.I),
}


def pages(doc: Doc, event: dict, fetcher: Fetcher) -> list[tuple[str, str]]:
    """(url, text) pairs worth reading. Feeds give one per matching article; free keyword checks come before Claude."""
    wanted = KEYWORDS[event["season"]]
    if doc.format != "rss":
        return [(doc.url, doc.text)] if wanted.search(doc.text) else []
    out = []
    oldest = event["starts_on"] - dt.timedelta(days=FEED_LOOKBACK_DAYS)
    for e in doc.entries:
        if not wanted.search(f"{e.title} {e.text}") or (e.published and e.published < oldest) or not e.link:
            continue
        text = f"{e.title}\n{e.text}"
        try:
            text = f"{e.title}\n{fetcher.fetch(e.link).text}"
        except (FetchError, NotAllowed) as err:
            log.info("using the feed summary for %s: %s", e.link, err)
        out.append((e.link, text))
    return out


def scrape_source(conn, run, source: dict, event: dict, region: dict, fetcher: Fetcher) -> None:
    try:
        doc = fetcher.fetch(source["url"])
    except NotAllowed as e:
        run.note(f"source {source['id']} blocked: {e}")
        conn.execute("UPDATE source_registry SET status = 'blocked', robots_allowed = FALSE, last_fetch_at = now() WHERE id = %s",
                     (source["id"],))
        return
    except FetchError as e:
        log.info("source %s: %s", source["id"], e)
        conn.execute("""UPDATE source_registry SET fail_count = fail_count + 1, last_fetch_at = now(),
                            status = CASE WHEN fail_count + 1 >= %s THEN 'broken' ELSE status END WHERE id = %s""",
                     (BROKEN_AFTER, source["id"]))
        return
    conn.execute("""UPDATE source_registry SET fail_count = 0, last_fetch_at = now(), last_ok_at = now(),
                        robots_allowed = TRUE WHERE id = %s""", (source["id"],))
    for url, text in pages(doc, event, fetcher):
        digest = text_hash(text)
        seen = conn.execute("""SELECT 1 FROM fetched_docs WHERE url = %s AND event_id = %s
                               AND (content_hash = %s OR extracted_at > now() - make_interval(hours => %s))""",
                            (url, event["id"], digest, REREAD_HOURS)).fetchone()
        if seen:
            continue
        try:
            found = extract.extract(run, text, event, region)
            extract.store(conn, run, found, text, event, region, source, url)
        except llm.Unavailable as e:
            run.note(str(e))
            continue
        except llm.Unusable as e:
            run.note(f"{url}: {e}")
        conn.execute("""INSERT INTO fetched_docs (url, event_id, content_hash) VALUES (%s, %s, %s)
                        ON CONFLICT (url, event_id) DO UPDATE SET content_hash = EXCLUDED.content_hash,
                            extracted_at = now()""", (url, event["id"], digest))


def run(conn, fetcher: Fetcher | None = None) -> None:
    fetcher = fetcher or Fetcher()
    invocation: dict = {}
    try:
        venues.find_addresses(conn, invocation)  # first: reading pages often uses up the token cap
    except (GeocoderDown, CapReached) as e:  # a Claude cap stops the pages below as well
        log.warning("addresses not looked up: %s", e)
    # County by county (None: the sources that cover a whole region). Least recently fetched first, for sources; the county
    # with the smallest share read today goes first. A cap never starves the same ones every time.
    groups = []
    for event, region in live_events(conn):
        by_county: dict = {}
        for s in conn.execute("""SELECT *, last_ok_at > now() - interval '1 day' AS fresh FROM source_registry
                                 WHERE status = 'active' AND region_id = %s AND %s = ANY(seasons)
                                   AND (county_fips IS NULL OR county_fips = ANY(%s)) ORDER BY last_fetch_at NULLS FIRST, id""",
                              (region["id"], event["season"], region["county_fips"])):
            by_county.setdefault(s["county_fips"], []).append(s)
        groups += [(sum(bool(s["fresh"]) for s in sources) / len(sources), event, region, county, sources)
                   for county, sources in by_county.items()]
    for _, event, region, county, sources in sorted(groups, key=lambda g: g[0]):
        with job_run(conn, "scrape", invocation, region["id"], event["id"], county) as r:
            try:
                for source in sources:
                    scrape_source(conn, r, source, event, region, fetcher)
            except GeocoderDown as e:
                r.note(f"stopped: {e}")
                return


if __name__ == "__main__":
    job_main("scrape", run, needs=("ANTHROPIC_API_KEY",))
