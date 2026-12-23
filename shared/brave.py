"""Brave Search API."""
import httpx

from shared import config
from shared.runs import Run

URL = "https://api.search.brave.com/res/v1/web/search"


def search(run: Run, query: str, client: httpx.Client) -> list[dict]:
    """[{url, title, description}]. The query is counted before it is sent, so a crash can't hide spend."""
    run.check_search()
    run.add(search_queries=1)
    resp = client.get(URL, params={"q": query, "count": 20, "country": "US", "search_lang": "en"},
                      headers={"X-Subscription-Token": config.require("BRAVE_API_KEY"), "Accept": "application/json"})
    resp.raise_for_status()
    return [{"url": r["url"], "title": r.get("title", ""), "description": r.get("description", "")}
            for r in resp.json().get("web", {}).get("results", [])]
