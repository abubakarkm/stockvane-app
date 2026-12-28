import csv
import io
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import MOVEMENT_TYPES, Product, StockMovement, User
from ..services import categories, move_stock, set_counted, shop_products
from ..web import check_csrf, redirect, render, shop_user, to_int

router = APIRouter(prefix="/stock")

ADJUST_TYPES = {k: MOVEMENT_TYPES[k] for k in ("goods_in", "damaged", "expired", "return_supplier",
                                               "customer_return", "sale", "adjustment")}
OUT_TYPES = {"damaged", "expired", "return_supplier", "sale"}


@router.get("/count")
def count_page(request: Request, category: str = "", user: User = Depends(shop_user), db: Session = Depends(get_db)):
    rows = shop_products(db, user.shop_id, category=category)
    return render(request, "stock/count.html", user=user, nav="count", rows=rows, category=category,
                  categories=categories(db, user.shop_id))


@router.post("/count", dependencies=[Depends(check_csrf)])
async def count_save(request: Request, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    form = await request.form()
    changed = counted = 0
    missing = extra = 0
    for key, value in form.items():
        if not key.startswith("count_") or str(value).strip() == "":
            continue
        p = db.get(Product, to_int(key[6:]))
        if not p or p.shop_id != user.shop_id or not p.active:
            continue
        counted += 1
        diff = set_counted(db, user, p, max(0, to_int(value)))
        if diff:
            changed += 1
            missing += -diff if diff < 0 else 0
            extra += diff if diff > 0 else 0
    db.commit()
    if not counted:
        return redirect("/stock/count", "No counts entered. Type or scan the quantities you counted.", "error")
    msg = f"Saved {counted} counts. {changed} differed from the system"
    if missing or extra:
        msg += f" ({missing} units fewer, {extra} more than expected)"
    return redirect("/stock/history?type=count", msg + ".")


@router.get("/adjust/{pid}")
def adjust_page(request: Request, pid: int, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    p = db.get(Product, pid)
    if not p or p.shop_id != user.shop_id or not p.active:
        return redirect("/products", "Product not found.", "error")
    return render(request, "stock/adjust.html", user=user, nav="products", p=p, types=ADJUST_TYPES)


@router.post("/adjust/{pid}", dependencies=[Depends(check_csrf)])
def adjust_save(request: Request, pid: int, kind: str = Form(...), qty: str = Form(...), note: str = Form(""),
                user: User = Depends(shop_user), db: Session = Depends(get_db)):
    p = db.get(Product, pid)
    if not p or p.shop_id != user.shop_id or not p.active:
        return redirect("/products", "Product not found.", "error")
    n = to_int(qty)
    if kind not in ADJUST_TYPES or n == 0:
        return render(request, "stock/adjust.html", user=user, nav="products", p=p, types=ADJUST_TYPES,
                      error="Choose a reason and enter a quantity.", status_code=400)
    if kind == "adjustment":
        change = n  # can be + or -
    else:
        change = -abs(n) if kind in OUT_TYPES else abs(n)
    move_stock(db, user, p, change, kind, note)
    db.commit()
    sign = "+" if change > 0 else ""
    return redirect(f"/products/{p.id}", f"{ADJUST_TYPES[kind]}: {sign}{change}. Stock is now {p.stock}.")


def _history_rows(db: Session, user: User, type: str, days: int, q: str) -> list[StockMovement]:
    since = datetime.now(timezone.utc) - timedelta(days=max(1, min(days, 3650)))
    stmt = (select(StockMovement).join(Product)
            .where(StockMovement.shop_id == user.shop_id, StockMovement.created_at >= since))
    if type in MOVEMENT_TYPES:
        stmt = stmt.where(StockMovement.type == type)
    if q:
        stmt = stmt.where(Product.name.ilike(f"%{q.strip()}%"))
    return list(db.scalars(stmt.order_by(StockMovement.created_at.desc(), StockMovement.id.desc()).limit(5000)))


@router.get("/history")
def history(request: Request, type: str = "", days: int = 30, q: str = "",
            user: User = Depends(shop_user), db: Session = Depends(get_db)):
    rows = _history_rows(db, user, type, days, q)[:500]
    units_in = sum(m.qty_change for m in rows if m.qty_change > 0)
    units_out = -sum(m.qty_change for m in rows if m.qty_change < 0)
    params = {"days": days}
    if type:
        params["type"] = type
    if q:
        params["q"] = q
    return render(request, "stock/history.html", user=user, nav="history", rows=rows, type=type, days=days, q=q,
                  types=MOVEMENT_TYPES, units_in=units_in, units_out=units_out,
                  export_url="/stock/history.csv?" + urlencode(params))


@router.get("/history.csv")
def history_csv(type: str = "", days: int = 30, q: str = "",
                user: User = Depends(shop_user), db: Session = Depends(get_db)):
    rows = _history_rows(db, user, type, days, q)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["date", "time", "product", "barcode", "type", "change", "stock_after", "note", "by"])
    for m in rows:
        w.writerow([m.created_at.strftime("%Y-%m-%d"), m.created_at.strftime("%H:%M"), m.product.name,
                    m.product.barcode, m.type_label, m.qty_change, m.stock_after, m.note, m.user_email])
    kind = MOVEMENT_TYPES.get(type, "all").lower().replace(" ", "-")
    name = f"stockvane-history-{kind}-last-{days}-days-{date.today().isoformat()}.csv"
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={name}"})
