"""Logins.

In production Stockvane uses Supabase Auth (it stores passwords, sends confirmation
and password reset emails). Without Supabase keys, a simple local login is used so the
app can be run and tested on a laptop. Local mode is refused in production.
"""
import base64
import hashlib
import hmac
import os
from dataclasses import dataclass

import httpx

from .config import settings


class AuthError(Exception):
    """A login problem with a message that is safe to show to the user."""


@dataclass
class AuthUser:
    id: str
    email: str
    confirmed: bool = True


def _friendly(resp: httpx.Response) -> str:
    try:
        data = resp.json()
    except ValueError:
        data = {}
    msg = (data.get("msg") or data.get("error_description") or data.get("message") or "").lower()
    code = str(data.get("error_code") or data.get("code") or "")
    if "invalid login" in msg or code == "invalid_credentials":
        return "Email or password is incorrect."
    if "not confirmed" in msg or code == "email_not_confirmed":
        return "Please confirm your email first. Check your inbox for the link."
    if "already registered" in msg or code in ("user_already_exists", "email_exists"):
        return "An account with this email already exists. Try logging in."
    if "password" in msg and ("least" in msg or "weak" in msg or "short" in msg):
        return "Password is too weak. Use at least 8 characters with letters and numbers."
    if resp.status_code == 429 or "rate limit" in msg:
        return "Too many attempts. Please wait a few minutes and try again."
    return "Something went wrong with the login service. Please try again."


class SupabaseAuth:
    def __init__(self, url: str, key: str):
        self.base = f"{url}/auth/v1"
        self.headers = {"apikey": key, "Content-Type": "application/json"}

    def _post(self, path: str, payload: dict, **kw) -> httpx.Response:
        try:
            return httpx.post(f"{self.base}{path}", json=payload, headers=self.headers, timeout=15, **kw)
        except httpx.HTTPError as exc:
            raise AuthError("Could not reach the login service. Check your connection and try again.") from exc

    def sign_up(self, email: str, password: str, redirect_to: str = "") -> AuthUser:
        params = {"redirect_to": redirect_to} if redirect_to else None
        r = self._post("/signup", {"email": email, "password": password}, params=params)
        if r.status_code >= 400:
            raise AuthError(_friendly(r))
        data = r.json()
        user = data.get("user") or data
        if not user.get("id"):
            raise AuthError("Sign-up did not complete. Please try again.")
        confirmed = bool(data.get("access_token") or user.get("email_confirmed_at") or user.get("confirmed_at"))
        return AuthUser(id=user["id"], email=user.get("email", email), confirmed=confirmed)

    def sign_in(self, email: str, password: str) -> AuthUser:
        r = self._post("/token?grant_type=password", {"email": email, "password": password})
        if r.status_code >= 400:
            raise AuthError(_friendly(r))
        user = r.json().get("user") or {}
        return AuthUser(id=user["id"], email=user.get("email", email))

    def send_reset(self, email: str, redirect_to: str = "") -> None:
        params = {"redirect_to": redirect_to} if redirect_to else None
        r = self._post("/recover", {"email": email}, params=params)
        if r.status_code >= 400 and r.status_code != 404:
            raise AuthError(_friendly(r))

    def update_password(self, access_token: str, new_password: str) -> None:
        try:
            r = httpx.put(f"{self.base}/user", json={"password": new_password},
                          headers={**self.headers, "Authorization": f"Bearer {access_token}"}, timeout=15)
        except httpx.HTTPError as exc:
            raise AuthError("Could not reach the login service.") from exc
        if r.status_code >= 400:
            raise AuthError("This reset link has expired. Request a new one." if r.status_code == 401 else _friendly(r))


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return base64.b64encode(salt + digest).decode()


def check_password(password: str, stored: str | None) -> bool:
    if not stored:
        return False
    raw = base64.b64decode(stored)
    salt, digest = raw[:16], raw[16:]
    test = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return hmac.compare_digest(test, digest)


def validate_password(password: str) -> None:
    if len(password) < 8 or password.isalpha() or password.isdigit():
        raise AuthError("Password is too weak. Use at least 8 characters with letters and numbers.")


def supabase() -> SupabaseAuth | None:
    if settings.auth_mode != "supabase":
        if settings.is_production:
            raise RuntimeError("SUPABASE_URL and SUPABASE_ANON_KEY must be set in production.")
        return None
    return SupabaseAuth(settings.supabase_url, settings.supabase_key)
