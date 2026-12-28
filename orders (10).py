from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import orders as svc
from ..db import get_db
from ..models import PO_STATUS, Product, PurchaseOrder, PurchaseOrderLine, Supplier, User
from ..services import shop_products, suppliers
from ..web import check_csrf, redirect, render, shop_user, to_int

router = APIRouter(prefix="/orders")


def _get(db: Session, user: User, po_id: int) -> PurchaseOrder | None:
    po = db.get(PurchaseOrder, po_id)
    return po if po and po.shop_id == user.shop_id else None


def _supplier(db: Session, user: User, sid: int) -> Supplier | None:
    s = db.get(Supplier, sid) if sid else None
    return s if s and s.shop_id == user.shop_id and s.active else None


@router.get("")
def order_list(request: Request, status: str = "", user: User = Depends(shop_user), db: Session = Depends(get_db)):
    stmt = select(PurchaseOrder).where(PurchaseOrder.shop_id == user.shop_id)
    all_pos = list(db.scalars(stmt.order_by(PurchaseOrder.created_at.desc(), PurchaseOrder.id.desc())))
    counts = {k: sum(p.status == k for p in all_pos) for k in PO_STATUS}
    if status == "open":
        rows = [p for p in all_pos if p.status in ("sent", "partial")]
    elif status in PO_STATUS:
        rows = [p for p in all_pos if p.status == status]
    else:
        rows = all_pos
    n_suggest = len(svc.suggestions(db, user.shop_id))
    return render(request, "orders/list.html", user=user, nav="orders", rows=rows, status=status, counts=counts,
                  statuses=PO_STATUS, n_suggest=n_suggest)


@router.get("/suggest")
def suggest_page(request: Request, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    items = svc.suggestions(db, user.shop_id)
    groups: dict = {}
    no_supplier = []
    for it in items:
        sup = it["product"].supplier
        if sup and sup.active:
            groups.setdefault(sup.id, {"supplier": sup, "items": []})["items"].append(it)
        else:
            no_supplier.append(it)
    groups = sorted(groups.values(), key=lambda g: g["supplier"].name)
    return render(request, "orders/suggest.html", user=user, nav="orders", groups=groups, no_supplier=no_supplier)


@router.post("/suggest", dependencies=[Depends(check_csrf)])
async def suggest_create(request: Request, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    form = await request.form()
    by_supplier: dict[int, list] = {}
    for key, val in form.items():
        if not key.startswith("qty_"):
            continue
        pid = to_int(key[4:])
        qty = to_int(val)
        if qty <= 0 or not form.get(f"inc_{pid}"):
            continue
        p = db.get(Product, pid)
        if not p or p.shop_id != user.shop_id or not p.active or not p.supplier_id:
            continue
        by_supplier.setdefault(p.supplier_id, []).append((p, qty))
    if not by_supplier:
        return redirect("/orders/suggest", "Nothing selected. Tick the products you want to order.", "error")
    made = []
    for sid, lines in by_supplier.items():
        sup = _supplier(db, user, sid)
        if sup:
            made.append(svc.create_po(db, user, sup, lines))
    db.commit()
    if len(made) == 1:
        return redirect(f"/orders/{made[0].id}", f"Draft {made[0].number} created. Check it, then mark it as sent.")
    return redirect("/orders?status=draft", f"{len(made)} draft orders created, one per supplier. Open each to send it.")


@router.get("/new")
def new_page(request: Request, supplier_id: int = 0, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    sups = suppliers(db, user.shop_id)
    sup = _supplier(db, user, supplier_id)
    rows = []
    if sup:
        need = {it["product"].id: it["qty"] for it in svc.suggestions(db, user.shop_id)}
        oo = svc.on_order(db, user.shop_id)
        rows = [{"product": p, "suggest": need.get(p.id, 0), "on_order": oo.get(p.id, 0)}
                for p in shop_products(db, user.shop_id, supplier_id=sup.id)]
    return render(request, "orders/new.html", user=user, nav="orders", suppliers=sups, sup=sup, rows=rows)


@router.post("/new", dependencies=[Depends(check_csrf)])
async def new_create(request: Request, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    form = await request.form()
    sup = _supplier(db, user, to_int(form.get("supplier_id")))
    if not sup:
        return redirect("/orders/new", "Choose a supplier first.", "error")
    lines = []
    for key, val in form.items():
        if key.startswith("qty_") and to_int(val) > 0:
            p = db.get(Product, to_int(key[4:]))
            if p and p.shop_id == user.shop_id and p.active:
                lines.append((p, to_int(val)))
    if not lines:
        return redirect(f"/orders/new?supplier_id={sup.id}", "Enter a quantity for at least one product.", "error")
    po = svc.create_po(db, user, sup, lines, notes=str(form.get("notes", ""))[:2000])
    db.commit()
    return redirect(f"/orders/{po.id}", f"Draft {po.number} created.")


@router.get("/{po_id}")
def detail(request: Request, po_id: int, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    po = _get(db, user, po_id)
    if not po:
        return redirect("/orders", "Order not found.", "error")
    text = svc.order_text(po, user.shop.name)
    mailto = ""
    if po.supplier.email:
        mailto = f"mailto:{po.supplier.email}?subject={quote(f'Purchase order {po.number}')}&body={quote(text)}"
    others = [p for p in shop_products(db, user.shop_id) if p.id not in {l.product_id for l in po.lines}]
    from ..models import GoodsReceipt
    receipts = list(db.scalars(select(GoodsReceipt).where(GoodsReceipt.po_id == po.id)
                               .order_by(GoodsReceipt.received_at.desc())))
    return render(request, "orders/detail.html", user=user, nav="orders", po=po, text=text, mailto=mailto,
                  others=others, receipts=receipts)


@router.post("/{po_id}/update", dependencies=[Depends(check_csrf)])
async def update(request: Request, po_id: int, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    po = _get(db, user, po_id)
    if not po or po.status != "draft":
        return redirect(f"/orders/{po_id}", "Only draft orders can be changed.", "error")
    form = await request.form()
    for line in list(po.lines):
        if f"qty_{line.id}" in form:
            q = to_int(form.get(f"qty_{line.id}"))
            if q <= 0:
                po.lines.remove(line)
            else:
                line.qty_ordered = q
    add_pid, add_qty = to_int(form.get("add_product")), to_int(form.get("add_qty"))
    if add_pid and add_qty > 0:
        p = db.get(Product, add_pid)
        if p and p.shop_id == user.shop_id and p.active and p.id not in {l.product_id for l in po.lines}:
            po.lines.append(PurchaseOrderLine(product_id=p.id, qty_ordered=add_qty, unit_cost=p.cost_price or 0))
    po.notes = str(form.get("notes", po.notes))[:2000]
    db.commit()
    return redirect(f"/orders/{po.id}", "Order updated.")


@router.post("/{po_id}/send", dependencies=[Depends(check_csrf)])
def send(po_id: int, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    po = _get(db, user, po_id)
    if not po or po.status != "draft":
        return redirect(f"/orders/{po_id}", "This order has already been sent.", "error")
    if not po.lines:
        return redirect(f"/orders/{po_id}", "Add at least one product before sending.", "error")
    svc.mark_sent(po)
    db.commit()
    return redirect(f"/orders/{po.id}", f"{po.number} marked as sent. Expected by {po.expected_date:%d %b}.")


@router.post("/{po_id}/cancel", dependencies=[Depends(check_csrf)])
def cancel(po_id: int, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    po = _get(db, user, po_id)
    if not po or po.status not in ("sent", "partial"):
        return redirect(f"/orders/{po_id}", "This order can't be cancelled.", "error")
    po.status = "cancelled"
    db.commit()
    return redirect(f"/orders/{po.id}", f"{po.number} cancelled. Anything still outstanding is no longer counted as on order.")


@router.post("/{po_id}/delete", dependencies=[Depends(check_csrf)])
def delete(po_id: int, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    po = _get(db, user, po_id)
    if not po or po.status != "draft":
        return redirect(f"/orders/{po_id}", "Only drafts can be deleted.", "error")
    number = po.number
    db.delete(po)
    db.commit()
    return redirect("/orders", f"Draft {number} deleted.")


@router.get("/{po_id}/order.csv")
def order_csv(po_id: int, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    po = _get(db, user, po_id)
    if not po:
        return redirect("/orders", "Order not found.", "error")
    return Response(svc.po_csv(po), media_type="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={po.number}.csv"})


@router.get("/{po_id}/sample-note.csv")
def sample_note(po_id: int, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    po = _get(db, user, po_id)
    if not po:
        return redirect("/orders", "Order not found.", "error")
    return Response(svc.sample_note(po, shop_products(db, user.shop_id)), media_type="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=sample-delivery-note-{po.number}.csv"})
