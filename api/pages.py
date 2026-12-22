"""Public pages that need no sign-in: home, privacy, terms. The web app replaces the home page later."""
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from api.deps import read_limit
from api.templating import templates

router = APIRouter(dependencies=[read_limit], include_in_schema=False)


def _page(path: str, name: str) -> None:
    @router.get(path, response_class=HTMLResponse, name=name)
    def show(request: Request):
        return templates.TemplateResponse(request, f"{name}.html", headers={"Cache-Control": "public, max-age=300"})


for _path, _name in (("/", "home"), ("/privacy", "privacy"), ("/terms", "terms")):
    _page(_path, _name)
