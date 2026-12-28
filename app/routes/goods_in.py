import json
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import orders as svc
from .. import vision
from ..db import get_db
from ..models import GoodsReceipt, Product, PurchaseOrder, Supplier, User
from ..services import read_table, shop_products, suppliers
from ..web import check_csrf, redirect, render, shop_user, to_int

router = APIRouter(prefix="/goods-in")
METHODS = {"upload": "Upload Excel/CSV", "typed": "Type quantities", "scan": "Scan items", "photo": "Photo of delivery note"}


def _po(db: Session, user: User, po_id) -> PurchaseOrder | None:
    po = db.get(PurchaseOrder, to_int(po_id)) if po_id else None
    return po if po and po.shop_id == user.shop_id and po.status in ("draft", "sent", "partial") else None


def _supplier(db: Session, user: User, sid) -> Supplier | None:
    s = db.get(Supplier, to_int(sid)) if sid else None
    return s if s and s.shop_id == user.shop_id and s.active else None


@router.get("")
def goods_in_list(request: Request, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    open_pos = list(db.scalars(select(PurchaseOrder).where(PurchaseOrder.shop_id == user.shop_id,
                                                         PurchaseOrder.status.in_(("sent", "partial")))
                               .order_by(PurchaseOrder.expected_date)))
    receipts = list(db.scalars(select(GoodsReceipt).where(GoodsReceipt.shop_id == user.shop_id)
                               .order_by(GoodsReceipt.received_at.desc()).limit(50)))
    return render(request, "goods_in/list.html", user=user, nav="goods_in", open_pos=open_pos, receipts=receipts,
                  suppliers=suppliers(db, user.shop_id))


@router.get("/new")
def new(request: Request, po_id: int = 0, supplier_id: int = 0, method: str = "upload",
        user: User = Depends(shop_user), db: Session = Depends(get_db)):
    po = _po(db, user, po_id)
    sup = po.supplier if po else _supplier(db, user, supplier_id)
    if not po and not sup:
        return redirect("/goods-in", "Choose an open order, or a supplier for a delivery without an order.", "error")
    method = method if method in METHODS else "upload"
    prods = shop_products(db, user.shop_id)
    typed_rows = []
    if method == "typed":
        if po:
            typed_rows = [{"product": l.product, "expected": l.outstanding, "value": l.outstanding}
                          for l in po.lines if l.outstanding > 0]
        else:
            typed_rows = [{"product": p, "expected": 0, "value": ""}
                          for p in shop_products(db, user.shop_id, supplier_id=sup.id)]
    catalogue = {}
    if method == "scan":
        for p in prods:
            for code in {p.barcode, p.sku}:
                if code:
                    catalogue[code] = {"id": p.id, "name": p.name}
    return render(request, "goods_in/new.html", user=user, nav="goods_in", po=po, sup=sup, method=method,
                  methods=METHODS, typed_rows=typed_rows, products=prods,
                  catalogue=json.dumps(catalogue), vision_on=vision.enabled())


def _collect(form) -> dict[int, int]:
    got: dict[int, int] = {}
    for key, val in form.items():
        if key.startswith("recv_") and str(val).strip() != "":
            got[to_int(key[5:])] = got.get(to_int(key[5:]), 0) + max(0, to_int(val))
    # unmatched lines the user mapped to a product on the check page
    i = 0
    while f"unm_qty_{i}" in form:
        pid = to_int(form.get(f"unm_map_{i}"))
        if pid:
            got[pid] = got.get(pid, 0) + max(0, to_int(form.get(f"unm_qty_{i}")))
        i += 1
    return got


def _unmatched_kept(form) -> list[dict]:
    out, i = [], 0
    while f"unm_qty_{i}" in form:
        if not to_int(form.get(f"unm_map_{i}")):
            out.append({"text": form.get(f"unm_text_{i}", ""), "code": form.get(f"unm_code_{i}", ""),
                        "qty": to_int(form.get(f"unm_qty_{i}"))})
        i += 1
    return out


@router.post("/check", dependencies=[Depends(check_csrf)])
async def check(request: Request, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    form = await request.form()
    po = _po(db, user, form.get("po_id"))
    sup = po.supplier if po else _supplier(db, user, form.get("supplier_id"))
    method = form.get("method", "typed")
    if method not in METHODS:
        method = "typed"
    if not po and not sup:
        return redirect("/goods-in", "Choose an order or supplier first.", "error")
    prods = shop_products(db, user.shop_id)
    by_id = {p.id: p for p in prods}
    reference = str(form.get("reference", ""))[:100]
    unmatched: list[dict] = []
    back = f"/goods-in/new?method={method}&" + (f"po_id={po.id}" if po else f"supplier_id={sup.id}")
    if form.get("stage") == "input" and method in ("upload", "photo"):
        upload = form.get("file")
        data = await upload.read() if upload and hasattr(upload, "read") else b""
        if not data:
            return redirect(back, "Choose a file first.", "error")
        try:
            if method == "upload":
                rows = read_table(upload.filename or "note.csv", data)
            else:
                ref, rows = vision.read_delivery_note(data, upload.content_type or "")
                reference = reference or ref
        except vision.VisionError as e:
            return redirect(back, str(e), "error")
        except Exception:
            rows = []
        if not rows:
            return redirect(back, "Couldn't find any product lines. Check the file has a header row with a code or "
                                  "description column and a quantity column.", "error")
        prefer = [l.product for l in po.lines] if po else None
        received, unmatched = svc.match_rows(rows, prods, prefer)
    else:
        received = {pid: q for pid, q in _collect(form).items() if pid in by_id}
        unmatched = _unmatched_kept(form)
        if form.get("stage") == "input" and method == "scan":
            for code, qty in zip(form.getlist("unk_code"), form.getlist("unk_qty")):
                unmatched.append({"text": code, "code": code, "qty": to_int(qty)})
    lines = svc.check_lines(po, received, by_id)
    if not lines and not unmatched:
        return redirect(back, "Nothing was entered. Add the quantities you received.", "error")
    summary = {k: sum(l["outcome"] == k for l in lines) for k in ("complete", "short", "missing", "over", "extra")}
    expected = sum(l["expected"] for l in lines)
    got = sum(min(l["received"], l["expected"]) for l in lines if l["expected"])
    fill = round(100 * got / expected) if expected else None
    return render(request, "goods_in/check.html", user=user, nav="goods_in", po=po, sup=sup, method=method,
                  lines=lines, unmatched=unmatched, products=prods, reference=reference, summary=summary,
                  fill=fill, units=sum(l["received"] for l in lines), notes=form.get("notes", ""))


@router.post("/confirm", dependencies=[Depends(check_csrf)])
async def confirm(request: Request, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    form = await request.form()
    po = _po(db, user, form.get("po_id"))
    sup = po.supplier if po else _supplier(db, user, form.get("supplier_id"))
    if not po and not sup:
        return redirect("/goods-in", "This delivery's order is no longer open.", "error")
    by_id = {p.id: p for p in shop_products(db, user.shop_id)}
    received = {pid: q for pid, q in _collect(form).items() if pid in by_id}
    if po and po.status == "draft":
        svc.mark_sent(po)
    lines = svc.check_lines(po, received, by_id)
    if not any(l["received"] for l in lines) and not po:
        return redirect("/goods-in", "Nothing to receive.", "error")
    rec = svc.receive(db, user, po, sup, lines, method=str(form.get("method", "typed")),
                      reference=str(form.get("reference", "")), notes=str(form.get("notes", "")))
    return redirect(f"/goods-in/{rec.id}", f"Delivery confirmed: {rec.units} units added to stock.")


@router.get("/{rid}")
def receipt(request: Request, rid: int, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    rec = db.get(GoodsReceipt, rid)
    if not rec or rec.shop_id != user.shop_id:
        return redirect("/goods-in", "Delivery not found.", "error")
    lines = [{"product": l.product, "expected": l.qty_expected, "received": l.qty_received, "outcome": l.outcome}
             for l in rec.lines]
    claim = svc.claim_message(rec.po, lines, rec.reference, user.shop.name)
    mailto = ""
    if claim and rec.po and rec.po.supplier.email:
        mailto = (f"mailto:{rec.po.supplier.email}?subject={quote(f'Delivery issue - order {rec.po.number}')}"
                  f"&body={quote(claim)}")
    return render(request, "goods_in/receipt.html", user=user, nav="goods_in", rec=rec, lines=lines,
                  claim=claim, mailto=mailto)
