from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import Product, Supplier, User
from ..services import shop_products, suppliers
from ..web import check_csrf, redirect, render, shop_user, to_int

router = APIRouter(prefix="/suppliers")


def _get(db: Session, user: User, sid: int) -> Supplier | None:
    s = db.get(Supplier, sid)
    return s if s and s.shop_id == user.shop_id and s.active else None


@router.get("")
def supplier_list(request: Request, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    sups = suppliers(db, user.shop_id)
    prods = shop_products(db, user.shop_id)
    stats = {s.id: {"products": 0, "low": 0, "value": 0} for s in sups}
    for p in prods:
        if p.supplier_id in stats:
            st = stats[p.supplier_id]
            st["products"] += 1
            st["low"] += p.status in ("low", "out")
            st["value"] += p.stock_value
    from ..orders import supplier_stats
    perf = supplier_stats(db, user.shop_id)
    return render(request, "suppliers/list.html", user=user, nav="suppliers", rows=sups, stats=stats, perf=perf)


def _fill(s: Supplier, form: dict) -> str | None:
    name = (form.get("name") or "").strip()
    if not name:
        return "Supplier name is required."
    s.name = name[:120]
    s.contact_name = (form.get("contact_name") or "").strip()[:120]
    s.email = (form.get("email") or "").strip()[:255]
    s.phone = (form.get("phone") or "").strip()[:50]
    s.lead_time_days = max(0, to_int(form.get("lead_time_days"), 7))
    s.notes = (form.get("notes") or "").strip()[:2000]
    return None


def _name_taken(db: Session, user: User, name: str, exclude: int | None = None) -> bool:
    q = select(Supplier).where(Supplier.shop_id == user.shop_id, Supplier.name == name)
    found = db.scalars(q).first()
    return bool(found and found.id != exclude)


@router.get("/new")
def supplier_new(request: Request, user: User = Depends(shop_user)):
    return render(request, "suppliers/form.html", user=user, nav="suppliers", s=None)


@router.post("/new", dependencies=[Depends(check_csrf)])
async def supplier_create(request: Request, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    form = dict(await request.form())
    s = Supplier(shop_id=user.shop_id)
    err = _fill(s, form)
    if not err and _name_taken(db, user, s.name):
        err = "You already have a supplier with this name."
    if err:
        return render(request, "suppliers/form.html", user=user, nav="suppliers", s=s, error=err, status_code=400)
    db.add(s)
    db.commit()
    return redirect("/suppliers", f"Added {s.name}.")


@router.get("/{sid}")
def supplier_detail(request: Request, sid: int, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    s = _get(db, user, sid)
    if not s:
        return redirect("/suppliers", "Supplier not found.", "error")
    prods = shop_products(db, user.shop_id, supplier_id=s.id)
    from ..models import PurchaseOrder
    from ..orders import supplier_stats
    pos = list(db.scalars(select(PurchaseOrder).where(PurchaseOrder.supplier_id == s.id, PurchaseOrder.shop_id == user.shop_id)
                          .order_by(PurchaseOrder.created_at.desc()).limit(10)))
    return render(request, "suppliers/detail.html", user=user, nav="suppliers", s=s, rows=prods, pos=pos,
                  perf=supplier_stats(db, user.shop_id).get(s.id))


@router.get("/{sid}/edit")
def supplier_edit(request: Request, sid: int, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    s = _get(db, user, sid)
    if not s:
        return redirect("/suppliers", "Supplier not found.", "error")
    return render(request, "suppliers/form.html", user=user, nav="suppliers", s=s)


@router.post("/{sid}/edit", dependencies=[Depends(check_csrf)])
async def supplier_update(request: Request, sid: int, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    s = _get(db, user, sid)
    if not s:
        return redirect("/suppliers", "Supplier not found.", "error")
    form = dict(await request.form())
    err = _fill(s, form)
    if not err and _name_taken(db, user, s.name, exclude=s.id):
        err = "You already have a supplier with this name."
    if err:
        db.rollback()
        return render(request, "suppliers/form.html", user=user, nav="suppliers", s=s, error=err, status_code=400)
    db.commit()
    return redirect(f"/suppliers/{s.id}", "Saved.")


@router.post("/{sid}/delete", dependencies=[Depends(check_csrf)])
def supplier_delete(sid: int, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    s = _get(db, user, sid)
    if not s:
        return redirect("/suppliers", "Supplier not found.", "error")
    for p in db.scalars(select(Product).where(Product.supplier_id == s.id, Product.shop_id == user.shop_id)):
        p.supplier_id = None
    s.active = False
    s.name = f"{s.name} (removed {s.id})"[:120]  # frees the name for reuse
    db.commit()
    return redirect("/suppliers", "Supplier removed. Its products are kept without a supplier.")
