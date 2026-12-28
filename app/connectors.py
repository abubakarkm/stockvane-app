"""Till connectors: Epos Now and SumUp.

Both are synced by fetching new sales on a schedule (Epos Now's webhooks are in beta and SumUp has none),
with duplicate protection by sale id. Credentials are stored encrypted with the app's SECRET_KEY.
"""
import base64
import hashlib
import json
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import settings
from .models import Connection
from .sales import Matcher, record_sale

USER_AGENT = "stockvane-sync/0.3"
OVERLAP = timedelta(minutes=15)
AUTO_SYNC_AFTER = timedelta(minutes=10)


class ConnectorError(Exception):
    """A problem talking to the till system, with a message safe to show."""


# ------------------------------------------------------------------ credentials

def _fernet() -> Fernet:
    key = base64.urlsafe_b64encode(hashlib.sha256(("stockvane-connections:" + settings.secret_key).encode()).digest())
    return Fernet(key)


def seal(creds: dict) -> str:
    return _fernet().encrypt(json.dumps(creds).encode()).decode()


def unseal(token: str) -> dict:
    try:
        return json.loads(_fernet().decrypt(token.encode()))
    except (InvalidToken, ValueError):
        raise ConnectorError("Saved credentials can't be read (the app's secret key changed). Please reconnect.")


def new_hook_token() -> str:
    return secrets.token_urlsafe(24)


# ------------------------------------------------------------------ helpers

def _get(client: httpx.Client, url: str, **kw):
    try:
        r = client.get(url, **kw)
    except httpx.HTTPError as exc:
        raise ConnectorError("Couldn't reach the till system. Check your internet connection and try again.") from exc
    return _check(r)


def _post(client: httpx.Client, url: str, **kw):
    try:
        r = client.post(url, **kw)
    except httpx.HTTPError as exc:
        raise ConnectorError("Couldn't reach the till system. Check your internet connection and try again.") from exc
    return _check(r)


def _check(r: httpx.Response):
    if r.status_code in (401, 403):
        raise ConnectorError("The till system rejected the credentials. Check the key and secret and try again.")
    if r.status_code == 404:
        raise ConnectorError(f"The till system said 'not found' ({r.request.url.path}). Check the merchant code or API version.")
    if r.status_code == 429:
        raise ConnectorError("The till system is rate limiting requests. Stockvane will try again shortly.")
    if r.status_code >= 400:
        raise ConnectorError(f"The till system returned an error ({r.status_code}).")
    try:
        return r.json()
    except ValueError:
        raise ConnectorError("The till system sent a reply Stockvane couldn't read.")


def _parse_dt(text) -> datetime:
    if not text:
        return datetime.now(timezone.utc)
    t = str(text).replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(t[:32])
    except ValueError:
        try:
            dt = datetime.fromisoformat(t[:19])
        except ValueError:
            return datetime.now(timezone.utc)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _first(d: dict, *keys, default=None):
    for k in keys:
        if isinstance(d, dict) and d.get(k) not in (None, ""):
            return d[k]
    return default


# ------------------------------------------------------------------ Epos Now

class EposNow:
    """Epos Now REST API (V4). Auth: Basic base64(API key:API secret) from an API device in Back Office."""
    BASE = "https://api.eposnowhq.com/api/v4"
    label = "Epos Now"

    def __init__(self, creds: dict, client: httpx.Client | None = None):
        token = base64.b64encode(f"{creds.get('api_key', '').strip()}:{creds.get('api_secret', '').strip()}".encode()).decode()
        self.client = client or httpx.Client(timeout=30)
        self.headers = {"Authorization": f"Basic {token}", "Content-Type": "application/json",
                        "User-Agent": USER_AGENT}

    def test(self) -> str:
        data = _get(self.client, f"{self.BASE}/Product", params={"page": 1}, headers=self.headers)
        n = len(data) if isinstance(data, list) else len(_first(data, "Data", "data", "Items", default=[]) or [])
        return f"Connected to Epos Now ({n} products on the first page)."

    def _pages(self, path: str, params: dict, max_pages: int = 200):
        for page in range(1, max_pages + 1):
            data = _get(self.client, f"{self.BASE}/{path}", params={**params, "page": page}, headers=self.headers)
            rows = data if isinstance(data, list) else (_first(data, "Data", "data", "Items", default=[]) or [])
            if not rows:
                return
            yield from rows
            if len(rows) < 200:
                return

    def products(self) -> dict[str, dict]:
        out = {}
        for p in self._pages("Product", {}):
            pid = str(_first(p, "Id", "ProductId", default=""))
            if pid:
                out[pid] = {"name": _first(p, "Name", default=""), "barcode": str(_first(p, "Barcode", default="") or ""),
                            "sku": str(_first(p, "Sku", "SKU", "ProductCode", default="") or "")}
        return out

    def sales(self, since: datetime, until: datetime) -> list[dict]:
        catalogue = self.products()
        out = []
        params = {"startDate": since.strftime("%Y-%m-%d"), "endDate": until.strftime("%Y-%m-%d")}
        for t in self._pages("Transaction/GetByDate", params):
            status = _first(t, "StatusId", "Status")
            if status not in (None, 1, "1", "Completed", "Complete"):
                continue
            sold_at = _parse_dt(_first(t, "DateTime", "CompletedDate", "Date"))
            if sold_at < since:
                continue
            lines = []
            for it in _first(t, "TransactionItems", "Items", default=[]) or []:
                pid = str(_first(it, "ProductId", default=""))
                info = catalogue.get(pid, {})
                qty = _first(it, "Quantity", default=0)
                try:
                    qty = int(round(float(qty)))
                except (TypeError, ValueError):
                    qty = 0
                price = Decimal(str(_first(it, "UnitPrice", default=0) or 0))
                lines.append({"key": f"eposnow:{pid}", "name": info.get("name") or f"Epos Now product {pid}",
                              "codes": [info.get("barcode"), info.get("sku")], "qty": qty,
                              "amount": str(price * qty)})
            out.append({"id": str(_first(t, "Id", "TransactionId")), "sold_at": sold_at, "lines": lines})
        return out


# ------------------------------------------------------------------ SumUp

class SumUp:
    """SumUp Sales API. Auth: Bearer API key (or OAuth token with sales.read). Needs the merchant code."""
    BASE = "https://api.sumup.com/v1.0/merchants"
    label = "SumUp"

    def __init__(self, creds: dict, client: httpx.Client | None = None):
        self.code = creds.get("merchant_code", "").strip()
        self.client = client or httpx.Client(timeout=30)
        self.headers = {"Authorization": f"Bearer {creds.get('api_key', '').strip()}", "User-Agent": USER_AGENT,
                        "Content-Type": "application/json"}

    def test(self) -> str:
        if not self.code:
            raise ConnectorError("Enter your SumUp merchant code.")
        _get(self.client, f"{self.BASE}/{self.code}/sales", headers=self.headers)
        return f"Connected to SumUp (merchant {self.code})."

    def sales(self, since: datetime, until: datetime) -> list[dict]:
        body = {"start_date": since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "end_date": until.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "sale_statuses": ["CLOSED"], "payment_statuses": ["PAID"], "pagination_limit": 25}
        out, token_key = [], None
        for _ in range(400):
            data = _post(self.client, f"{self.BASE}/{self.code}/sales/search", json=body, headers=self.headers)
            rows = _first(data, "items", "sales", "data", "results", default=[]) or []
            for s in rows:
                cur = _first(s, "currency", default={}) or {}
                scale = int(_first(cur, "scale", default=2) or 2)
                lines = []
                for it in _first(s, "items", "lines", default=[]) or []:
                    refs = _first(it, "references", default={}) or {}
                    sku = str(_first(refs, "sku", default="") or "")
                    cat = str(_first(refs, "catalog_reference", default="") or "")
                    name = str(_first(it, "name", default="") or "")
                    try:
                        qty = int(round(float(_first(it, "quantity", default=0) or 0)))
                    except (TypeError, ValueError):
                        qty = 0
                    amt = _first(it, "total_gross_amount_final", "total_gross_amount", default=0) or 0
                    amount = Decimal(int(amt)) / (Decimal(10) ** scale) if isinstance(amt, (int, float)) else Decimal("0")
                    lines.append({"key": f"sumup:{cat or sku or name.lower()}", "name": name, "codes": [sku],
                                  "qty": qty, "amount": str(amount)})
                out.append({"id": str(_first(s, "id")), "sold_at": _parse_dt(_first(s, "closed_at", "created_at")),
                            "lines": lines})
            # pagination: the token field name isn't documented, so accept the common ones
            pag = _first(data, "pagination", "meta", default={}) or {}
            token = None
            for k in ("next_page_token", "pagination_token", "next_token", "next_cursor", "cursor"):
                token = data.get(k) or (pag.get(k) if isinstance(pag, dict) else None)
                if token:
                    token_key = token_key or ("pagination_token" if k in ("next_page_token", "pagination_token") else k)
                    break
            if not token or not rows:
                break
            body[token_key] = token
        return out


PROVIDERS = {"eposnow": EposNow, "sumup": SumUp}


def client_for(conn: Connection, http: httpx.Client | None = None):
    return PROVIDERS[conn.provider](unseal(conn.secret), http)


# ------------------------------------------------------------------ syncing

def _aware(dt: datetime | None) -> datetime | None:
    return dt.replace(tzinfo=timezone.utc) if dt is not None and dt.tzinfo is None else dt


def sync(db: Session, conn: Connection, http: httpx.Client | None = None) -> dict:
    """Fetches sales since the last sync (with overlap) and records new ones. Safe to run repeatedly."""
    now = datetime.now(timezone.utc)
    start = _aware(conn.last_sync_at) or _aware(conn.sync_from) or now - timedelta(hours=1)
    since = start - OVERLAP
    result = {"new": 0, "units": 0, "unmatched": 0}
    try:
        cli = client_for(conn, http)
        sales = cli.sales(since, now)
        matcher = Matcher(db, conn.shop_id, conn.provider)
        floor = _aware(conn.sync_from)
        for s in sales:
            if floor and s["sold_at"] < floor:
                continue  # don't re-deduct sales from before the shop connected
            sale = record_sale(db, conn.shop_id, conn.provider, s["id"], s["sold_at"], s["lines"], matcher,
                               f"{conn.label} sync")
            if sale:
                result["new"] += 1
                for ln in sale.lines:
                    result["units"] += ln.qty
                    result["unmatched"] += 0 if ln.product_id else ln.qty
        conn.last_sync_at = now
        conn.last_status = "ok"
        msg = f"{result['new']} new sale{'s' if result['new'] != 1 else ''}, {result['units']} units"
        if result["unmatched"]:
            msg += f" ({result['unmatched']} units need matching to a product)"
        conn.last_message = msg
        db.commit()
    except ConnectorError as e:
        db.rollback()
        conn.last_status = "error"
        conn.last_message = str(e)
        db.commit()
        result["error"] = str(e)
    return result


def due_connections(db: Session, shop_id: str) -> list[Connection]:
    now = datetime.now(timezone.utc)
    conns = db.scalars(select(Connection).where(Connection.shop_id == shop_id, Connection.active.is_(True)))
    out = []
    for c in conns:
        last = _aware(c.last_sync_at)
        if not last or now - last > AUTO_SYNC_AFTER:
            out.append(c)
    return out


def sync_in_background(shop_id: str) -> None:
    """Called after a page loads: catches up any till that hasn't synced for a while."""
    from .db import SessionLocal
    db = SessionLocal()
    try:
        for c in due_connections(db, shop_id):
            sync(db, c)
    except Exception:  # never break a page because of a background sync
        import logging
        logging.exception("Background sync failed")
    finally:
        db.close()
