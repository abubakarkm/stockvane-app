import logging
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from .config import settings
from .db import init_db
from .routes import auth, dashboard, forecast, goods_in, orders, products, sales, stock, suppliers
from .web import NoShop, NotLoggedIn, read_session, redirect, render


@asynccontextmanager
async def lifespan(app: FastAPI):
    if settings.is_production and settings.auth_mode != "supabase":
        raise RuntimeError("Set SUPABASE_URL and SUPABASE_ANON_KEY in Render's Environment settings.")
    init_db()
    yield


app = FastAPI(title="Stockvane", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")
app.add_middleware(GZipMiddleware, minimum_size=1000)
for r in (auth, dashboard, forecast, goods_in, orders, products, sales, stock, suppliers):
    app.include_router(r.router)


@app.middleware("http")
async def timing(request: Request, call_next):
    start = time.perf_counter()
    response = await call_next(request)
    ms = (time.perf_counter() - start) * 1000
    response.headers["Server-Timing"] = f"app;dur={ms:.0f}"
    if request.url.path.startswith("/static/") and request.url.query.startswith("v="):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    if ms > 1000 and not request.url.path.startswith("/static"):
        logging.getLogger("stockvane").warning("slow %s %s %.0fms", request.method, request.url.path, ms)
    return response


@app.middleware("http")
async def security_and_csrf(request: Request, call_next):
    new_token = None
    if not read_session(request).get("csrf") and not request.cookies.get("sv_csrf"):
        new_token = secrets.token_urlsafe(24)
        request.state.csrf = new_token
    response = await call_next(request)
    if new_token:
        response.set_cookie("sv_csrf", new_token, httponly=True, samesite="lax",
                            secure=settings.is_production, path="/", max_age=60 * 60 * 24)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if settings.is_production:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response


@app.exception_handler(NotLoggedIn)
async def not_logged_in(request: Request, exc: NotLoggedIn):
    return redirect("/login")


@app.exception_handler(NoShop)
async def no_shop(request: Request, exc: NoShop):
    return redirect("/setup")


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: HTTPException):
    if exc.status_code == 404:
        return render(request, "error.html", title="Page not found",
                      message="That page doesn't exist.", status_code=404)
    return render(request, "error.html", title="Something went wrong",
                  message=str(exc.detail), status_code=exc.status_code)


@app.exception_handler(Exception)
async def server_error(request: Request, exc: Exception):  # pragma: no cover - safety net
    import logging
    logging.exception("Unhandled error")
    return HTMLResponse("<h1>Something went wrong</h1><p>Please go back and try again.</p>", status_code=500)
