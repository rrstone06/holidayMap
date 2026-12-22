# ruff: noqa: F811
"""Work Order 002 E: attractions, sponsors, towns, stats and the ad rules."""
import datetime as dt
import re
import shutil
import subprocess
from pathlib import Path

import psycopg
import pytest

from api import auth, deps
from jobs import scrape, show_status
from tests.test_api import boss, client, jpeg, scrape_house  # noqa: F401
from tests.test_jobs import PAGE, add_source, one, reply, show

VENUE = "240 Oak Ridge Dr, Cary, NC"


def today(conn) -> dt.date:
    return one(conn, "SELECT local_today('America/New_York')")


def attraction(boss, conn, **more) -> int:
    day = today(conn)
    said = boss("/sponsors/attractions", **{"name": "Lights at Oak Ridge", "address": VENUE, "season": "christmas",
                                            "starts_on": str(day - dt.timedelta(1)), "runs_until": str(day + dt.timedelta(2)),
                                            "price": "$25 per car", "ticket_url": "https://tickets.example/x", **more})
    assert said.startswith("Attraction saved"), said
    return one(conn, "SELECT max(id) FROM listings WHERE kind = 'attraction'")


def sponsor(boss, conn, product="featured_pin", days=1, **more) -> int:
    day = today(conn)
    said = boss("/sponsors", **{"business": "Oak Ridge Farm", "contact": "Pat", "product": product, "season": "christmas",
                                "starts_on": str(day), "ends_on": str(day + dt.timedelta(days)), "allowed": "true", **more})
    assert said.startswith("Saved as a draft"), said
    return one(conn, "SELECT max(id) FROM sponsorships")


def get(client, path, key):
    deps.RateLimit._hits.clear()
    return client.get(f"/{path}").json()[key]


def test_a_featured_attraction_is_labelled_first_and_ends_with_its_sponsorship(client, boss, conn, claude, web, fetcher):
    """E1."""
    add_source(conn)
    web.html(PAGE, "Christmas show 1412 Glenwood Ave, 240 Oak Ridge Dr")
    claude.reply = reply(show(conn))
    scrape.run(conn, fetcher)
    listing = attraction(boss, conn)
    (item,) = get(client, "attractions?season=christmas", "attractions")
    assert (item["featured"], item["label"], item["price_range"], item["ticket_url"]) == (False, None, "$25 per car", "https://tickets.example/x")
    paid = sponsor(boss, conn, listing_id=listing)
    assert not get(client, "attractions?season=christmas", "attractions")[0]["featured"]  # a draft shows nothing
    boss(f"/sponsors/{paid}", action="active")
    (item,) = get(client, "attractions?season=christmas", "attractions")
    assert item["featured"] and item["label"] == "Sponsored"
    conn.execute("UPDATE sponsorships SET starts_on = starts_on - 5, ends_on = local_today('America/New_York') - 1")
    assert not get(client, "attractions?season=christmas", "attractions")[0]["featured"]
    assert get(client, "attractions?season=halloween", "attractions") == []

    # The scraper doesn't add the same run again as a free show.
    conn.execute("DELETE FROM fetched_docs")
    claude.reply = reply(show(conn, street_address="240 Oak Ridge Dr", city="Cary"))
    scrape.run(conn, fetcher)
    assert len(get(client, "shows?season=christmas", "shows")) == 1
    conn.execute("UPDATE listings SET runs_until = local_today('America/New_York') - 1, starts_at = now() - interval '9 days' WHERE id = %s",
                 (listing,))
    assert get(client, "attractions?season=christmas", "attractions") == []


def test_a_show_can_become_an_attraction(client, boss, conn, claude, web, fetcher):
    add_source(conn)
    web.html(PAGE, "Christmas show 1412 Glenwood Ave")
    claude.reply = reply(show(conn))
    scrape.run(conn, fetcher)
    show_id = one(conn, "SELECT id FROM listings")
    assert "web address" in boss("/sponsors/convert", listing_id=show_id, ticket_url="javascript:alert(1)")
    assert boss("/sponsors/convert", listing_id=show_id, ticket_url="https://t.example/") .endswith("an attraction now.")
    assert get(client, "shows?season=christmas", "shows") == [] and len(get(client, "attractions?season=christmas", "attractions")) == 1


def test_a_house_can_never_be_sponsored(client, boss, conn, claude, web, fetcher):
    """E5."""
    scrape_house(conn, claude, web, fetcher)
    house = one(conn, "SELECT id FROM listings")
    day = str(today(conn))
    form = {"business": "x", "contact": "x", "product": "featured_pin", "season": "christmas", "starts_on": day, "ends_on": day}
    assert "political or adult" in boss("/sponsors", **form, listing_id=house)
    assert "Choose what" in boss("/sponsors", **form, listing_id=house, allowed="true")
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("""INSERT INTO sponsorships (business, contact, region_id, season, product, listing_id, starts_on, ends_on)
                        VALUES ('x', 'x', 1, 'christmas', 'featured_pin', %s, %s, %s)""", (house, day, day))
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE listings SET kind = 'attraction' WHERE id = %s", (house,))
    assert "already known as a house" in boss("/sponsors/attractions", name="x", address="1412 Glenwood Ave, Raleigh, NC", season="christmas",
                                starts_on=day, runs_until=day)
    terms = client.get("/terms").text
    assert all(rule in terms for rule in ("always labelled", "No one can sponsor a home", "never affects an opt-out or a report",
                                          "political or adult"))


def test_each_area_has_one_season_sponsor_and_an_empty_slot_shows_nothing(client, boss, conn, claude, web, fetcher):
    """E2."""
    scrape_house(conn, claude, web, fetcher)
    assert get(client, "regions", "regions")[0]["sponsors"] == []
    day = today(conn)
    form = {"csrf_token": re.search('name="csrf_token" value="([^"]+)"', client.get("/admin").text).group(1), "business": "Acme Tree Farm",
            "contact": "Pat", "product": "season_sponsor", "season": "christmas", "region_id": "1", "starts_on": str(day),
            "ends_on": str(day), "link_url": "https://acme.example/", "allowed": "true"}
    assert "Saved as a draft" in client.post("/admin/sponsors", data=form, files={"logo": ("l.jpg", jpeg())}).text
    first = one(conn, "SELECT max(id) FROM sponsorships")
    boss(f"/sponsors/{first}", action="active")
    (s,) = get(client, "regions", "regions")[0]["sponsors"]
    assert (s["name"], s["season"], s["label"], s["link"]) == ("Acme Tree Farm", "christmas", "Sponsored", "https://acme.example/")
    logo = client.get(s["logo"])
    assert logo.headers["content-type"] == "image/png" and b"secret location" not in logo.content
    second = sponsor(boss, conn, "season_sponsor", region_id=1)
    assert "already has a season sponsor" in boss(f"/sponsors/{second}", action="active")
    boss(f"/sponsors/{first}", action="canceled")
    assert client.get(s["logo"]).status_code == 404 and get(client, "regions", "regions")[0]["sponsors"] == []


def test_a_verified_town_edits_its_show(client, boss, conn, claude, web, fetcher, monkeypatch):
    """E3."""
    add_source(conn)
    web.html(PAGE, "Christmas show 240 Oak Ridge Dr")
    claude.reply = reply(show(conn, street_address="240 Oak Ridge Dr", city="Cary"))
    scrape.run(conn, fetcher)
    listing = one(conn, "SELECT id FROM listings")

    def sign_in(email):
        deps.RateLimit._hits.clear()
        monkeypatch.setattr(auth, "verify_google", lambda t: deps.GoogleUser("t", email))
        where = client.get("/town/login", follow_redirects=False).headers["location"]
        return client.get("/auth/callback", params={"code": "c", "state": re.search("state=([^&]+)", where).group(1)})

    assert "Sign in with Google" in client.get("/town").text
    assert sign_in("mayor@gmail.com").status_code == 403
    page = sign_in("clerk@carync.example").text
    token = {"csrf_token": re.search('name="csrf_token" value="([^"]+)"', page).group(1)}
    assert client.post(f"/town/shows/{listing}/claim", data=token).status_code == 403
    client.post("/town/request", data={**token, "name": "Cary", "state": "NC"})
    assert client.post(f"/town/shows/{listing}/claim", data=token).status_code == 403  # not approved yet
    town = one(conn, "SELECT id FROM towns")
    boss(f"/sponsors/towns/{town}", action="approved", name="Cary")
    assert "Claim this show" in client.get("/town").text
    start = f"{today(conn)}T20:15"
    edit = {**token, "starts_at": start, "show_status": "delayed", "nightly_hours": "", "rain_date": "", "runs_until": ""}
    assert client.post(f"/town/shows/{listing}", data=edit).status_code == 404  # claim first
    assert client.post(f"/town/shows/{listing}/claim", data={"csrf_token": "forged"}).status_code == 403
    client.post(f"/town/shows/{listing}/claim", data=token)
    assert "Saved" in client.post(f"/town/shows/{listing}", data=edit).text
    (item,) = get(client, "shows?season=christmas", "shows")
    assert item["official"] and item["show_status"] == "delayed" and item["starts_at"].startswith(start) and not item["featured"]
    assert one(conn, "SELECT count(*) FROM town_edits WHERE email = 'clerk@carync.example'") == 2

    # Neither job overrides the town or repeats its show at the old time.
    conn.execute("DELETE FROM fetched_docs")
    scrape.run(conn, fetcher)
    show_status.run(conn, fetcher)
    (item,) = get(client, "shows?season=christmas", "shows")
    assert item["show_status"] == "delayed"

    paid = sponsor(boss, conn, "verified_town", region_id=1, town_id=town)  # the paid tier
    boss(f"/sponsors/{paid}", action="active")
    assert get(client, "shows?season=christmas", "shows")[0]["label"] == "Sponsored"
    boss(f"/sponsors/towns/{town}", action="blocked", name="Cary")
    (item,) = get(client, "shows?season=christmas", "shows")
    assert not item["official"] and not item["featured"] and not item["starts_at"].startswith(start)
    assert client.post(f"/town/shows/{listing}", data=edit).status_code == 403


def test_stats_count_taps_without_knowing_who(client, boss, conn, claude, web, fetcher):
    """E4."""
    listing = attraction(boss, conn)
    paid = sponsor(boss, conn, listing_id=listing, business="=cmd()")
    boss(f"/sponsors/{paid}", action="active")
    scrape_house(conn, claude, web, fetcher)
    block = one(conn, "SELECT block_id FROM public_block_pins")
    for subject, item, event in [("listing", listing, "view")] * 3 + [("listing", listing, "ticket"), ("block", block, "view"),
                                                                      ("listing", 999999, "view"), ("block", 999999, "view")]:
        r = client.post("/stats", json={"subject": subject, "id": item, "event": event})
        assert r.status_code == 204 and "set-cookie" not in r.headers
    rows = conn.execute("SELECT subject, subject_id, event, n FROM daily_stats ORDER BY subject, event").fetchall()
    assert [tuple(r.values()) for r in rows] == [("block", 0, "view", 1), ("listing", listing, "ticket", 1), ("listing", listing, "view", 3)]
    columns = {r["column_name"] for r in conn.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'daily_stats'")}
    assert columns == {"day", "region_id", "subject", "subject_id", "event", "n"}  # nothing about the visitor
    assert client.post("/stats", json={"subject": "listing", "id": 1, "event": "buy"}).status_code == 422
    report = client.get(f"/admin/sponsors/{paid}/report.csv").text
    assert f"{today(conn)},Lights at Oak Ridge,3,1,0,0" in report and "Total,,3,1,0,0" in report and "'=cmd()" in report
    client.cookies.clear()
    assert client.get(f"/admin/sponsors/{paid}/report.csv", follow_redirects=False).status_code == 303


def test_the_map_never_renders_a_featured_item_without_its_label():
    """E5: runs the map's own code in a small stand-in for the page, with an API answer whose label is missing."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    out = subprocess.run([node, str(Path(__file__).parent / "render_labels.js")], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stdout + out.stderr
