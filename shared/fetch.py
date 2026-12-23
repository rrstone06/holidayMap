"""Polite fetching of public pages: robots.txt, a domain blocklist, no private addresses, size and rate limits."""
import calendar
import datetime as dt
import hashlib
import ipaddress
import json
import re
import socket
import time
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import feedparser
import httpx
import icalendar
from bs4 import BeautifulSoup

from shared import config

# Never fetched, whatever robots.txt says.
BLOCKED_DOMAINS = {"facebook.com", "fb.com", "fb.me", "fb.watch", "messenger.com", "instagram.com", "instagr.am",
                   "threads.net", "threads.com", "nextdoor.com", "reddit.com", "redd.it", "redditmedia.com"}
MAX_BYTES = 3_000_000
MAX_REDIRECTS = 5


class FetchError(Exception):
    """Temporary or site failure; counts toward 'broken'."""

    def __init__(self, message: str, gone: bool = False):
        super().__init__(message)
        self.gone = gone  # the site says the page does not exist


class NotAllowed(Exception):
    """robots.txt or our own rules forbid this URL."""


@dataclass
class Entry:
    title: str
    link: str
    text: str
    published: dt.date | None


@dataclass
class Doc:
    url: str
    format: str                       # rss | ical | json_api | html_page
    text: str
    entries: list[Entry] = field(default_factory=list)  # rss only

    @property
    def hash(self) -> str:
        return text_hash(self.text)


def text_hash(text: str) -> str:
    return hashlib.sha256(re.sub(r"\s+", " ", text).encode()).hexdigest()


def domain_blocked(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    return any(host == d or host.endswith("." + d) for d in BLOCKED_DOMAINS)


def assert_public_host(host: str) -> None:
    """Scraped links must not reach Railway's private network or the machine itself."""
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError) as e:
        raise FetchError(f"DNS lookup failed for {host}") from e
    if not all(ipaddress.ip_address(i[4][0].split("%")[0]).is_global for i in infos):
        raise NotAllowed(f"{host} is not a public host")


def html_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "nav", "footer", "form", "iframe"]):
        tag.decompose()
    text = soup.get_text("\n")
    return re.sub(r"\n\s*\n+", "\n", re.sub(r"[ \t\xa0]+", " ", text)).strip()


def _ical_text(body: bytes) -> str:
    out = []
    for event in icalendar.Calendar.from_ical(body).walk("VEVENT"):
        start = event.get("DTSTART")
        parts = [f"Event: {event.get('SUMMARY', '')}", f"Starts: {start.dt.isoformat() if start else ''}",
                 f"Location: {event.get('LOCATION', '')}", f"Status: {event.get('STATUS', '')}",
                 f"Details: {html_text(str(event.get('DESCRIPTION', '')))}"]
        out.append("\n".join(parts))
    return "\n\n".join(out)


def parse_doc(url: str, content_type: str, body: bytes, encoding: str = "utf-8") -> Doc:
    head = body[:600].lstrip().lower()
    ctype = content_type.lower()
    try:
        if head.startswith(b"begin:vcalendar") or "calendar" in ctype:
            return Doc(url, "ical", _ical_text(body))
        if "json" in ctype:
            return Doc(url, "json_api", html_text(json.dumps(json.loads(body), ensure_ascii=False, indent=0)))
    except ValueError as e:
        raise FetchError(f"unreadable {ctype}: {e}") from e
    if "rss" in ctype or "atom" in ctype or b"<rss" in head or b"<feed" in head or b"<rdf" in head:
        entries = []
        for e in feedparser.parse(body).entries:
            when = e.get("published_parsed") or e.get("updated_parsed")
            published = dt.datetime.fromtimestamp(calendar.timegm(when), dt.UTC).date() if when else None
            entries.append(Entry(e.get("title", ""), urljoin(url, e.get("link", "")),
                                 html_text(e.get("summary", "")), published))
        return Doc(url, "rss", "\n\n".join(f"{e.title}\n{e.text}" for e in entries), entries)
    if "html" in ctype or "text/plain" in ctype or b"<html" in head or b"<!doctype html" in head:
        return Doc(url, "html_page", html_text(body.decode(encoding, "replace")))
    raise FetchError(f"unsupported content type {ctype or 'unknown'}")


class Fetcher:
    def __init__(self, client: httpx.Client | None = None, delay: float = 1.0, check_host=assert_public_host):
        self.client = client or httpx.Client(timeout=20, headers={"User-Agent": f"{config.USER_AGENT} (+{config.public_url()})"})
        self.delay, self.check_host = delay, check_host
        self.robots: dict[str, RobotFileParser | None] = {}
        self.last_hit: dict[str, float] = {}

    def _get(self, url: str, check=None) -> tuple[httpx.Response, bytes, str]:
        """GET with every redirect hop checked. `check` also runs per hop (robots.txt)."""
        for _ in range(MAX_REDIRECTS + 1):
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.hostname:
                raise NotAllowed("only http(s) links")
            if domain_blocked(url):
                raise NotAllowed(f"{parts.hostname} is on the blocklist")
            self.check_host(parts.hostname)
            if check:
                check(url)
            wait = self.last_hit.get(parts.hostname, 0) + self.delay - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            try:
                with self.client.stream("GET", url, follow_redirects=False) as resp:
                    if resp.is_redirect:
                        url = urljoin(url, resp.headers["location"])
                        continue
                    body = b""
                    for chunk in resp.iter_bytes():
                        body += chunk
                        if len(body) > MAX_BYTES:
                            raise FetchError("page too large")
                    return resp, body, url
            except (httpx.HTTPError, httpx.InvalidURL) as e:
                raise FetchError(f"{type(e).__name__} fetching {parts.hostname}") from e
            finally:
                self.last_hit[parts.hostname] = time.monotonic()
        raise FetchError("too many redirects")

    def allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self.robots:
            rp: RobotFileParser | None = RobotFileParser()
            resp, body, _ = self._get(origin + "/robots.txt")
            if resp.status_code >= 500 or resp.status_code == 429:
                raise FetchError(f"robots.txt returned {resp.status_code}")
            if resp.status_code in (401, 403):
                rp = None
            else:
                rp.parse(body.decode("utf-8", "replace").splitlines() if resp.status_code == 200 else [])
            self.robots[origin] = rp
        rp = self.robots[origin]
        return rp is not None and rp.can_fetch(config.USER_AGENT, url)

    def _check_robots(self, url: str) -> None:
        if not self.allowed(url):
            raise NotAllowed("robots.txt disallows this page")

    def fetch(self, url: str) -> Doc:
        resp, body, final = self._get(url, check=self._check_robots)
        if resp.status_code != 200:
            raise FetchError(f"HTTP {resp.status_code}", gone=resp.status_code in (404, 410))
        return parse_doc(final, resp.headers.get("content-type", ""), body, resp.encoding or "utf-8")
