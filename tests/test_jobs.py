import datetime as dt
import json

import httpx
import pytest

from jobs import discovery, scrape, season_scheduler, show_status
from shared import areas, extract, listings, llm, runs, venues
from shared.fetch import NotAllowed, assert_public_host, domain_blocked

PAGE = "https://news.example/lights"


def found(**over):
    base = dict(kind="house_display", street_address="1412 Glenwood Ave", city="Raleigh", state="NC", venue_name=None, title=None,
                description="Lights", nightly_hours=None, has_music_show=False, gives_candy=False, starts_at=None, rain_date=None, runs_until=None,
                show_status="scheduled", viewing_notes=None, parking_notes=None, permitted_public_event=False, someone_lives_there="no",
                excerpt="big lights", confidence=0.9)
    return base | over


def show(conn, days=0, **over):
    when = conn.execute("SELECT (current_date + %s)::text AS d", (days,)).fetchone()["d"]
    return found(kind="public_show", venue_name="Dix Park", title="Light Show", starts_at=f"{when}T23:00",
                 permitted_public_event=True) | over


def reply(*items):
    return lambda prompt: json.dumps({"listings": list(items)})


def add_source(conn, url=PAGE, seasons="{christmas}"):
    return conn.execute("""INSERT INTO source_registry (region_id, source, format, url, seasons, status)
                           VALUES (1, 'news', 'html_page', %s, %s, 'active') RETURNING id""", (url, seasons)).fetchone()["id"]


def one(conn, sql, *args):
    return next(iter(conn.execute(sql, args).fetchone().values()))


# ---------- Task 4 ----------

def test_scheduler_creates_each_season_once(conn, monkeypatch):
    loads = []
    monkeypatch.setattr(season_scheduler.areas, "load_pending", lambda c: loads.append(1))
    conn.execute("DELETE FROM events")
    for _ in range(3):
        season_scheduler.run(conn)
    year = one(conn, "SELECT extract(year FROM current_date)::int")
    rows = conn.execute("SELECT season, year FROM events").fetchall()
    assert sorted((r["season"], r["year"]) for r in rows) == sorted((s, y) for s in ("christmas", "halloween", "july4")
                                                                    for y in (year, year + 1))
    assert loads == [1, 1, 1]


# ---------- Task 5 ----------

def test_discovery_registers_sources_and_respects_robots_and_the_blocklist(conn, claude, web, fetcher, monkeypatch):
    results = [f"https://town{i}.example/lights" for i in range(12)] + ["https://www.facebook.com/groups/x", "https://no.example/a"]
    for url in results:
        web.html(url, "Christmas lights")
    web.pages["https://no.example/robots.txt"] = (200, "text/plain", "User-agent: *\nDisallow: /")
    web.pages[results[0]] = (200, "application/rss+xml", "<rss><channel><item><title>x</title></item></channel></rss>")
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"web": {"results": [
        {"url": u, "title": u, "description": "d"} for u in results]}})))

    def label(prompt):
        n = prompt.count("\nd")
        return json.dumps({"results": [{"index": i, "useful": True, "source": "news", "seasons": ["christmas"],
                                        "confidence": 0.95 if i % 2 == 0 else 0.6} for i in range(n + 3)]})
    claude.reply = label
    monkeypatch.setenv("BRAVE_API_KEY", "k")
    discovery.run(conn, fetcher, client)
    status = {r["url"]: r for r in conn.execute("SELECT * FROM source_registry")}
    assert not any("facebook" in u for u in status)
    assert not any("facebook" in p for p in claude.prompts)
    assert status["https://no.example/a"]["status"] == "blocked" and status["https://no.example/a"]["robots_allowed"] is False
    assert sum(r["status"] in ("active", "candidate") for r in status.values()) == 12
    assert status[results[0]]["format"] == "rss"
    assert {r["status"] for r in status.values()} == {"candidate", "blocked"}  # R8: nothing goes live by itself
    queries = one(conn, "SELECT sum(search_queries) FROM job_runs")
    assert one(conn, "SELECT sum(search_queries) FROM job_runs WHERE county_fips IS NULL") <= 25
    by_county = {r["county_fips"]: r["n"] for r in conn.execute(
        "SELECT county_fips, sum(search_queries)::int AS n FROM job_runs WHERE county_fips IS NOT NULL GROUP BY 1")}
    assert len(by_county) == 5 and by_county["37183"] == 6  # Wake: two for the county, one per town with streets
    assert max(by_county.values()) <= 8
    discovery.run(conn, fetcher, client)  # the season's queries are used up
    assert one(conn, "SELECT sum(search_queries) FROM job_runs") == queries


def test_dead_pages_are_dropped_and_unreadable_ones_are_marked(conn, claude, web, fetcher, monkeypatch):
    monkeypatch.setenv("BRAVE_API_KEY", "k")
    urls = ["https://a.example/ok", "https://b.example/gone", "https://c.example/refused"]
    web.html(urls[0], "Christmas lights")
    web.pages[urls[1]], web.pages[urls[2]] = (410, "text/html", ""), (403, "text/html", "")
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"web": {"results": [
        {"url": u, "title": u, "description": "d"} for u in urls]}})))
    claude.reply = lambda p: json.dumps({"results": [{"index": i, "useful": True, "source": "news", "seasons": ["christmas"], "confidence": 0.9}
                                                     for i in range(p.count("[https") or p.count("] https"))]})
    discovery.run(conn, fetcher, client)
    assert {r["url"]: r["fail_count"] for r in conn.execute("SELECT url, fail_count FROM source_registry")} == {urls[0]: 0, urls[2]: 1}


def test_auto_approval_can_be_switched_on_later(conn, claude, web, fetcher, monkeypatch):
    conn.execute("UPDATE settings SET value = 'true' WHERE key = 'source_auto_approve'")
    monkeypatch.setenv("BRAVE_API_KEY", "k")
    urls = ["https://a.example/x", "https://b.example/x"]
    for u in urls:
        web.html(u, "Christmas lights")
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"web": {"results": [
        {"url": u, "title": u, "description": "d"} for u in urls]}})))
    claude.reply = lambda p: json.dumps({"results": [{"index": i, "useful": True, "source": "news", "seasons": ["christmas"], "confidence": c}
                                                     for i, c in enumerate((0.9, 0.8))]})
    discovery.run(conn, fetcher, client)
    assert {r["url"]: r["status"] for r in conn.execute("SELECT url, status FROM source_registry")} == {urls[0]: "active", urls[1]: "candidate"}


def test_brave_cap_stops_discovery(conn, claude, fetcher, monkeypatch):
    monkeypatch.setenv("BRAVE_API_KEY", "k")
    conn.execute("UPDATE settings SET value = '2' WHERE key = 'brave_monthly_query_cap'")
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    with pytest.raises(runs.CapReached):
        discovery.run(conn, fetcher, client)
    assert one(conn, "SELECT sum(search_queries) FROM job_runs") == 2
    assert "brave_monthly_query_cap" in one(conn, "SELECT error FROM job_runs")


def test_a_missing_venue_address_is_looked_up_once(conn, claude, census, web, fetcher, monkeypatch):
    monkeypatch.setenv("BRAVE_API_KEY", "k")
    searches = []

    def brave(run, query, client):
        searches.append(query)
        return [{"url": "https://park.example", "title": "Dix Park", "description": "<strong>1412</strong> Glenwood Ave, Raleigh"}]
    monkeypatch.setattr(venues, "search", brave)
    add_source(conn)
    web.html(PAGE, "Christmas show at Dix Park, Mill Park, Oak Park and the Smith place")
    names = ["Dix Park", "Mill Park", "Oak Park", "Smith place", "Elm Park"]
    page = reply(*(show(conn, street_address=None, venue_name=n) for n in names))
    good = {"street_address": "1412 Glenwood Ave", "city": "Raleigh", "index": 0, "someone_lives_there": "no", "confidence": 0.95}
    answers = {"Dix Park": good, "Mill Park": good | {"street_address": "1420 Glenwood Ave"}, "Oak Park": good | {"confidence": 0.5},
               "Smith place": good | {"someone_lives_there": "yes"}, "Elm Park": good | {"street_address": None}}
    claude.reply = lambda p: json.dumps(answers[p[7:p.index(",")]]) if p.startswith("Venue: ") else page(p)
    scrape.run(conn, fetcher)
    conn.execute("UPDATE listings SET status = 'unverified'")  # an admin published them all
    for _ in range(2):  # the second run finds the same page again
        conn.execute("DELETE FROM fetched_docs")
        scrape.run(conn, fetcher)
    assert len(searches) == 5
    assert [r["venue_name"] for r in conn.execute("SELECT venue_name FROM public_shows WHERE lat IS NOT NULL")] == ["Dix Park"]
    assert one(conn, "SELECT count(*) FROM listings") == 5
    assert one(conn, "SELECT count(*) FROM listings WHERE private_doubt AND status = 'review'") == 1


def test_a_missing_key_is_logged_and_spends_nothing(conn, monkeypatch):
    monkeypatch.delenv("BRAVE_API_KEY", raising=False)
    runs.job_main("discovery", discovery.run, needs=("BRAVE_API_KEY",))
    assert conn.execute("SELECT error, search_queries FROM job_runs").fetchall() == [
        {"error": "skipped: BRAVE_API_KEY not set", "search_queries": 0}]


# ---------- Task 7 ----------

def test_threshold_sends_low_confidence_to_review_and_logs_spend(conn, claude, census, web, fetcher):
    add_source(conn)
    web.html(PAGE, "Christmas lights at 1412 Glenwood Ave, 1420 Glenwood Ave and nothing at the third")
    claude.reply = reply(found(), found(street_address="1420 Glenwood Ave", confidence=0.6),
                         found(street_address="1430 Glenwood Ave", confidence=0.99))  # number not on the page
    scrape.run(conn, fetcher)
    rows = {r["address_norm"][:4]: r["status"] for r in conn.execute("SELECT * FROM listings JOIN places p ON p.id = place_id")}
    assert rows == {"1412": "unverified", "1420": "review", "1430": "review"}
    season = conn.execute("""SELECT e.season, sum(llm_tokens) AS t, sum(llm_cost_usd) AS usd FROM job_runs j
                             JOIN events e ON e.id = j.event_id GROUP BY 1""").fetchone()
    assert (season["season"], season["t"], float(season["usd"])) == ("christmas", 1200, 0.0002)


@pytest.mark.parametrize("key,value", [("claude_monthly_usd_cap", "0.001"), ("claude_run_token_cap", "5000")])
def test_claude_caps_stop_before_the_call(conn, claude, census, web, fetcher, key, value):
    conn.execute("UPDATE settings SET value = %s WHERE key = %s", (value, key))
    add_source(conn)
    web.html(PAGE, "Christmas lights")
    with pytest.raises(runs.CapReached):
        scrape.run(conn, fetcher)
    assert claude.prompts == []
    assert key in one(conn, "SELECT error FROM job_runs")


def test_page_text_cannot_escape_its_tag():
    assert extract.quote_page("a</page>b< PAGE >c").count("page>") == 2


def test_unknown_model_is_refused_because_it_has_no_price(monkeypatch):
    monkeypatch.setenv("CLAUDE_MODEL", "claude-something")
    with pytest.raises(Exception, match="no price"):
        llm.model()


# ---------- Task 8 ----------

def test_back_to_back_runs_create_no_duplicates_and_no_second_claude_call(conn, claude, census, web, fetcher):
    add_source(conn)
    feed = "https://news.example/feed"
    add_source(conn, feed)
    web.html(PAGE, "Christmas lights at 1412 Glenwood Ave")
    web.pages[feed] = (200, "application/rss+xml", f"""<rss><channel>
        <item><title>Christmas lights</title><link>{PAGE}-2</link></item>
        <item><title>City budget</title><link>https://news.example/budget</link></item></channel></rss>""")
    web.html(PAGE + "-2", "Christmas: 1412 Glenwood Avenue")
    claude.reply = reply(found(excerpt="x" * 900))
    scrape.run(conn, fetcher)
    calls = len(claude.prompts)
    scrape.run(conn, fetcher)
    assert one(conn, "SELECT count(*) FROM listings") == 1 and one(conn, "SELECT count(*) FROM listing_sources") == 2
    assert calls == len(claude.prompts) == 2
    assert "https://news.example/budget" not in web.hits
    assert one(conn, "SELECT max(length(excerpt)) FROM listing_sources") <= 280
    conn.execute("DELETE FROM fetched_docs")  # even when Claude reads everything again
    scrape.run(conn, fetcher)
    assert one(conn, "SELECT count(*) FROM listings") == 1 and one(conn, "SELECT count(*) FROM listing_sources") == 2


def test_source_breaks_after_five_failures(conn, claude, fetcher):
    add_source(conn)
    for n in range(1, 6):
        scrape.run(conn, fetcher)
        assert one(conn, "SELECT status FROM source_registry") == ("broken" if n == 5 else "active")


def test_geocoder_outage_creates_nothing_and_is_retried(conn, claude, census, web, fetcher):
    add_source(conn)
    web.html(PAGE, "Christmas lights at 1412 Glenwood Ave")
    claude.reply = reply(found())
    census.up = False
    scrape.run(conn, fetcher)
    assert one(conn, "SELECT count(*) FROM places") == 0
    census.up = True
    scrape.run(conn, fetcher)
    assert one(conn, "SELECT count(*) FROM listings") == 1


def test_a_scrape_never_brings_back_a_hidden_listing(conn, claude, census, web, fetcher):
    add_source(conn)
    web.html(PAGE, "Christmas lights at 1412 Glenwood Ave")
    claude.reply = reply(found())
    scrape.run(conn, fetcher)
    conn.execute("UPDATE listings SET status = 'hidden'")
    conn.execute("DELETE FROM fetched_docs")
    scrape.run(conn, fetcher)
    assert one(conn, "SELECT status FROM listings") == "hidden"


def test_shows_need_a_permitted_event_a_date_in_season_and_a_venue(conn, claude, census, web, fetcher):
    add_source(conn)
    web.html(PAGE, "Christmas show 1412 Glenwood Ave")
    claude.reply = reply(show(conn, permitted_public_event=False), show(conn, days=90), show(conn, starts_at=None),
                         show(conn, venue_name=None))
    scrape.run(conn, fetcher)
    assert one(conn, "SELECT count(*) FROM listings") == 0


def test_a_show_with_dates_but_no_time_is_kept(conn, claude, census, web, fetcher):
    add_source(conn)
    web.html(PAGE, "Christmas show 1412 Glenwood Ave, 240 Oak Ridge Dr")
    day, last = conn.execute("""SELECT local_today('America/New_York')::text AS a, (local_today('America/New_York') + 1)::text AS b""") \
        .fetchone().values()
    claude.reply = reply(show(conn, starts_at=day), show(conn, starts_at=None, runs_until=last, title="Drive-through",
                                                         street_address="240 Oak Ridge Dr", city="Cary"))
    scrape.run(conn, fetcher)
    rows = conn.execute("SELECT to_char(starts_at AT TIME ZONE 'America/New_York', 'HH24:MI') AS t FROM public_shows").fetchall()
    assert [r["t"] for r in rows] == ["00:00", "00:00"]  # the map shows midnight as a date without a time

    # Another page knows the time: the same show gets it, and the first page read again doesn't add a copy.
    for start in (f"{day}T18:30", day):
        conn.execute("DELETE FROM fetched_docs")
        claude.reply = reply(show(conn, starts_at=start))
        scrape.run(conn, fetcher)
        rows = conn.execute("""SELECT to_char(starts_at AT TIME ZONE 'America/New_York', 'HH24:MI') AS t FROM public_shows
                               WHERE runs_until IS NULL""").fetchall()
        assert [r["t"] for r in rows] == ["18:30"]


def test_a_switched_off_county_is_neither_scraped_nor_starts_first(conn, claude, census, web, fetcher):
    for path, county in (("/wake", "37183"), ("/durham", "37063"), ("/region", None)):
        web.html(PAGE + path, "nothing")
        conn.execute("UPDATE source_registry SET county_fips = %s WHERE id = %s", (county, add_source(conn, PAGE + path)))
    conn.execute("UPDATE source_registry SET last_ok_at = now() WHERE county_fips = '37183'")
    areas.switch(conn, ["37063"], False)
    scrape.run(conn, fetcher)
    assert [h for h in web.hits if "robots" not in h] == [PAGE + "/region", PAGE + "/wake"]


def test_a_home_never_shows_its_address_as_a_public_show(conn, claude, census, web, fetcher):
    add_source(conn)
    web.html(PAGE, "Christmas 1412 Glenwood Ave 1420 Glenwood Ave 240 Oak Ridge Dr")
    claude.reply = reply(show(conn, someone_lives_there="yes"), show(conn, street_address="1420 Glenwood Ave", someone_lives_there="unsure"),
                         show(conn, street_address="240 Oak Ridge Dr", city="Cary"))
    scrape.run(conn, fetcher)
    assert [r["address"][:3] for r in conn.execute("SELECT address FROM public_shows")] == ["240"]
    assert one(conn, "SELECT count(*) FROM listings WHERE kind = 'house_display'") == 1
    # Another page calls the published venue a home: it waits for an admin, even if the first page is read again.
    home, again = found(street_address="240 Oak Ridge Dr", city="Cary"), show(conn, street_address="240 Oak Ridge Dr", city="Cary")
    for item in (home, again):
        conn.execute("DELETE FROM fetched_docs")
        claude.reply = reply(item)
        scrape.run(conn, fetcher)
        assert one(conn, "SELECT count(*) FROM public_shows") == 0
    conn.execute("UPDATE listings SET status = 'unverified' WHERE place_id = (SELECT id FROM places WHERE address_raw LIKE '240%')")
    conn.execute("DELETE FROM fetched_docs")
    claude.reply = reply(home)
    scrape.run(conn, fetcher)
    assert one(conn, "SELECT count(*) FROM public_shows") == 1  # the admin's decision holds


def test_a_nightly_show_is_one_listing_until_its_last_night(conn, claude, census, web, fetcher):
    add_source(conn)
    web.html(PAGE, "Christmas show 1412 Glenwood Ave")
    last = conn.execute("SELECT (local_today('America/New_York') + 1)::text AS d").fetchone()["d"]
    claude.reply = reply(show(conn, days=-3, runs_until=last, nightly_hours="6 to 9 PM"), show(conn, days=-3, title="Over"))
    scrape.run(conn, fetcher)
    (row,) = conn.execute("SELECT title, runs_until::text, nightly_hours FROM public_shows").fetchall()
    assert tuple(row.values()) == ("Light Show", last, "6 to 9 PM")

    answers = iter(["canceled", "scheduled"])
    claude.reply = lambda p: json.dumps({"status": next(answers), "new_date": None})
    show_status.run(conn, fetcher)
    show_status.run(conn, fetcher)  # same day, same page: not asked again
    assert one(conn, "SELECT show_status FROM listings") == "canceled"
    conn.execute("UPDATE listing_sources SET content_hash = 'yesterday'")
    show_status.run(conn, fetcher)
    assert one(conn, "SELECT show_status FROM listings") == "scheduled"
    conn.execute("UPDATE listings SET starts_at = starts_at - interval '3 days', runs_until = runs_until - 3")
    show_status.run(conn, fetcher)
    assert one(conn, "SELECT show_status FROM listings") == "completed"


def test_venue_without_a_street_address_waits_for_review(conn, claude, census, web, fetcher):
    add_source(conn)
    web.html(PAGE, "Christmas show at Dix Park")
    claude.reply = reply(show(conn, street_address=None))
    scrape.run(conn, fetcher)
    assert conn.execute("SELECT status, address_raw FROM listings JOIN places p ON p.id = place_id").fetchone() == {
        "status": "review", "address_raw": "Dix Park, Raleigh, NC"}


def test_a_venue_can_hold_several_shows(conn, claude, census, web, fetcher):
    add_source(conn)
    web.html(PAGE, "Christmas show 1412 Glenwood Ave")
    two = [show(conn, days=d, title=f"Night {d}") for d in (0, 1)]
    claude.reply = reply(*two, two[0])
    for _ in range(2):  # a second read adds nothing
        scrape.run(conn, fetcher)
        conn.execute("DELETE FROM fetched_docs")
    assert [r["title"] for r in conn.execute("SELECT title FROM public_shows ORDER BY starts_at")] == ["Night 0", "Night 1"]
    claude.reply = reply(found(street_address="1420 Glenwood Ave"), found(street_address="1420 Glenwood Ave"))
    scrape.run(conn, fetcher)
    assert one(conn, "SELECT count(*) FROM listings WHERE kind = 'house_display'") == 1


def test_a_region_stays_live_by_its_own_clock(conn, monkeypatch):
    """Freezes now() at 01:30 Eastern on the day after a season ends: 22:30 the night before in Los Angeles."""
    conn.execute("UPDATE regions SET is_active = TRUE, tz = 'America/Los_Angeles' WHERE name = 'Triad'")
    conn.execute("UPDATE events SET starts_on = '2026-11-20', ends_on = '2027-01-06' WHERE season = 'christmas'")
    body = one(conn, "SELECT pg_get_functiondef('local_today'::regproc)")

    def live_at(moment):
        conn.execute(body.replace("now()", f"timestamptz '{moment}'"))
        return [r["name"] for _, r in runs.live_events(conn)]
    assert live_at("2027-01-06 23:59-05") == ["Triangle", "Triad"]
    assert live_at("2027-01-07 01:30-05") == ["Triad"] == live_at("2027-01-07 02:59-05")
    assert live_at("2027-01-07 03:00-05") == []


# ---------- Task 9 ----------

def set_up_show(conn, claude, census, web, fetcher, days=0):
    add_source(conn)
    web.html(PAGE, "Christmas light show at Dix Park, 1412 Glenwood Ave")
    claude.reply = reply(show(conn, days))
    scrape.run(conn, fetcher)
    assert one(conn, "SELECT show_status FROM public_shows") == "scheduled"
    claude.reply = lambda p: json.dumps({"status": "canceled" if "CANCELED" in p else "scheduled", "new_date": None})


def test_canceled_page_shows_as_canceled_within_one_cycle(conn, claude, census, web, fetcher):
    set_up_show(conn, claude, census, web, fetcher)
    show_status.run(conn, fetcher)
    calls = len(claude.prompts)
    before = one(conn, "SELECT last_checked_at FROM public_shows")
    show_status.run(conn, fetcher)
    assert len(claude.prompts) == calls  # unchanged page: no Claude call, but the check time moves
    assert one(conn, "SELECT last_checked_at FROM public_shows") > before
    web.html(PAGE, "CANCELED: light show at Dix Park")
    show_status.run(conn, fetcher)
    assert one(conn, "SELECT show_status FROM public_shows") == "canceled"


def test_only_todays_shows_are_checked(conn, claude, census, web, fetcher):
    set_up_show(conn, claude, census, web, fetcher, days=2)
    calls = len(claude.prompts)
    show_status.run(conn, fetcher)
    assert len(claude.prompts) == calls


def test_rain_date_is_checked_again_on_the_new_day(conn, claude, census, web, fetcher):
    set_up_show(conn, claude, census, web, fetcher)
    tomorrow = (one(conn, "SELECT current_date") + dt.timedelta(days=1))
    claude.reply = lambda p: json.dumps({"status": "rain_date", "new_date": tomorrow.isoformat()})
    web.html(PAGE, "moved to tomorrow")
    show_status.run(conn, fetcher)
    assert conn.execute("SELECT show_status, rain_date FROM public_shows").fetchone() == {"show_status": "rain_date", "rain_date": tomorrow}
    conn.execute("UPDATE listings SET starts_at = starts_at - interval '1 day', rain_date = current_date")
    assert len(show_status.due_shows(conn)) == 1


# ---------- Fetching ----------

@pytest.mark.parametrize("url,blocked", [("https://m.facebook.com/x", True), ("https://old.reddit.com/r/x", True), ("https://redd.it/a", True),
                                         ("https://nextdoor.com", True), ("https://notfacebook.com", False), ("https://wral.com", False)])
def test_blocklist(url, blocked):
    assert domain_blocked(url) is blocked


def test_redirect_to_a_blocked_site_is_refused(web, fetcher):
    web.pages["https://a.example/x"] = (302, "text/html", "https://www.instagram.com/p/1")
    with pytest.raises(NotAllowed):
        fetcher.fetch("https://a.example/x")
    assert not any("instagram" in h for h in web.hits)


@pytest.mark.parametrize("host", ["127.0.0.1", "169.254.169.254", "10.0.0.5", "::1", "fd12::1", "localhost"])
def test_private_hosts_are_refused(host):
    with pytest.raises(NotAllowed):
        assert_public_host(host)


def test_kind_guard(conn, census):
    r = listings.resolve_typed(conn, "1412 Glenwood Ave, Raleigh")
    place = listings.upsert_place(conn, "house", "x", r)
    event = one(conn, "SELECT id FROM events WHERE season = 'christmas'")
    with pytest.raises(listings.NotListable):
        listings.upsert_listing(conn, place, event, "public_show", 0.9, {"starts_at": dt.datetime.now(dt.UTC)})


def test_a_run_starts_with_the_region_read_least(conn, claude, census, web, fetcher):
    conn.execute("UPDATE regions SET is_active = TRUE")
    add_source(conn)
    conn.execute("UPDATE source_registry SET last_ok_at = now()")
    other = PAGE + "/triad"
    conn.execute("UPDATE source_registry SET region_id = 2 WHERE id = %s", (add_source(conn, other),))
    web.html(PAGE, "nothing")
    web.html(other, "nothing")
    scrape.run(conn, fetcher)
    assert [h for h in web.hits if "robots" not in h] == [other, PAGE]
