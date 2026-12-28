import re

from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import auth
from ..config import settings
from ..db import get_db
from ..models import User, new_id
from ..services import create_shop
from ..web import (check_csrf, current_user, end_session, read_session, redirect, render,
                   start_session)

router = APIRouter()
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _site(request: Request) -> str:
    return settings.site_url or str(request.base_url).rstrip("/")


@router.get("/login")
def login_page(request: Request):
    if read_session(request).get("uid"):
        return redirect("/dashboard")
    return render(request, "auth/login.html")


@router.post("/login", dependencies=[Depends(check_csrf)])
def login(request: Request, email: str = Form(...), password: str = Form(...), db: Session = Depends(get_db)):
    email = email.strip().lower()
    sb = auth.supabase()
    try:
        if sb:
            au = sb.sign_in(email, password)
            user = db.get(User, au.id)
            if user is None:  # confirmed in Supabase but no profile yet
                user = User(id=au.id, email=au.email.lower())
                db.add(user)
                db.commit()
        else:
            user = db.scalars(select(User).where(User.email == email)).first()
            if not user or not auth.check_password(password, user.password_hash):
                raise auth.AuthError("Email or password is incorrect.")
    except auth.AuthError as e:
        return render(request, "auth/login.html", error=str(e), email=email, status_code=400)
    resp = redirect("/dashboard" if user.shop_id else "/setup")
    start_session(resp, user.id)
    return resp


@router.get("/signup")
def signup_page(request: Request):
    return render(request, "auth/signup.html")


@router.post("/signup", dependencies=[Depends(check_csrf)])
def signup(request: Request, shop_name: str = Form(...), name: str = Form(""), email: str = Form(...),
           password: str = Form(...), db: Session = Depends(get_db)):
    email = email.strip().lower()
    ctx = {"shop_name": shop_name, "name": name, "email": email}
    try:
        if not shop_name.strip():
            raise auth.AuthError("Enter your shop or business name.")
        if not EMAIL_RE.match(email):
            raise auth.AuthError("Enter a valid email address.")
        auth.validate_password(password)
        existing = db.scalars(select(User).where(User.email == email)).first()
        sb = auth.supabase()
        if sb:
            au = sb.sign_up(email, password, redirect_to=f"{_site(request)}/login?confirmed=1")
            user = db.get(User, au.id) or existing
            if user is None:
                user = User(id=au.id, email=email, name=name.strip()[:120])
                db.add(user)
            confirmed = au.confirmed
        else:
            if existing:
                raise auth.AuthError("An account with this email already exists. Try logging in.")
            user = User(id=new_id(), email=email, name=name.strip()[:120], password_hash=auth.hash_password(password))
            db.add(user)
            confirmed = True
        db.flush()
        if not user.shop_id:
            create_shop(db, user, shop_name)
        db.commit()
    except auth.AuthError as e:
        db.rollback()
        return render(request, "auth/signup.html", error=str(e), status_code=400, **ctx)
    if not confirmed:
        return render(request, "auth/check_email.html", email=email)
    resp = redirect("/dashboard", "Welcome to Stockvane! Your shop is ready.")
    start_session(resp, user.id)
    return resp


@router.get("/setup")
def setup_page(request: Request, user: User = Depends(current_user)):
    if user.shop_id:
        return redirect("/dashboard")
    return render(request, "auth/setup.html", user=user)


@router.post("/setup", dependencies=[Depends(check_csrf)])
def setup(request: Request, shop_name: str = Form(...), user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not user.shop_id:
        user = db.merge(user)
        create_shop(db, user, shop_name)
    return redirect("/dashboard", "Your shop is ready.")


@router.post("/logout", dependencies=[Depends(check_csrf)])
def logout():
    resp = redirect("/login", "You've been logged out.")
    end_session(resp)
    return resp


@router.get("/forgot")
def forgot_page(request: Request):
    return render(request, "auth/forgot.html")


@router.post("/forgot", dependencies=[Depends(check_csrf)])
def forgot(request: Request, email: str = Form(...)):
    sb = auth.supabase()
    if not sb:
        return render(request, "auth/forgot.html", error="Password reset emails need Supabase to be connected.")
    try:
        sb.send_reset(email.strip().lower(), redirect_to=f"{_site(request)}/reset")
    except auth.AuthError as e:
        return render(request, "auth/forgot.html", error=str(e), status_code=400)
    # Same message whether or not the email exists, so accounts can't be discovered.
    return render(request, "auth/forgot.html", sent=True)


@router.get("/reset")
def reset_page(request: Request):
    return render(request, "auth/reset.html")


@router.post("/reset", dependencies=[Depends(check_csrf)])
def reset(request: Request, access_token: str = Form(""), password: str = Form(...)):
    sb = auth.supabase()
    try:
        if not sb or not access_token:
            raise auth.AuthError("This reset link is invalid or has expired. Request a new one.")
        auth.validate_password(password)
        sb.update_password(access_token, password)
    except auth.AuthError as e:
        return render(request, "auth/reset.html", error=str(e), status_code=400)
    return redirect("/login", "Password updated. You can log in now.")
