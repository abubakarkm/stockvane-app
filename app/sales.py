"""Sales coming in from files, tills (Epos Now, SumUp) or the demo till, reducing stock."""
import csv
import hashlib
import io
import random
import re
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import Product, ProductLink, Sale, SaleLine, StockMovement
from .services import move_stock, shop_products


def actor(shop_id: str, label: str):
    """Who a stock movement is recorded against when no person is logged in (e.g. a till sync)."""
    return SimpleNamespace(shop_id=shop_id, email=label)


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text).lower()).strip()


class Matcher:
    """Finds the Stockvane product for an item from a file or till: saved links first, then barcode, SKU, name."""

    def __init__(self, db: Session, shop_id: str, source: str):
        self.products = shop_products(db, shop_id)
        self.by_id = {p.id: p for p in self.products}
        self.by_code = {}
        for p in self.products:
            for c in (p.barcode, p.sku):
                if c:
                    self.by_code.setdefault(c.strip().lower(), p)
        self.by_name = {_norm(p.name): p for p in self.products}
        self.links = {l.external_key: l for l in db.scalars(
            select(ProductLink).where(ProductLink.shop_id == shop_id, ProductLink.source == source))}

    def find(self, key: str, name: str = "", codes: tuple = ()) -> tuple[Product | None, bool]:
        """Returns (product, decided). decided=True means the user chose to ignore this item."""
        link = self.links.get(key)
        if link:
            return (self.by_id.get(link.product_id) if link.product_id else None), True
        for c in codes:
            if c and str(c).strip().lower() in self.by_code:
                return self.by_code[str(c).strip().lower()], False
        if name and _norm(name) in self.by_name:
            return self.by_name[_norm(name)], False
        return None, False


def record_sale(db: Session, shop_id: str, source: str, external_id: str, sold_at: datetime,
                lines: list[dict], matcher: Matcher, who: str, apply_stock: bool = True) -> Sale | None:
    """Saves one sale and reduces stock for matched lines. Returns None if it was already recorded."""
    exists = db.scalars(select(Sale.id).where(Sale.shop_id == shop_id, Sale.source == source,
                                             Sale.external_id == external_id)).first()
    if exists:
        return None
    sale = Sale(shop_id=shop_id, source=source, external_id=external_id[:120], sold_at=sold_at)
    db.add(sale)
    db.flush()
    who_obj = actor(shop_id, who)
    total = Decimal("0")
    for ln in lines:
        qty = int(ln.get("qty") or 0)
        if qty == 0:
            continue
        amount = Decimal(str(ln.get("amount") or 0)).quantize(Decimal("0.01"))
        total += amount
        product, _ = matcher.find(ln.get("key", ""), ln.get("name", ""), tuple(ln.get("codes", ())))
        sale.lines.append(SaleLine(shop_id=shop_id, product_id=product.id if product else None,
                                   external_key=str(ln.get("key", ""))[:250], name=str(ln.get("name", ""))[:250],
                                   qty=qty, amount=amount))
        if product and apply_stock:
            move_stock(db, who_obj, product, -qty, "sale", f"{sale.source_label} sale {external_id}"[:255])
    sale.total = total
    return sale


def unmatched_items(db: Session, shop_id: str) -> list[dict]:
    """Sold items that couldn't be linked to a product (stock wasn't reduced for these yet)."""
    stmt = (select(Sale.source, SaleLine.external_key, func.max(SaleLine.name), func.sum(SaleLine.qty), func.count())
            .join(Sale).where(SaleLine.shop_id == shop_id, SaleLine.product_id.is_(None))
            .group_by(Sale.source, SaleLine.external_key))
    ignored = {(l.source, l.external_key) for l in db.scalars(
        select(ProductLink).where(ProductLink.shop_id == shop_id, ProductLink.product_id.is_(None)))}
    out = []
    for source, key, name, qty, n in db.execute(stmt):
        if (source, key) in ignored:
            continue
        out.append({"source": source, "key": key, "name": name or key, "qty": int(qty or 0), "lines": n})
    return sorted(out, key=lambda x: -x["qty"])


def link_item(db: Session, shop_id: str, source: str, key: str, product: Product | None, who: str) -> int:
    """Remember the link and apply it to past unmatched sales (reducing stock now). Returns units applied."""
    link = db.scalars(select(ProductLink).where(ProductLink.shop_id == shop_id, ProductLink.source == source,
                                               ProductLink.external_key == key)).first()
    if not link:
        link = ProductLink(shop_id=shop_id, source=source, external_key=key)
        db.add(link)
    link.product_id = product.id if product else None
    applied = 0
    if product:
        lines = db.scalars(select(SaleLine).join(Sale).where(SaleLine.shop_id == shop_id, Sale.source == source,
                                                             SaleLine.external_key == key, SaleLine.product_id.is_(None)))
        for ln in lines:
            ln.product_id = product.id
            applied += ln.qty
        if applied:
            move_stock(db, actor(shop_id, who), product, -applied, "sale", f"Linked earlier sales: {key}"[:255])
    db.commit()
    return applied


# ------------------------------------------------------------------ file import

def checksum(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _to_dec(text) -> Decimal:
    try:
        return Decimal(str(text).replace("€", "").replace(",", "").strip() or "0")
    except InvalidOperation:
        return Decimal("0")


def _to_date(text) -> date | None:
    t = str(text).strip()
    if not t:
        return None
    if isinstance(text, datetime):
        return text.date()
    if isinstance(text, date):
        return text
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%Y/%m/%d", "%d/%m/%y", "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%dT%H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y %H:%M:%S"):
        try:
            return datetime.strptime(t[:19], fmt).date()
        except ValueError:
            continue
    return None


def prepare_file_rows(rows: list[dict], matcher: Matcher) -> dict:
    """Turns a sales report into per-day lines, matched to products where possible."""
    days: dict[str, dict] = {}
    for r in rows:
        qty_txt = str(r.get("stock", "")).strip()
        try:
            qty = int(float(qty_txt))
        except ValueError:
            continue
        if qty == 0:
            continue
        code = str(r.get("barcode", "")).strip()
        sku = str(r.get("sku", "")).strip()
        name = str(r.get("name", "")).strip()
        key = code or sku or _norm(name)
        if not key:
            continue
        d = _to_date(r.get("date", "")) or date.today()
        day = days.setdefault(d.isoformat(), {})
        ln = day.setdefault(key, {"key": key, "name": name or key, "codes": [c for c in (code, sku) if c], "qty": 0,
                                  "amount": "0"})
        ln["qty"] += qty
        ln["amount"] = str(_to_dec(ln["amount"]) + _to_dec(r.get("amount", "0")))
    preview = {}
    for d, lines in days.items():
        for ln in lines.values():
            p, decided = matcher.find(ln["key"], ln["name"], tuple(ln["codes"]))
            agg = preview.setdefault(ln["key"], {"key": ln["key"], "name": ln["name"], "qty": 0,
                                                 "product": p, "ignored": decided and p is None})
            agg["qty"] += ln["qty"]
    return {"days": {d: list(v.values()) for d, v in sorted(days.items())}, "preview": list(preview.values())}


def import_file(db: Session, shop_id: str, batch_id: int, days: dict, mapping: dict[str, int | None],
                matcher: Matcher, who: str) -> dict:
    """Records one sale per day of the report. mapping holds the user's choices for unmatched items."""
    for key, pid in mapping.items():
        product = matcher.by_id.get(pid) if pid else None
        link = db.scalars(select(ProductLink).where(ProductLink.shop_id == shop_id, ProductLink.source == "csv",
                                                   ProductLink.external_key == key)).first()
        if not link:
            link = ProductLink(shop_id=shop_id, source="csv", external_key=key)
            db.add(link)
        link.product_id = product.id if product else None
        matcher.links[key] = link
    db.flush()
    units = matched = 0
    for d, lines in days.items():
        sold_at = datetime.combine(date.fromisoformat(d), time(18, 0), tzinfo=timezone.utc)
        sale = record_sale(db, shop_id, "csv", f"file{batch_id}-{d}", sold_at, lines, matcher, who)
        if sale:
            for ln in sale.lines:
                units += ln.qty
                matched += ln.qty if ln.product_id else 0
    db.commit()
    return {"units": units, "matched": matched}


# ------------------------------------------------------------------ demo till

def demo_sales(db: Session, shop_id: str, n: int = 25) -> int:
    """Creates realistic till sales right now, for demos (clearly labelled 'Demo till')."""
    prods = [p for p in shop_products(db, shop_id) if p.stock > 0]
    if not prods:
        return 0
    rng = random.Random()
    weights = [max(1, p.target_stock) for p in prods]
    matcher = Matcher(db, shop_id, "demo")
    now = datetime.now(timezone.utc)
    made = 0
    for i in range(n):
        basket = {}
        for _ in range(rng.choice([1, 1, 1, 2, 2, 3])):
            p = rng.choices(prods, weights)[0]
            basket[p.id] = basket.get(p.id, 0) + 1
        lines = []
        for pid, q in basket.items():
            p = matcher.by_id[pid]
            q = min(q, max(0, p.stock))
            if q:
                lines.append({"key": p.barcode or str(p.id), "name": p.name, "codes": [p.barcode, p.sku],
                              "qty": q, "amount": str((p.sell_price or 0) * q)})
        if lines:
            stamp = now - timedelta(minutes=(n - i) * rng.randint(3, 12))
            if record_sale(db, shop_id, "demo", f"demo-{now:%Y%m%d%H%M%S}-{i}", stamp, lines, matcher, "Demo till"):
                made += 1
    db.commit()
    return made


# ------------------------------------------------------------------ reporting

def period_start(period: str) -> datetime:
    today = datetime.combine(date.today(), time.min, tzinfo=timezone.utc)
    return {"today": today, "7d": today - timedelta(days=6), "30d": today - timedelta(days=29),
            "90d": today - timedelta(days=89), "365d": today - timedelta(days=364)}.get(period, today - timedelta(days=6))


def sales_lines(db: Session, shop_id: str, period: str, source: str = "", q: str = "") -> list[SaleLine]:
    stmt = (select(SaleLine).join(Sale).where(SaleLine.shop_id == shop_id, Sale.sold_at >= period_start(period)))
    if source:
        stmt = stmt.where(Sale.source == source)
    rows = list(db.scalars(stmt.order_by(Sale.sold_at.desc(), SaleLine.id)))
    if q:
        ql = q.lower()
        rows = [l for l in rows if ql in (l.product.name if l.product else l.name).lower()]
    return rows


def sales_csv(lines: list[SaleLine]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["date", "time", "source", "sale", "product", "barcode", "matched", "qty", "amount"])
    for l in lines:
        s = l.sale
        w.writerow([s.sold_at.strftime("%Y-%m-%d"), s.sold_at.strftime("%H:%M"), s.source_label, s.external_id,
                    l.product.name if l.product else l.name, l.product.barcode if l.product else l.external_key,
                    "yes" if l.product_id else "no", l.qty, l.amount])
    return buf.getvalue()


def _aware_dt(d: datetime) -> datetime:
    """SQLite gives naive datetimes; treat them as UTC so comparisons work everywhere."""
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
