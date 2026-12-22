import io
import json
import re

import psycopg
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from api import admin, deps, submit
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
def client(conn, census):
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
    monkeypatch.setattr(admin.httpx, "post", lambda *a, **k: type("R", (), {"raise_for_status": lambda s: None,
                                                                             "json": lambda s: {"id_token": "t"}})())
    monkeypatch.setattr(admin, "verify_google", lambda t: deps.GoogleUser("boss-sub", "boss@example.com"))
    state = re.search("state=([^&]+)", client.get("/admin/login", follow_redirects=False).headers["location"]).group(1)
    assert client.get(f"/admin/callback?code=c&state={state}", follow_redirects=False).status_code == 303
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
    bodies = [client.get(u) for u in ("/regions", "/pins?season=christmas&bbox=-80,35,-78,36", "/shows?season=christmas", "/health")]
    assert all(b.status_code == 200 for b in bodies)
    pin = bodies[1].json()["pins"][0]
    assert pin["street"] == "Glenwood Ave" and pin["display_count"] == 1
    assert bodies[2].json()["shows"][0]["address"].startswith("240 Oak Ridge Dr")
    assert bodies[0].json()["regions"][0]["name"] == "Triangle"
    house = conn.execute("SELECT * FROM places WHERE kind = 'house'").fetchone()
    for secret in (house["address_raw"], house["address_norm"], "1412", "78.65123", "35.80543", "address_raw", "address_norm", "geom_exact"):
        for b in bodies:
            assert secret.lower() not in b.text.lower(), f"{secret} in {b.url}"
    gets = {r.path for r in app.routes if "GET" in getattr(r, "methods", ()) and not r.path.startswith("/admin")}
    if gets:  # a new public GET must be added to `bodies` above
        assert gets <= {"/regions", "/pins", "/shows", "/health", "/opt-out/confirm", "/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"}


@pytest.mark.parametrize("table", ["places", "listings", "opt_outs", "visible_listings", "nominations", "regions"])
def test_postgres_itself_refuses_tables_to_public_endpoints(client, table):
    with pytest.raises(psycopg.errors.InsufficientPrivilege), db.public_connection() as c:
        c.execute(f"SELECT 1 FROM {table}")
    with db.connection() as c:  # the role does not leak into the pooled connection
        c.execute("SELECT 1 FROM places")


def test_rate_limit_and_bad_bbox(client):
    assert client.get("/pins?season=christmas&bbox=1,2,3").status_code == 422
    codes = [client.get("/regions").status_code for _ in range(125)]
    assert codes[0] == 200 and codes[-1] == 429


def test_region_stays_hidden_below_its_minimum(client, conn, claude, web, fetcher):
    scrape_house(conn, claude, web, fetcher)
    conn.execute("UPDATE regions SET min_pins = 2")
    assert pins(client) == []


# ---------- Task 10 ----------

def test_approved_nomination_lands_on_its_block(client, boss, conn):
    r = client.post("/nominations", data={"season": "christmas", "address": "1512 glenwood avenue, raleigh"},
                    files={"photo": ("a.jpg", jpeg(), "image/jpeg")})
    assert r.status_code == 201, r.text
    stored = bytes(one(conn, "SELECT jpeg FROM uploads"))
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


def test_privacy_report_hides_at_once(client, conn, claude, web, fetcher):
    scrape_house(conn, claude, web, fetcher)
    block = pins(client)[0]["block_id"]
    r = client.post("/reports", json={"block_id": block, "reason": "privacy"})
    assert (r.status_code, r.json()) == (202, {"status": "received"})
    assert pins(client) == []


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
    assert "list this one: no street block" in boss(f"/nominations/{ids[1]}", action="approve")
    boss(f"/nominations/{ids[1]}", action="reject")
    boss(f"/claims/{claim}", action="reject")
    client.post("/reports", json={"address": ADDRESS, "reason": "privacy"})
    assert "Reports (1)" in client.get("/admin").text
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
    assert boss(f"/listings/{listing}", action="locate", address="1412 Glenwood Ave, Raleigh").startswith("Address set")
    boss(f"/listings/{listing}", action="publish")
    shows = client.get("/shows?season=christmas").json()["shows"]
    assert shows[0]["venue_name"] == "Dix Park" and shows[0]["lat"] == 35.805


def test_admin_needs_csrf_and_a_current_admin_row(client, boss, conn):
    assert client.post("/admin/sources/1", data={"action": "approve"}).status_code == 403
    conn.execute("DELETE FROM admin_users")
    assert client.get("/admin", follow_redirects=False).status_code == 303


def test_region_activation(client, boss, conn, monkeypatch):
    from shared import tiger
    seen = []
    monkeypatch.setattr(tiger, "load_region", lambda c, region: seen.append(region) or c.execute(
        "UPDATE regions SET is_active = TRUE, blocks_loaded_at = now() WHERE id = %s", (region,)) and 1)
    assert "already belongs" in boss("/regions", name="Wake", state="NC", county_fips="37183")
    boss("/regions", name="Wilmington", state="NC", county_fips="37129")
    assert conn.execute("SELECT is_active FROM regions WHERE name = 'Wilmington'").fetchone() == {"is_active": True}
    assert json.dumps(seen)
