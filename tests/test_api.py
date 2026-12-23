import io
import re

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from api import auth, deps, submit
from api.main import app
from jobs import scrape
from shared import db, listings
from tests.test_jobs import PAGE, add_source, found, one, reply, show

ADDRESS = "1412 Glenwood Ave, Raleigh, NC"


def jpeg(gps=True) -> bytes:
    img, exif = Image.new("RGB", (40, 30), "red"), Image.Exif()
    if gps:
        exif[0x010E] = "secret location"
        exif.get_ifd(0x8825)[1] = "N"
    out = io.BytesIO()
    img.save(out, "JPEG", exif=exif)
    return out.getvalue()


@pytest.fixture
def client(conn, census, bucket):
    deps.RateLimit._hits.clear()
    app.dependency_overrides[deps.google_user] = lambda: deps.GoogleUser("g1", "owner@example.com")
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


@pytest.fixture
def boss(client, conn, monkeypatch):
    """A signed-in admin: goes through the real callback, with Google's two calls faked."""
    conn.execute("INSERT INTO admin_users (email) VALUES ('boss@example.com')")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "s")
    monkeypatch.setattr(auth.httpx, "post", lambda *a, **k: type("R", (), {"raise_for_status": lambda s: None,
                                                                             "json": lambda s: {"id_token": "t"}})())
    monkeypatch.setattr(auth, "verify_google", lambda t: deps.GoogleUser("boss-sub", "boss@example.com"))
    state = re.search("state=([^&]+)", client.get("/admin/login", follow_redirects=False).headers["location"]).group(1)
    assert client.get(f"/auth/callback?code=c&state={state}", follow_redirects=False).status_code == 303
    html = client.get("/admin").text
    token = re.search('name="csrf_token" value="([^"]+)"', html).group(1)

    def post(path, **data):
        resp = client.post(f"/admin{path}", data={"csrf_token": token, **data})
        assert resp.status_code == 200, resp.text
        return re.search('role="status">([^<]+)', resp.text).group(1)
    return post


def scrape_house(conn, claude, web, fetcher, address="1412 Glenwood Ave", confidence=0.9):
    add_source(conn)
    web.html(PAGE, f"Christmas lights at {address}")
    claude.reply = reply(found(street_address=address, confidence=confidence))
    scrape.run(conn, fetcher)


def pins(client):
    deps.RateLimit._hits.clear()
    return client.get("/pins?season=christmas&bbox=-80,35,-78,36").json()["pins"]


# ---------- Task 13 ----------

def test_no_endpoint_returns_a_house_address_or_point(client, conn, claude, web, fetcher):
    scrape_house(conn, claude, web, fetcher)
    conn.execute("UPDATE places SET geom_exact = ST_MakePoint(-78.6512345, 35.8054321)::geography WHERE kind = 'house'")
    add_source(conn, PAGE + "2")
    web.html(PAGE + "2", "Christmas show 240 Oak Ridge Dr")
    claude.reply = reply(show(conn, street_address="240 Oak Ridge Dr", city="Cary"))
    scrape.run(conn, fetcher)
    bodies = [client.get(u) for u in ("/regions", "/pins?season=christmas&bbox=-80,35,-78,36", "/shows?season=christmas", "/health", "/attractions?season=christmas", "/town", "/nominate",
                                       "/", "/privacy", "/terms", "/opt-out")]
    assert all(b.status_code == 200 for b in bodies)
    pin = bodies[1].json()["pins"][0]
    assert pin["street"] == "Glenwood Ave" and pin["display_count"] == 1
    assert bodies[2].json()["shows"][0]["address"].startswith("240 Oak Ridge Dr")
    assert bodies[0].json()["regions"][0]["name"] == "Triangle"
    house = conn.execute("SELECT * FROM places WHERE kind = 'house'").fetchone()
    for secret in (house["address_raw"], house["address_norm"], "1412", "78.65123", "35.80543", "address_raw", "address_norm", "geom_exact"):
        pattern = r"\b1412\b" if secret == "1412" else re.escape(secret)  # microseconds may contain 1412
        for b in bodies:
            assert not re.search(pattern, b.text, re.I), f"{secret} in {b.url}"
    gets = {r.path for r in app.routes if "GET" in getattr(r, "methods", ()) and not r.path.startswith("/admin")}
    if gets:  # a new public GET must be added to `bodies` above
        assert gets <= {"/regions", "/pins", "/shows", "/attractions", "/town", "/town/login", "/nominate", "/nominate/login", "/sponsors/{sponsor_id}/logo.png", "/health", "/", "/privacy", "/terms", "/opt-out", "/opt-out/confirm",
                        "/auth/callback", "/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc",
                        # admin agent sign-in and MCP: metadata, a sign-in redirect and a 405; no listing data (tests/test_agent.py)
                        "/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp",
                        "/.well-known/oauth-authorization-server", "/oauth/authorize", "/mcp"}


@pytest.mark.parametrize("table", ["places", "listings", "opt_outs", "visible_listings", "nominations", "regions"])
def test_postgres_itself_refuses_tables_to_public_endpoints(client, table):
    with pytest.raises(psycopg.errors.InsufficientPrivilege), db.public_connection() as c:
        c.execute(f"SELECT 1 FROM {table}")
    with db.connection() as c:  # the role does not leak into the pooled connection
        c.execute("SELECT 1 FROM places")


def test_rate_limit_and_bad_bbox(client):
    assert client.get("/pins?season=christmas&bbox=1,2,3").status_code == 422
    codes = [client.get("/regions").status_code for _ in range(245)]  # more than two windows allow, so a minute can turn mid-test
    assert codes[0] == 200 and 429 in codes


def test_region_stays_hidden_below_its_minimum(client, conn, claude, web, fetcher):
    scrape_house(conn, claude, web, fetcher)
    conn.execute("UPDATE regions SET min_pins = 2")
    assert pins(client) == []


# ---------- Task 10 ----------

def test_approved_nomination_lands_on_its_block(client, boss, conn, bucket):
    r = client.post("/nominations", data={"season": "christmas", "address": "1512 glenwood avenue, raleigh"},
                    files={"photo": ("a.jpg", jpeg(), "image/jpeg")})
    assert r.status_code == 201, r.text
    key, stored = next(iter(bucket.items()))
    assert one(conn, "SELECT photo_url FROM nominations") == key  # the key only, never a link
    assert not Image.open(io.BytesIO(stored)).getexif() and b"secret location" not in stored
    assert pins(client) == []
    assert boss(f"/nominations/{r.json()['id']}", action="approve") == "Nomination approved and listed."
    block = one(conn, "SELECT id FROM street_blocks WHERE tlid = 2")
    assert [(p["block_id"], p["display_count"]) for p in pins(client)] == [(block, 1)]


def test_sign_in_is_required(client):
    app.dependency_overrides.clear()
    assert client.post("/opt-out", json={"address": ADDRESS}).status_code == 401
    assert client.post("/nominations", data={"season": "christmas", "address": ADDRESS}).status_code == 401
    assert client.post("/claims", data={"address": ADDRESS}, files={"photo": ("a", b"x")}).status_code == 401
    assert client.get("/admin", follow_redirects=False).headers["location"] == "/admin/login"


# ---------- Task 11 ----------

def test_opt_out_hides_at_once_and_a_rescrape_is_blocked(client, conn, claude, web, fetcher):
    scrape_house(conn, claude, web, fetcher)
    assert len(pins(client)) == 1
    assert client.post("/opt-out", json={"address": "1412 GLENWOOD AVENUE, Raleigh NC 27608"}).status_code == 200
    assert pins(client) == [] and one(conn, "SELECT status FROM listings") == "hidden"
    conn.execute("DELETE FROM fetched_docs")
    conn.execute("DELETE FROM listings")
    scrape.run(conn, fetcher)
    assert one(conn, "SELECT count(*) FROM listings") == 0
    assert one(conn, "SELECT items_blocked FROM job_runs ORDER BY id DESC LIMIT 1") == 1


def test_opt_out_covers_the_typed_and_the_postal_spelling(client, conn, claude, web, fetcher):
    client.post("/opt-out", json={"address": "1412 Glenwood Ave, Postal City, NC"})
    keys = {r["address_norm"] for r in conn.execute("SELECT address_norm FROM opt_outs")}
    assert keys == {"1412 GLENWOOD AVE POSTAL CITY NC", "1412 GLENWOOD AVE RALEIGH NC"}
    scrape_house(conn, claude, web, fetcher)
    assert one(conn, "SELECT count(*) FROM listings") == 0


def test_opt_out_works_while_the_geocoder_is_down_and_is_completed_later(client, conn, census):
    census.up = False
    assert client.post("/opt-out", json={"address": "1412 Glenwood Ave, Postal City, NC"}).status_code == 200
    census.up = True
    assert listings.retry_opt_outs(conn) == 1
    assert listings.is_opted_out(conn, ["1412 GLENWOOD AVE RALEIGH NC"])
    assert listings.retry_opt_outs(conn) == 0


def test_emailed_link(client, conn, claude, web, fetcher, monkeypatch):
    scrape_house(conn, claude, web, fetcher)
    sent = []
    monkeypatch.setattr(submit.mail, "send_opt_out_link", lambda to, link, hours: sent.append(link))
    assert client.post("/opt-out/link", json={"address": ADDRESS, "email": "a@b.com"}).status_code == 202
    token = sent[0].split("token=")[1]
    assert one(conn, "SELECT count(*) FROM opt_out_links WHERE token_hash = %s", token) == 0  # stored hashed
    assert "Remove this address?" in client.get("/opt-out/confirm", params={"token": token}).text
    assert len(pins(client)) == 1  # opening the link changes nothing
    assert "Address removed" in client.post("/opt-out/confirm", data={"token": token}).text
    assert pins(client) == []
    assert client.post("/opt-out/confirm", data={"token": token}).status_code == 410


# ---------- Task 12 ----------

def test_approved_claim_relists_an_opted_out_house(client, boss, conn, claude, web, fetcher):
    scrape_house(conn, claude, web, fetcher)
    client.post("/opt-out", json={"address": ADDRESS})
    r = client.post("/claims", data={"address": ADDRESS}, files={"photo": ("a.jpg", jpeg(), "image/jpeg")})
    assert r.status_code == 201 and pins(client) == []
    assert "Opted out by owner@example.com" in client.get("/admin").text
    boss(f"/claims/{r.json()['id']}", action="approve")
    assert pins(client)[0]["verified_count"] == 1 and one(conn, "SELECT status FROM listings") == "claimed"


def signed_in_as(sub):
    app.dependency_overrides[deps.optional_google_user] = lambda: deps.GoogleUser(sub, f"{sub}@example.com")


def test_only_a_signed_in_privacy_report_hides_at_once(client, conn, claude, web, fetcher):
    scrape_house(conn, claude, web, fetcher)
    body = {"block_id": pins(client)[0]["block_id"], "reason": "privacy"}
    r = client.post("/reports", json=body)
    assert (r.status_code, r.json()) == (202, {"status": "received"})
    assert len(pins(client)) == 1
    assert client.post("/reports", json=body, headers={"authorization": "Bearer junk"}).status_code == 401
    assert len(pins(client)) == 1
    signed_in_as("g7")
    client.post("/reports", json=body)
    assert pins(client) == []
    assert conn.execute("SELECT reporter_google_sub FROM reports").fetchall() == [{"reporter_google_sub": "g7"}]  # replaced


def test_anonymous_privacy_reports_count_toward_the_threshold(client, conn, claude, web, fetcher):
    scrape_house(conn, claude, web, fetcher)
    for agent, left in (("a", 1), ("b", 1), ("c", 0)):
        client.post("/reports", json={"address": ADDRESS, "reason": "privacy"}, headers={"user-agent": agent})
        assert len(pins(client)) == left


def test_upheld_privacy_report_blocks_the_next_season(client, boss, conn, claude, web, fetcher):
    scrape_house(conn, claude, web, fetcher)
    client.post("/reports", json={"address": ADDRESS, "reason": "privacy"})
    assert "Block address for good" in client.get("/admin").text
    listing = one(conn, "SELECT id FROM listings")
    assert boss(f"/reports/{listing}", action="block") == "Address blocked in every season."
    assert pins(client) == [] and one(conn, "SELECT status FROM listings") == "hidden"
    row = conn.execute("SELECT source, email, google_sub, token_hash FROM opt_outs").fetchone()
    assert row == {"source": "admin", "email": "boss@example.com", "google_sub": None, "token_hash": None}
    conn.execute("UPDATE events SET starts_on = current_date - 400, ends_on = current_date - 370 WHERE season = 'christmas'")
    conn.execute("INSERT INTO events (season, year, starts_on, ends_on) VALUES ('christmas', 2027, current_date, current_date + 9)")
    conn.execute("DELETE FROM fetched_docs")
    scrape.run(conn, fetcher)
    assert one(conn, "SELECT items_blocked FROM job_runs ORDER BY id DESC LIMIT 1") == 1
    assert one(conn, "SELECT count(*) FROM listings") == 1


def test_hiding_for_a_season_does_not_block_and_other_reports_cannot(client, boss, conn, claude, web, fetcher):
    scrape_house(conn, claude, web, fetcher)
    listing = one(conn, "SELECT id FROM listings")
    client.post("/reports", json={"address": ADDRESS, "reason": "not_decorated"})
    assert "Block address for good" not in client.get("/admin").text
    with pytest.raises(AssertionError, match="Only a privacy report"):
        boss(f"/reports/{listing}", action="block")
    assert boss(f"/reports/{listing}", action="hide") == "Listing hidden for this season."
    assert one(conn, "SELECT count(*) FROM opt_outs") == 0 and one(conn, "SELECT review FROM reports") == "approved"


def test_other_reports_need_three_viewers(client, conn, claude, web, fetcher):
    scrape_house(conn, claude, web, fetcher)
    body = {"address": ADDRESS, "reason": "not_decorated"}
    for agent, left in (("a", 1), ("a", 1), ("b", 1), ("c", 0)):
        client.post("/reports", json=body, headers={"user-agent": agent})
        assert len(pins(client)) == left


def test_report_does_not_reveal_whether_an_address_is_listed(client, census):
    r = client.post("/reports", json={"address": "1499 Glenwood Ave, Raleigh", "reason": "privacy"})
    assert (r.status_code, r.json()) == (202, {"status": "received"})
    census.up = False
    assert client.post("/reports", json={"address": ADDRESS, "reason": "privacy"}).status_code == 202


# ---------- Task 14 ----------

def test_every_queue_can_be_cleared_from_the_page(client, boss, conn, claude, web, fetcher):
    scrape_house(conn, claude, web, fetcher, confidence=0.5)
    conn.execute("UPDATE source_registry SET status = 'candidate', url = 'javascript:alert(1)', title = '<b>x</b>'")
    ids = [client.post("/nominations", data={"season": "christmas", "address": a}).json()["id"]
           for a in ("1512 Glenwood Ave, Raleigh", "1 Nowhere Rd, Raleigh")]
    claim = client.post("/claims", data={"address": "240 Oak Ridge Dr, Cary"}, files={"photo": ("a.jpg", jpeg(), "image/jpeg")}).json()["id"]
    html = client.get("/admin").text
    assert "javascript:alert" not in re.sub(r">[^<]*<", "><", html) and "<b>x</b>" not in html
    listing, source = one(conn, "SELECT id FROM listings"), one(conn, "SELECT id FROM source_registry")
    boss(f"/listings/{listing}", action="publish")
    boss(f"/sources/{source}", action="approve")
    boss(f"/nominations/{ids[0]}", action="approve")
    assert "If the street is new" in boss(f"/nominations/{ids[1]}", action="approve")
    boss(f"/nominations/{ids[1]}", action="reject")
    boss(f"/claims/{claim}", action="reject")
    client.post("/reports", json={"address": ADDRESS, "reason": "privacy"})
    assert '<span data-count="reports">1</span>' in client.get("/admin").text
    boss(f"/reports/{listing}", action="keep")
    assert one(conn, "SELECT status FROM listings WHERE id = %s", listing) == "unverified"
    html = client.get("/admin").text
    assert html.count("Nothing waiting.") == 5
    assert "Christmas 2026" in html and "1,200" in html  # spend per season


def test_opted_out_listing_in_review_can_still_be_cleared(client, boss, conn, claude, web, fetcher):
    scrape_house(conn, claude, web, fetcher, confidence=0.5)
    listing = one(conn, "SELECT id FROM listings")
    conn.execute("INSERT INTO opt_outs (address_norm, email, google_sub, confirmed_at) VALUES ('1412 GLENWOOD AVE RALEIGH NC', 'x', 'g', now())")
    assert "opted out" in boss(f"/listings/{listing}", action="publish")
    assert one(conn, "SELECT count(*) FROM listings") == 0


def test_venue_can_be_given_an_address(client, boss, conn, claude, web, fetcher):
    add_source(conn)
    web.html(PAGE, "Christmas show at Dix Park")
    claude.reply = reply(show(conn, street_address=None))
    scrape.run(conn, fetcher)
    listing = one(conn, "SELECT id FROM listings")
    conn.execute("UPDATE listings SET status = 'unverified'")  # published before publishing needed an address
    assert "Dix Park" in client.get("/admin").text
    assert boss(f"/listings/{listing}", action="publish").startswith("Give it an address")
    assert boss(f"/listings/{listing}", action="locate", address="1412 Glenwood Ave, Raleigh").startswith("Address set")
    shows = client.get("/shows?season=christmas").json()["shows"]
    assert shows[0]["venue_name"] == "Dix Park" and shows[0]["lat"] == 35.805


def test_admin_needs_csrf_and_a_current_admin_row(client, boss, conn):
    assert client.post("/admin/sources/1", data={"action": "approve"}).status_code == 403
    conn.execute("DELETE FROM admin_users")
    assert client.get("/admin", follow_redirects=False).status_code == 303


def test_states_areas_and_counties_switch_on_and_off(client, boss, conn, claude, web, fetcher, monkeypatch):
    from api import admin
    loads = []
    monkeypatch.setattr(admin, "_load_streets", lambda: loads.append(1))
    scrape_house(conn, claude, web, fetcher)
    assert len(pins(client)) == 1
    page = client.get("/admin").text
    assert "Wake County" in page and "Guilford County" in page and "Fairfax County" not in page
    assert "Fairfax County" in client.get("/admin?state=VA").text

    boss("/areas", level="county", key="37183", action="off")  # Wake, where the house is
    assert pins(client) == [] and "37183" not in one(conn, "SELECT county_fips FROM regions WHERE name = 'Triangle'")
    boss("/areas", level="county", key="37183", action="on")
    assert len(pins(client)) == 1 and not loads  # its streets were already in

    assert boss("/areas", level="area", key="VA|Richmond area", action="on").startswith("30 counties on. Loading streets for 30")
    assert loads and one(conn, "SELECT is_active FROM regions WHERE state = 'VA'") is False
    boss("/areas", level="state", key="VA", action="off")
    assert one(conn, "SELECT count(*) FROM counties WHERE is_on AND state = 'VA'") == 0
    boss("/areas", level="state", key="NC", action="on")
    assert one(conn, "SELECT count(*) FROM counties WHERE is_on AND state = 'NC'") == 100
    assert client.post("/admin/areas", data={"level": "state", "key": "NC", "action": "off"}).status_code == 403


def test_nominating_from_a_phone_on_a_street_the_census_does_not_have(client, boss, conn, monkeypatch):
    monkeypatch.setattr(auth, "verify_google", lambda t: deps.GoogleUser("v", "visitor@example.com"))
    assert "Sign in with Google" in client.get("/nominate").text
    assert client.post("/nominate", data={"season": "christmas", "address": ADDRESS}).status_code == 401
    where = client.get("/nominate/login", follow_redirects=False).headers["location"]
    page = client.get("/auth/callback", params={"code": "c", "state": re.search("state=([^&]+)", where).group(1)}).text
    form = {"csrf_token": re.search('name="csrf_token" value="([^"]+)"', page).group(1), "season": "christmas"}
    assert client.post("/nominate", data={**form, "csrf_token": "x", "address": ADDRESS}).status_code == 403
    assert "full street address" in client.post("/nominate", data={**form, "address": "somewhere"}).text
    for number in (1108, 1112):
        r = client.post("/nominate", data={**form, "address": f"{number} Brandnew St, Raleigh, NC", "notes": "music"},
                        files={"photo": ("", b"", "application/octet-stream")})
        assert "we got it" in r.text
    first, second = (r["id"] for r in conn.execute("SELECT id FROM nominations WHERE submitter_email = 'visitor@example.com' ORDER BY id"))
    lng, lat = conn.execute("""SELECT ST_X(geom_pin::geometry) AS x, ST_Y(geom_pin::geometry) AS y FROM street_blocks
                               WHERE name_norm = 'GLENWOOD AVE' LIMIT 1""").fetchone().values()
    ends = {"end_a": f"{lat:.5f}, {lng:.5f}", "end_b": f"{lat + 0.002:.5f}, {lng:.5f}"}
    assert "If the street is new" in boss(f"/nominations/{first}", action="approve")
    assert "two ends" in boss(f"/nominations/{first}", action="approve", **{**ends, "end_b": ends["end_a"]})
    assert "both ends" in boss(f"/nominations/{first}", action="approve", end_a=ends["end_a"])
    assert "switched on" in boss(f"/nominations/{first}", action="approve", end_a="40.1000, -100.1000", end_b="40.1020, -100.1000")
    assert boss(f"/nominations/{first}", action="approve", **ends) == "Nomination approved and listed."
    assert boss(f"/nominations/{second}", action="approve") == "Nomination approved and listed."  # the block is known now
    (pin,) = pins(client)
    assert (pin["street"], pin["display_count"]) == ("Brandnew St", 2) and abs(pin["lat"] - lat - 0.001) < 1e-4


# ---------- 001-R1: pages, sign-in, photos ----------

def test_public_pages_need_no_sign_in(client, monkeypatch):
    app.dependency_overrides.clear()
    monkeypatch.setenv("CONTACT_EMAIL", "help@example.com")
    for path, words in (("/", "Homes stay private"), ("/privacy", "never publishes a home"), ("/terms", "trespass"), ("/opt-out", "Remove an address")):
        r = client.get(path)
        assert r.status_code == 200 and words in r.text, path
        assert all(f'href="{link}"' in r.text for link in ("/privacy", "/terms", "/opt-out"))
    assert "mailto:help@example.com" in client.get("/privacy").text


def google_says(monkeypatch, user):
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "s")
    sent = []
    monkeypatch.setattr(auth.httpx, "post", lambda *a, **k: sent.append(k["data"]) or type("R", (), {
        "raise_for_status": lambda s: None, "json": lambda s: {"id_token": "t"}})())
    monkeypatch.setattr(auth, "verify_google", lambda t: user)
    return sent


def test_opt_out_page_with_google(client, conn, claude, web, fetcher, monkeypatch):
    scrape_house(conn, claude, web, fetcher)
    sent = google_says(monkeypatch, deps.GoogleUser("g5", "me@example.com"))
    assert client.post("/opt-out/google", data={"address": "nowhere"}).status_code == 422
    where = client.post("/opt-out/google", data={"address": ADDRESS}, follow_redirects=False).headers["location"]
    assert "redirect_uri=http%3A%2F%2Ftestserver%2Fauth%2Fcallback" in where and len(pins(client)) == 1
    state = re.search("state=([^&]+)", where).group(1)
    assert client.get("/auth/callback?code=c&state=forged").status_code == 400
    assert client.get(f"/auth/callback?code=c&state={state}").status_code == 400  # a failed try spends the state
    where = client.post("/opt-out/google", data={"address": ADDRESS}, follow_redirects=False).headers["location"]
    r = client.get("/auth/callback", params={"code": "c", "state": re.search("state=([^&]+)", where).group(1)})
    assert "Address removed" in r.text and pins(client) == []
    assert sent[-1]["redirect_uri"] == "http://testserver/auth/callback"
    assert client.get("/admin", follow_redirects=False).status_code == 303  # signing in to opt out opens nothing else


def test_opt_out_page_with_email(client, conn, monkeypatch):
    sent = []
    monkeypatch.setattr(submit.mail, "send_opt_out_link", lambda to, link, hours: sent.append(to))
    assert "Enter your email address" in client.post("/opt-out/email", data={"address": ADDRESS}).text
    assert "Check your email" in client.post("/opt-out/email", data={"address": ADDRESS, "email": "a@b.com"}).text
    assert sent == ["a@b.com"]


def test_non_admin_cannot_sign_in_to_admin(client, monkeypatch):
    google_says(monkeypatch, deps.GoogleUser("x", "x@example.com"))
    where = client.get("/admin/login", follow_redirects=False).headers["location"]
    r = client.get("/auth/callback", params={"code": "c", "state": re.search("state=([^&]+)", where).group(1)})
    assert r.status_code == 403 and client.get("/admin", follow_redirects=False).status_code == 303


def test_photos_are_admin_only_signed_and_short_lived(client, boss, conn, bucket):
    client.post("/nominations", data={"season": "christmas", "address": ADDRESS}, files={"photo": ("a.jpg", jpeg(), "image/jpeg")})
    key = next(iter(bucket))
    assert f'src="/admin/{key}"' in client.get("/admin").text
    link = client.get(f"/admin/{key}", follow_redirects=False).headers["location"]
    assert link.startswith(f"https://photos.s3.example/{key}?") and "X-Amz-Expires=300" in link and "X-Amz-Signature=" in link
    client.cookies.clear()
    assert client.get(f"/admin/{key}", follow_redirects=False).headers["location"] == "/admin/login"


def test_photo_limit_and_cleanup(client, conn, bucket):
    form = {"season": "christmas", "address": ADDRESS}
    big = client.post("/nominations", data=form, files={"photo": ("a.jpg", b"x" * (5 * 1024 * 1024 + 1), "image/jpeg")})
    assert big.status_code == 413 and bucket == {}
    conn.execute("ALTER TABLE nominations ADD CONSTRAINT nope CHECK (notes IS NULL)")
    with pytest.raises(psycopg.errors.CheckViolation):
        client.post("/nominations", data=form | {"notes": "x"}, files={"photo": ("a.jpg", jpeg(), "image/jpeg")})
    assert bucket == {}  # no photo is left behind without a nomination


def test_preflight_catches_a_public_bucket_and_never_raises(monkeypatch, bucket, caplog):
    from shared import preflight
    monkeypatch.setattr(preflight.httpx, "get", lambda url, **k: httpx.Response(200, content=b"preflight"))
    with caplog.at_level("INFO"):
        preflight.main()
    assert "photos are PUBLIC" in caplog.text and bucket == {}


def test_show_times_use_the_regions_own_offset(client, conn, claude, web, fetcher):
    add_source(conn)
    web.html(PAGE, "Christmas show 1412 Glenwood Ave")
    claude.reply = reply(show(conn))
    conn.execute("UPDATE regions SET tz = 'America/Phoenix'")
    scrape.run(conn, fetcher)
    row = client.get("/shows?season=christmas").json()["shows"][0]
    assert row["starts_at"].endswith("T23:00:00-07:00") and row["tz"] == "America/Phoenix"


def test_photos_and_reports_expire_as_the_privacy_page_says(client, conn, bucket, claude, web, fetcher):
    from shared import retention
    scrape_house(conn, claude, web, fetcher)
    photo = {"photo": ("a.jpg", jpeg(), "image/jpeg")}
    client.post("/nominations", data={"season": "christmas", "address": ADDRESS}, files=photo)
    for _ in range(2):
        client.post("/claims", data={"address": ADDRESS}, files=photo)
    client.post("/reports", json={"address": ADDRESS, "reason": "other"})
    conn.execute("INSERT INTO opt_out_links (token_hash, address_raw, email, expires_at) VALUES ('t', 'a', 'b', now() - interval '31 days')")
    assert retention.purge(conn) == {"photos": 0, "reports": 0, "links": 1}
    conn.execute("UPDATE claims SET reviewed_at = now() - interval '31 days' WHERE id = (SELECT min(id) FROM claims)")
    conn.execute("UPDATE events SET starts_on = current_date - 60, ends_on = current_date - 31 WHERE season = 'christmas'")
    assert retention.purge(conn) == {"photos": 2, "reports": 1, "links": 0}
    assert list(bucket) == [one(conn, "SELECT photo_url FROM claims WHERE photo_url IS NOT NULL")]  # the claim still waiting
    assert f"{retention.KEEP_DAYS} days after the season ends" in client.get("/privacy").text


def test_map_page_files_are_served_and_cached_by_version(client):
    urls = re.findall(r'(?:src|href)="(/static/[^"]+)"', client.get("/").text)
    assert len(urls) == 6
    for url in urls:
        r = client.get(url)
        assert r.status_code == 200 and "immutable" in r.headers["cache-control"], url
    assert "immutable" not in client.get("/static/map.js").headers.get("cache-control", "")


def test_admin_decisions_can_be_saved_without_a_reload(client, conn, boss):
    source = add_source(conn)
    conn.execute("UPDATE source_registry SET status = 'candidate'")
    token = re.search('name="csrf_token" value="([^"]+)"', client.get("/admin").text).group(1)
    r = client.post(f"/admin/sources/{source}", data={"csrf_token": token, "action": "approve"}, headers={"X-Inline": "1"})
    assert r.json() == {"message": "Source activated.", "done": True}
    assert one(conn, "SELECT status FROM source_registry") == "active"
    assert client.post(f"/admin/sources/{source}", data={"csrf_token": "x", "action": "block"}, headers={"X-Inline": "1"}).status_code == 403


def test_a_venue_can_be_placed_by_its_map_point(client, boss, conn, claude, web, fetcher):
    add_source(conn)
    web.html(PAGE, "Christmas show at Dix Park")
    end = one(conn, "SELECT (current_date + 3)::text")
    first = show(conn, street_address=None, runs_until=end)
    claude.reply = reply(first, first | {"venue_name": "dix  park", "starts_at": first["starts_at"][:11] + "18:00"})
    scrape.run(conn, fetcher)
    ids = [r["id"] for r in conn.execute("SELECT id FROM listings ORDER BY id")]
    assert "outside" in boss(f"/listings/{ids[0]}", action="locate", address="48.85, 2.35")
    assert boss(f"/listings/{ids[0]}", action="locate", address="35.805, -78.645").startswith("Address set")
    assert [(s["lat"], s["lng"]) for s in client.get("/shows?season=christmas").json()["shows"]] == [(35.805, -78.645)]
    # The next scrape finds the same show, still without an address, and doesn't list it twice.
    conn.execute("DELETE FROM fetched_docs")
    scrape.run(conn, fetcher)
    assert one(conn, "SELECT count(*) FROM visible_listings") == 1
    assert one(conn, "SELECT count(*) FROM listings WHERE status = 'review'") == 0
