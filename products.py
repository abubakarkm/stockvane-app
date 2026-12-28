import csv
import io
import re
from datetime import date
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import Response
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import Product, User
from ..services import (PRODUCT_TEMPLATE, categories, find_by_code, import_products, load_sample_data,
                        move_stock, read_table, shop_products, suppliers)
from ..web import check_csrf, redirect, render, shop_user, to_decimal, to_int

router = APIRouter(prefix="/products")


def _get(db: Session, user: User, pid: int) -> Product | None:
    p = db.get(Product, pid)
    return p if p and p.shop_id == user.shop_id and p.active else None


@router.get("")
def product_list(request: Request, q: str = "", category: str = "", status: str = "",
                 user: User = Depends(shop_user), db: Session = Depends(get_db)):
    if q:
        hit = find_by_code(db, user.shop_id, q)
        if hit and hit.barcode == q.strip():
            return redirect(f"/products/{hit.id}")  # a scanned barcode jumps straight to the product
    rows = shop_products(db, user.shop_id, q=q, category=category, status=status)
    filters = urlencode({k: v for k, v in (("q", q), ("category", category), ("status", status)) if v})
    return render(request, "products/list.html", user=user, nav="products", rows=rows, q=q,
                  category=category, status=status, categories=categories(db, user.shop_id),
                  export_url="/products/export.csv" + ("?" + filters if filters else ""),
                  filtered=bool(filters))


@router.get("/new")
def product_new(request: Request, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    return render(request, "products/form.html", user=user, nav="products", p=None,
                  categories=categories(db, user.shop_id), suppliers=suppliers(db, user.shop_id))


def _fill(p: Product, form: dict) -> str | None:
    name = (form.get("name") or "").strip()
    if not name:
        return "Product name is required."
    p.name = name[:200]
    p.sku = (form.get("sku") or "").strip()[:64]
    p.barcode = (form.get("barcode") or "").strip()[:64]
    new_cat = (form.get("new_category") or "").strip()
    p.category = (new_cat or form.get("category") or "Uncategorised")[:80]
    sid = to_int(form.get("supplier_id"), 0)
    p.supplier_id = sid or None
    p.cost_price = to_decimal(form.get("cost_price"))
    p.sell_price = to_decimal(form.get("sell_price"))
    p.min_stock = max(0, to_int(form.get("min_stock"), 1))
    p.target_stock = max(p.min_stock, to_int(form.get("target_stock"), 3))
    return None


@router.post("/new", dependencies=[Depends(check_csrf)])
async def product_create(request: Request, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    form = dict(await request.form())
    p = Product(shop_id=user.shop_id, stock=0)
    err = _fill(p, form)
    if not err and p.barcode and find_by_code(db, user.shop_id, p.barcode):
        err = "Another product already uses this barcode."
    if not err and p.supplier_id and p.supplier_id not in {s.id for s in suppliers(db, user.shop_id)}:
        err = "Choose a supplier from the list."
    if err:
        return render(request, "products/form.html", user=user, nav="products", p=p, error=err,
                      categories=categories(db, user.shop_id), suppliers=suppliers(db, user.shop_id), status_code=400)
    db.add(p)
    db.flush()
    opening = to_int(form.get("stock"), 0)
    if opening:
        move_stock(db, user, p, opening, "opening", "Opening stock")
    db.commit()
    return redirect(f"/products/{p.id}", f"Added {p.name}.")


@router.get("/import")
def import_page(request: Request, user: User = Depends(shop_user)):
    return render(request, "products/import.html", user=user, nav="products")


@router.get("/import/template.csv")
def import_template(user: User = Depends(shop_user)):
    return Response(PRODUCT_TEMPLATE, media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=stockvane-products-template.csv"})


@router.post("/import", dependencies=[Depends(check_csrf)])
async def import_upload(request: Request, file: UploadFile = File(...), update_stock: str = Form(""),
                        user: User = Depends(shop_user), db: Session = Depends(get_db)):
    data = await file.read()
    if len(data) > 5 * 1024 * 1024:
        return render(request, "products/import.html", user=user, nav="products", error="File is too large (max 5 MB).", status_code=400)
    try:
        rows = read_table(file.filename or "upload.csv", data)
    except Exception:
        rows = []
    if not rows:
        return render(request, "products/import.html", user=user, nav="products", status_code=400,
                      error="Couldn't find any products in that file. Check it has a header row with a Name or Barcode column.")
    result = import_products(db, user, rows, update_stock=bool(update_stock))
    msg = f"Import done: {result['added']} added, {result['updated']} updated"
    if result["skipped"]:
        msg += f", {result['skipped']} skipped (no name)"
    return redirect("/products", msg + ".")


@router.get("/export.csv")
def export_csv(q: str = "", category: str = "", status: str = "", supplier_id: int = 0,
               user: User = Depends(shop_user), db: Session = Depends(get_db)):
    """Exports exactly what the product list is showing (search, category and status filters)."""
    rows = shop_products(db, user.shop_id, q=q, category=category, status=status, supplier_id=supplier_id or None)
    labels = {"out": "Out of stock", "low": "Low", "over": "Overstock", "ok": "OK"}
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["name", "sku", "barcode", "category", "supplier", "cost_price", "sell_price",
                "stock", "min_stock", "target_stock", "status", "order_qty"])
    for p in rows:
        w.writerow([p.name, p.sku, p.barcode, p.category, p.supplier.name if p.supplier else "",
                    p.cost_price, p.sell_price, p.stock, p.min_stock, p.target_stock,
                    labels.get(p.status, p.status), p.order_qty])
    parts = ["stockvane"]
    if status:
        parts.append(labels.get(status, status).lower().replace(" ", "-"))
    if category:
        parts.append(re.sub(r"[^a-z0-9]+", "-", category.lower()).strip("-"))
    if supplier_id and rows and rows[0].supplier:
        parts.append(re.sub(r"[^a-z0-9]+", "-", rows[0].supplier.name.lower()).strip("-"))
    if q:
        parts.append("search")
    if len(parts) == 1:
        parts.append("all-products")
    name = "-".join(parts) + "-" + date.today().isoformat() + ".csv"
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={name}"})


@router.post("/sample", dependencies=[Depends(check_csrf)])
def sample(user: User = Depends(shop_user), db: Session = Depends(get_db)):
    if shop_products(db, user.shop_id):
        return redirect("/products", "Sample data can only be loaded into an empty shop.", "error")
    res = load_sample_data(db, user)
    return redirect("/dashboard", f"Loaded {res['added']} sample products and 4 sample suppliers.")


@router.get("/{pid}")
def product_detail(request: Request, pid: int, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    p = _get(db, user, pid)
    if not p:
        return redirect("/products", "Product not found.", "error")
    from sqlalchemy import select
    from ..models import StockMovement
    moves = list(db.scalars(select(StockMovement).where(StockMovement.product_id == p.id,
                                                        StockMovement.shop_id == user.shop_id)
                            .order_by(StockMovement.created_at.desc(), StockMovement.id.desc()).limit(25)))
    from ..orders import on_order
    return render(request, "products/detail.html", user=user, nav="products", p=p, moves=moves,
                  on_order=on_order(db, user.shop_id).get(p.id, 0))


@router.get("/{pid}/edit")
def product_edit(request: Request, pid: int, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    p = _get(db, user, pid)
    if not p:
        return redirect("/products", "Product not found.", "error")
    return render(request, "products/form.html", user=user, nav="products", p=p,
                  categories=categories(db, user.shop_id), suppliers=suppliers(db, user.shop_id))


@router.post("/{pid}/edit", dependencies=[Depends(check_csrf)])
async def product_update(request: Request, pid: int, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    p = _get(db, user, pid)
    if not p:
        return redirect("/products", "Product not found.", "error")
    form = dict(await request.form())
    err = _fill(p, form)
    other = find_by_code(db, user.shop_id, p.barcode) if p.barcode else None
    if not err and other and other.id != p.id:
        err = "Another product already uses this barcode."
    if err:
        db.rollback()
        return render(request, "products/form.html", user=user, nav="products", p=p, error=err,
                      categories=categories(db, user.shop_id), suppliers=suppliers(db, user.shop_id), status_code=400)
    db.commit()
    return redirect(f"/products/{p.id}", "Saved.")


@router.post("/{pid}/delete", dependencies=[Depends(check_csrf)])
def product_delete(pid: int, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    p = _get(db, user, pid)
    if not p:
        return redirect("/products", "Product not found.", "error")
    p.active = False  # kept for history, hidden everywhere
    db.commit()
    return redirect("/products", f"Removed {p.name}.")
