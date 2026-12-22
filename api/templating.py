from pathlib import Path

from fastapi.templating import Jinja2Templates

templates = Jinja2Templates(Path(__file__).parent / "templates")
# Scraped URLs reach the admin page; only real web links may be clickable.
templates.env.filters["safe_link"] = lambda u: u if (u or "").startswith(("http://", "https://")) else "#"
