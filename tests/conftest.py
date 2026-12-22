"""Each test gets its own database, cloned from one migrated template. Set TEST_DATABASE_URL to a superuser login."""
import csv
import io
import os
import re
import uuid
from types import SimpleNamespace

import httpx
import psycopg
import pytest
from psycopg.conninfo import make_conninfo

ADMIN_URL = os.environ.get("TEST_DATABASE_URL", "postgresql://root:root@localhost:5432/postgres")
os.environ.update(SESSION_SECRET="test-secret", GOOGLE_CLIENT_ID="client", PUBLIC_URL="http://testserver", ANTHROPIC_API_KEY="test",
                  BUCKET_ENDPOINT="https://s3.example", BUCKET_NAME="photos", BUCKET_ACCESS_KEY_ID="k", BUCKET_SECRET_ACCESS_KEY="s")

from shared import db, geocode, llm, migrate, storage  # noqa: E402
from shared.address import norm_street  # noqa: E402
from shared.fetch import Fetcher  # noqa: E402

# tlid, name, city, low, high, lng
BLOCKS = [
    (1, "Glenwood Ave", "Raleigh", 1400, 1499, -78.650), (2, "Glenwood Ave", "Raleigh", 1500, 1599, -78.652),
    (3, "N Main St", "Wake Forest", 100, 199, -78.510), (4, "S Main St", "Wake Forest", 100, 199, -78.512),
    (5, "St Marys St", "Raleigh", 600, 699, -78.655), (6, "5th St", "Wake Forest", 1, 99, -78.514),
    (7, "Oak Ridge Dr", "Cary", 200, 299, -78.780), (8, "State Hwy 55", "Apex", 1000, 1999, -78.850),
    (9, "Kildaire Farm Rd", "Cary", 900, 999, -78.781),
]


def admin(sql: str) -> None:
    with psycopg.connect(ADMIN_URL, autocommit=True) as c:
        c.execute(sql)


@pytest.fixture(scope="session")
def template():
    name = f"hm_tpl_{uuid.uuid4().hex[:8]}"
    admin(f"CREATE DATABASE {name}")
    os.environ["DATABASE_URL"] = make_conninfo(ADMIN_URL, dbname=name)
    with db.connect() as c:
        migrate.migrate(c)
        c.execute("UPDATE regions SET is_active = (name = 'Triangle'), min_pins = 1")
        c.execute("UPDATE counties SET is_on = (area = 'Triangle'), blocks_loaded_at = now() WHERE region_id IS NOT NULL")
        # Tests must pass on any date, so this year's Christmas is always live.
        c.execute("DELETE FROM events")
        c.execute("""INSERT INTO events (season, year, starts_on, ends_on) VALUES
                     ('christmas', 2026, current_date - 5, current_date + 20),
                     ('halloween', 2027, current_date + 200, current_date + 230)""")
        for tlid, street, city, lo, hi, lng in BLOCKS:
            c.execute("""INSERT INTO street_blocks (tlid, county_fips, name_norm, display_name, city, addr_from, addr_to, geom_line)
                         VALUES (%s, '37183', %s, %s, %s, %s, %s, ST_GeogFromText(%s))""",
                      (tlid, norm_street(street), street, city, lo, hi, f"LINESTRING({lng} 35.80, {lng} 35.81)"))
    yield name
    admin(f"DROP DATABASE {name} WITH (FORCE)")


@pytest.fixture
def conn(template):
    name = f"hm_t_{uuid.uuid4().hex[:8]}"
    admin(f"CREATE DATABASE {name} TEMPLATE {template}")
    os.environ["DATABASE_URL"] = make_conninfo(ADMIN_URL, dbname=name)
    with db.connect() as c:
        yield c
    db.close_pool()
    admin(f"DROP DATABASE {name} WITH (FORCE)")


class FakeCensus:
    """Answers like the Census batch geocoder, for streets in BLOCKS."""

    def __init__(self):
        self.up, self.known, self.tlids, self.calls = True, True, True, 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if not self.up:
            return httpx.Response(503)
        body = request.read().decode()
        rows = csv.reader(io.StringIO("\n".join(line for line in body.splitlines() if re.match(r"\d+,", line))))
        out = io.StringIO()
        writer = csv.writer(out, quoting=csv.QUOTE_ALL)
        for i, line, city, state, zip_ in rows:
            number, street = line.split(" ", 1)
            hit = next((b for b in BLOCKS if norm_street(b[1]) == street and b[3] <= int(re.sub(r"\D", "", number)) <= b[4]
                        and (not city or city == b[2].upper() or city == "POSTAL CITY")), None)
            typed = f"{line}, {city}, {state}, {zip_}"
            if hit and self.known:
                writer.writerow([i, typed, "Match", "Exact", f"{number} {street}, {hit[2].upper()}, NC, 27600", f"{hit[5]},35.805",
                                 hit[0] if self.tlids else "", "L", "37", "183", "050100", "1000"])
            else:
                writer.writerow([i, typed, "No_Match"])
        return httpx.Response(200, text=out.getvalue())


@pytest.fixture
def census(monkeypatch):
    fake = FakeCensus()
    monkeypatch.setattr(geocode, "_client", lambda: httpx.Client(transport=httpx.MockTransport(fake)))
    return fake


class FakeClaude:
    """Returns queued JSON strings, or calls `reply(prompt)`."""

    def __init__(self):
        self.reply, self.prompts, self.stop_reason = lambda prompt: '{"listings": []}', [], "end_turn"
        self.usage = SimpleNamespace(input_tokens=1000, output_tokens=200, cache_creation_input_tokens=0, cache_read_input_tokens=0)
        self.messages = SimpleNamespace(create=self.create)

    def create(self, **kwargs):
        prompt = kwargs["messages"][0]["content"]
        self.prompts.append(prompt)
        return SimpleNamespace(content=[SimpleNamespace(type="thinking"), SimpleNamespace(type="text", text=self.reply(prompt))],
                               usage=self.usage, stop_reason=self.stop_reason)


@pytest.fixture
def claude(monkeypatch):
    fake = FakeClaude()
    monkeypatch.setattr(llm, "client", lambda: fake)
    return fake


class Web:
    """A fake internet: url -> (status, content type, body)."""

    def __init__(self):
        self.pages, self.hits = {}, []

    def html(self, url, body):
        self.pages[url] = (200, "text/html", f"<html><body>{body}</body></html>")

    def __call__(self, request):
        url = str(request.url)
        self.hits.append(url)
        status, ctype, body = self.pages.get(url, (404, "text/html", ""))
        headers = {"content-type": ctype} | ({"location": body} if status in (301, 302) else {})
        return httpx.Response(status, headers=headers, text=body)


@pytest.fixture
def web():
    return Web()


@pytest.fixture
def fetcher(web):
    return Fetcher(httpx.Client(transport=httpx.MockTransport(web)), delay=0, check_host=lambda host: None)


@pytest.fixture
def bucket(monkeypatch):
    """key -> bytes. Signing stays real; only the two network calls are replaced."""
    objects, client = {}, storage._client()
    monkeypatch.setattr(client, "put_object", lambda Bucket, Key, Body, ContentType: objects.update({Key: Body}))
    monkeypatch.setattr(client, "delete_object", lambda Bucket, Key: objects.pop(Key))
    return objects
