"""Purchase orders and goods in: suggestions, matching deliveries, receiving stock and supplier performance."""
import csv
import difflib
import io
import random
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import (GoodsReceipt, GoodsReceiptLine, Product, PurchaseOrder, PurchaseOrderLine, Supplier,
                     User)
from .services import move_stock, shop_products

OPEN_STATUSES = ("draft", "sent", "partial")


def on_order(db: Session, shop_id: str) -> dict[int, int]:
    """Units already ordered (draft, sent or part received) and not yet delivered, per product."""
    stmt = (select(PurchaseOrderLine.product_id,
                   func.sum(PurchaseOrderLine.qty_ordered - PurchaseOrderLine.qty_received))
            .join(PurchaseOrder)
            .where(PurchaseOrder.shop_id == shop_id, PurchaseOrder.status.in_(OPEN_STATUSES))
            .group_by(PurchaseOrderLine.product_id))
    return {pid: max(0, int(q or 0)) for pid, q in db.execute(stmt)}


def suggestions(db: Session, shop_id: str) -> list[dict]:
    """Products below their reorder point, with the quantity needed to reach target (minus what's on order)."""
    oo = on_order(db, shop_id)
    out = []
    for p in shop_products(db, shop_id):
        if p.stock >= p.min_stock:
            continue
        qty = p.target_stock - p.stock - oo.get(p.id, 0)
        if qty > 0:
            out.append({"product": p, "qty": qty, "on_order": oo.get(p.id, 0)})
    return out


def next_number(db: Session, shop_id: str) -> str:
    n = db.scalar(select(func.count()).select_from(PurchaseOrder).where(PurchaseOrder.shop_id == shop_id)) or 0
    while True:
        n += 1
        number = f"PO-{n:05d}"
        if not db.scalars(select(PurchaseOrder).where(PurchaseOrder.shop_id == shop_id,
                                                      PurchaseOrder.number == number)).first():
            return number


def create_po(db: Session, user: User, supplier: Supplier, lines: list[tuple[Product, int]], notes: str = "") -> PurchaseOrder:
    po = PurchaseOrder(shop_id=user.shop_id, number=next_number(db, user.shop_id), supplier_id=supplier.id,
                       status="draft", notes=notes, created_by=user.email)
    db.add(po)
    for product, qty in lines:
        if qty > 0:
            po.lines.append(PurchaseOrderLine(product_id=product.id, qty_ordered=qty, unit_cost=product.cost_price or 0))
    db.flush()
    return po


def mark_sent(po: PurchaseOrder) -> None:
    po.status = "sent"
    po.sent_at = datetime.now(timezone.utc)
    po.expected_date = date.today() + timedelta(days=po.supplier.lead_time_days or 0)


def order_text(po: PurchaseOrder, shop_name: str) -> str:
    lines = [f"Hi {po.supplier.contact_name or po.supplier.name},", "",
             f"Please supply the following for {shop_name} (order {po.number}):", ""]
    for l in po.lines:
        code = f" [{l.product.barcode or l.product.sku}]" if (l.product.barcode or l.product.sku) else ""
        lines.append(f"- {l.qty_ordered} x {l.product.name}{code}")
    lines += ["", f"Total units: {po.units_ordered}", "", "Please confirm the delivery date.", "", "Thanks,", shop_name]
    return "\n".join(lines)


def po_csv(po: PurchaseOrder) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["po_number", "supplier", "product", "barcode", "sku", "qty_ordered", "qty_received", "unit_cost", "line_cost"])
    for l in po.lines:
        w.writerow([po.number, po.supplier.name, l.product.name, l.product.barcode, l.product.sku,
                    l.qty_ordered, l.qty_received, l.unit_cost, l.line_cost])
    return buf.getvalue()


# ------------------------------------------------------------ delivery matching

def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text).lower()).strip()


def match_rows(rows: list[dict], products: list[Product], prefer: list[Product] | None = None) -> tuple[dict[int, int], list[dict]]:
    """Match delivery rows to products by barcode, SKU, exact name, then close name.

    Returns ({product_id: qty}, unmatched_rows). Products on the order are preferred for fuzzy matches."""
    by_bar = {p.barcode: p for p in products if p.barcode}
    by_sku = {p.sku.lower(): p for p in products if p.sku}
    by_name = {_norm(p.name): p for p in products}
    pool = {_norm(p.name): p for p in (prefer or [])} or by_name
    found: dict[int, int] = {}
    unmatched = []
    for row in rows:
        qty_txt = str(row.get("stock", "")).strip()
        try:
            qty = int(float(qty_txt)) if qty_txt else 1
        except ValueError:
            qty = 0
        code = str(row.get("barcode", "")).strip()
        sku = str(row.get("sku", "")).strip()
        name = str(row.get("name", "")).strip()
        p = by_bar.get(code) or by_bar.get(sku) or by_sku.get(sku.lower()) or by_sku.get(code.lower()) \
            or by_name.get(_norm(name))
        if p is None and name:
            hit = difflib.get_close_matches(_norm(name), list(pool), n=1, cutoff=0.82) or \
                difflib.get_close_matches(_norm(name), list(by_name), n=1, cutoff=0.9)
            if hit:
                p = pool.get(hit[0]) or by_name.get(hit[0])
        if p is None:
            if qty:
                unmatched.append({"text": name or code or sku, "code": code or sku, "qty": qty})
            continue
        found[p.id] = found.get(p.id, 0) + max(0, qty)
    return found, unmatched


def check_lines(po: PurchaseOrder | None, received: dict[int, int], products: dict[int, Product]) -> list[dict]:
    """Compare what arrived with what was still outstanding on the order."""
    lines = []
    seen = set()
    if po:
        for l in po.lines:
            exp = l.outstanding
            if exp == 0 and l.product_id not in received:
                continue
            got = received.get(l.product_id, 0)
            seen.add(l.product_id)
            outcome = ("complete" if got == exp else "short" if 0 < got < exp else "missing" if got == 0
                       else "over")
            lines.append({"product": l.product, "expected": exp, "received": got, "outcome": outcome})
    for pid, got in received.items():
        if pid in seen or got <= 0 or pid not in products:
            continue
        lines.append({"product": products[pid], "expected": 0, "received": got,
                      "outcome": "extra" if po else "complete"})
    order = {"missing": 0, "short": 1, "extra": 2, "over": 3, "complete": 4}
    return sorted(lines, key=lambda x: (order[x["outcome"]], x["product"].name))


def receive(db: Session, user: User, po: PurchaseOrder | None, supplier: Supplier | None, lines: list[dict],
            method: str, reference: str = "", notes: str = "") -> GoodsReceipt:
    today = date.today()
    rec = GoodsReceipt(shop_id=user.shop_id, po_id=po.id if po else None,
                       supplier_id=(po.supplier_id if po else (supplier.id if supplier else None)),
                       reference=reference[:100], method=method, notes=notes[:2000], user_email=user.email,
                       on_time=(today <= po.expected_date) if (po and po.expected_date) else None)
    db.add(rec)
    po_lines = {l.product_id: l for l in po.lines} if po else {}
    for ln in lines:
        p = ln["product"]
        rec.lines.append(GoodsReceiptLine(product_id=p.id, qty_expected=ln["expected"],
                                          qty_received=ln["received"], outcome=ln["outcome"]))
        if ln["received"]:
            note = f"{po.number if po else 'Delivery'}" + (f" · {reference}" if reference else "")
            move_stock(db, user, p, ln["received"], "goods_in", note)
        if p.id in po_lines:
            po_lines[p.id].qty_received += ln["received"]
        elif po and ln["received"]:
            po.lines.append(PurchaseOrderLine(product_id=p.id, qty_ordered=0, qty_received=ln["received"],
                                              unit_cost=p.cost_price or 0))
    if po:
        db.flush()
        po.status = "received" if all(l.outstanding == 0 for l in po.lines) else "partial"
        if po.status == "received":
            po.received_at = datetime.now(timezone.utc)
    db.commit()
    return rec


def claim_message(po: PurchaseOrder | None, lines: list[dict], reference: str, shop_name: str) -> str:
    problems = [l for l in lines if l["outcome"] in ("short", "missing", "over", "extra")]
    if not problems or not po:
        return ""
    out = [f"Hi {po.supplier.contact_name or po.supplier.name},", "",
           f"We received the delivery for order {po.number}" + (f" (delivery note {reference})" if reference else "")
           + " and found these differences:", ""]
    for l in problems:
        name = l["product"].name
        if l["outcome"] == "missing":
            out.append(f"- {name}: ordered {l['expected']}, none received")
        elif l["outcome"] == "short":
            out.append(f"- {name}: ordered {l['expected']}, received {l['received']} ({l['expected'] - l['received']} short)")
        elif l["outcome"] == "over":
            out.append(f"- {name}: ordered {l['expected']}, received {l['received']} ({l['received'] - l['expected']} extra)")
        else:
            out.append(f"- {name}: received {l['received']} but it was not on the order")
    out += ["", "Please send the missing items or issue a credit note, and let us know how you'd like to handle any extras.",
            "", "Thanks,", shop_name]
    return "\n".join(out)


def sample_note(po: PurchaseOrder, products: list[Product]) -> str:
    """A realistic supplier delivery note for testing: a few lines short or missing, sometimes an extra item."""
    rng = random.Random(po.id * 7919)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Item Code", "Description", "Qty Delivered"])
    for l in po.lines:
        q = l.outstanding
        r = rng.random()
        if r < 0.08:
            q = 0
        elif r < 0.25 and q > 1:
            q -= rng.randint(1, min(2, q - 1))
        w.writerow([l.product.barcode or l.product.sku, l.product.name.upper(), q])
    others = [p for p in products if p.id not in {l.product_id for l in po.lines} and p.supplier_id == po.supplier_id]
    if others and rng.random() < 0.4:
        p = rng.choice(others)
        w.writerow([p.barcode or p.sku, p.name.upper(), 1])
    return buf.getvalue()


# ------------------------------------------------------------ supplier performance

def supplier_stats(db: Session, shop_id: str) -> dict[int, dict]:
    stats: dict[int, dict] = {}
    receipts = db.scalars(select(GoodsReceipt).where(GoodsReceipt.shop_id == shop_id, GoodsReceipt.po_id.is_not(None)))
    for r in receipts:
        st = stats.setdefault(r.supplier_id, {"deliveries": 0, "on_time": 0, "timed": 0, "lines": 0,
                                              "lines_full": 0, "ordered": 0, "received": 0})
        st["deliveries"] += 1
        if r.on_time is not None:
            st["timed"] += 1
            st["on_time"] += bool(r.on_time)
        for l in r.lines:
            if l.qty_expected > 0:
                st["lines"] += 1
                st["lines_full"] += l.qty_received >= l.qty_expected
                st["ordered"] += l.qty_expected
                st["received"] += min(l.qty_received, l.qty_expected)
    for st in stats.values():
        st["fill_rate"] = round(100 * st["received"] / st["ordered"]) if st["ordered"] else None
        st["in_full"] = round(100 * st["lines_full"] / st["lines"]) if st["lines"] else None
        st["on_time_pct"] = round(100 * st["on_time"] / st["timed"]) if st["timed"] else None
    return stats
