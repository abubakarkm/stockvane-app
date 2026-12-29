"""Shared web helpers: sessions, CSRF protection, templates and flash messages."""
import secrets
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from fastapi import Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy.orm import Session

from .config import settings
from .db import get_db
from .models import User

COOKIE = "sv_session"
MAX_AGE = 60 * 60 * 24 * 14  # stay logged in for 14 days
_signer = URLSafeTimedSerializer(settings.secret_key, salt="stockvane-session")

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def euro(value) -> str:
    try:
        return f"€{Decimal(value or 0):,.2f}"
    except (InvalidOperation, TypeError):
        return "€0.00"


def num(value) -> str:
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return str(value)


templates.env.filters["euro"] = euro
templates.env.filters["num"] = num


class NotLoggedIn(Exception):
    pass


class NoShop(Exception):
    pass


def read_session(request: Request) -> dict:
    raw = request.cookies.get(COOKIE)
    if not raw:
        return {}
    try:
        return _signer.loads(raw, max_age=MAX_AGE)
    except BadSignature:
        return {}


def write_session(response, data: dict) -> None:
    response.set_cookie(COOKIE, _signer.dumps(data), max_age=MAX_AGE, httponly=True,
                        samesite="lax", secure=settings.is_production, path="/")


def start_session(response, user_id: str) -> None:
    write_session(response, {"uid": user_id, "csrf": secrets.token_urlsafe(24)})


def end_session(response) -> None:
    response.delete_cookie(COOKIE, path="/")


def csrf_token(request: Request) -> str:
    sess = read_session(request)
    if sess.get("csrf"):
        return sess["csrf"]
    # Logged-out visitors get a token in its own cookie (set by middleware in main.py).
    return getattr(request.state, "csrf", "") or request.cookies.get("sv_csrf") or ""


def flash(response, message: str, kind: str = "ok") -> None:
    response.set_cookie("sv_flash", _signer.dumps({"m": message, "k": kind}), max_age=60,
                        httponly=True, samesite="lax", secure=settings.is_production, path="/")


def read_flash(request: Request) -> dict | None:
    raw = request.cookies.get("sv_flash")
    if not raw:
        return None
    try:
        return _signer.loads(raw, max_age=120)
    except BadSignature:
        return None


async def check_csrf(request: Request) -> None:
    """Every form POST carries a hidden token that must match the visitor's own token."""
    form = await request.form()
    sent = form.get("csrf", "")
    expected = csrf_token(request)
    if not expected or not secrets.compare_digest(str(sent), expected):
        raise HTTPException(status_code=400, detail="Your session expired. Go back, refresh the page and try again.")


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    uid = read_session(request).get("uid")
    if not uid:
        raise NotLoggedIn()
    user = db.get(User, uid)
    if not user:
        raise NotLoggedIn()
    return user


def shop_user(user: User = Depends(current_user)) -> User:
    if not user.shop_id:
        raise NoShop()
    return user


def render(request: Request, template: str, user: User | None = None, status_code: int = 200, **ctx):
    # A page loaded in the background (hover prerender) must not use up a one-time message.
    speculative = "prefetch" in request.headers.get("sec-purpose", "") or "prerender" in request.headers.get("sec-purpose", "")
    msg = None if speculative else read_flash(request)
    ctx.update(request=request, user=user, csrf=csrf_token(request), nav=ctx.get("nav", ""),
               auth_mode=settings.auth_mode, flash_msg=msg, today=date.today())
    response = templates.TemplateResponse(request, template, ctx, status_code=status_code)
    if msg:
        response.delete_cookie("sv_flash", path="/")
    return response


def redirect(url: str, message: str | None = None, kind: str = "ok") -> RedirectResponse:
    resp = RedirectResponse(url, status_code=303)
    if message:
        flash(resp, message, kind)
    return resp


def to_decimal(value, default: str = "0") -> Decimal:
    try:
        text = str(value).replace("€", "").replace(",", "").strip()
        return Decimal(text or default).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return Decimal(default)


def to_int(value, default: int = 0) -> int:
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default
