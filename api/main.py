"""Holiday Map API."""
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.sessions import SessionMiddleware

from api import admin, agent, auth, oauth, pages, public, sponsors, stats, submit, town
from api.templating import STATIC
from shared import config, db

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
MAX_BODY = 10_000_000


@asynccontextmanager
async def lifespan(_: FastAPI):
    logging.getLogger("api").info("public URL: %s", config.public_url())
    db.open_pool()
    yield
    db.close_pool()


app = FastAPI(title="Holiday Map", lifespan=lifespan)
app.add_middleware(SessionMiddleware, secret_key=config.require("SESSION_SECRET"), session_cookie="hm_session",
                   max_age=12 * 3600, same_site="lax", https_only=config.public_url().startswith("https://"))
app.add_middleware(CORSMiddleware, allow_methods=["GET", "POST"], allow_headers=["Authorization", "Content-Type"],
                   allow_origins=[o.strip() for o in config.get("CORS_ORIGINS", config.public_url()).split(",")])
app.add_middleware(GZipMiddleware, minimum_size=1000)
app.mount("/static", StaticFiles(directory=STATIC), name="static")
app.include_router(pages.router)
app.include_router(auth.router, include_in_schema=False)
app.include_router(public.router)
app.include_router(submit.router)
app.include_router(stats.router)
app.include_router(town.router)
app.include_router(oauth.router, include_in_schema=False)
app.include_router(agent.router, include_in_schema=False)
app.include_router(sponsors.router)
app.include_router(admin.router, include_in_schema=False)


@app.middleware("http")
async def limits_and_headers(request: Request, call_next):
    length = request.headers.get("content-length", "")
    if request.method == "POST" and (not length.isdigit() or int(length) > MAX_BODY):
        return JSONResponse({"detail": "Request too large."}, 413)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    if request.url.path.startswith("/static/") and "v" in request.query_params and response.status_code == 200:
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"  # the address changes with the file
    return response


@app.exception_handler(admin.LoginNeeded)
async def login_needed(request: Request, _: admin.LoginNeeded):
    return RedirectResponse("/admin/login", 303)


@app.exception_handler(config.MissingConfig)
async def not_configured(_: Request, e: config.MissingConfig):
    logging.getLogger("api").error("%s", e)
    return JSONResponse({"detail": "This feature is not set up yet."}, 503)


@app.get("/health")
def health():
    with db.connection() as conn:
        rows = conn.execute("SELECT name FROM schema_migrations ORDER BY applied_at, name").fetchall()
    return {"status": "ok", "migrations": [r["name"] for r in rows]}
