from pathlib import Path

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from shared import config

templates = Jinja2Templates(Path(__file__).parent / "templates")
# Scraped URLs reach the admin page; only real web links may be clickable.
templates.env.filters["safe_link"] = lambda u: u if (u or "").startswith(("http://", "https://")) else "#"
templates.env.globals["contact_email"] = lambda: config.get("CONTACT_EMAIL")


def message(request: Request, title: str, text: str, status: int = 200) -> HTMLResponse:
    return templates.TemplateResponse(request, "message.html", {"heading": title, "text": text}, status_code=status,
                                      headers={"Referrer-Policy": "no-referrer", "Cache-Control": "no-store"})
