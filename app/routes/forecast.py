import csv
import io
from datetime import date

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from .. import forecast as fc
from ..db import get_db
from ..models import Product, User
from ..services import categories, move_stock
from ..web import check_csrf, redirect, render, shop_user, to_int

router = APIRouter(prefix="/forecast")
SHOW = {"": "All", "at_risk": "⚠️ At risk", "fast": "🔥 Fast", "steady": "✅ Steady", "slow": "🐢 Slow",
        "none": "⚪ No sales", "overstock": "📦 Overstock", "retarget": "🎯 Targets to update"}
METHODS = {"ml": "Machine learning (gradient boosting)", "smoothing": "Exponential smoothing with trend",
           "early": "Early estimate (average of the weeks so far)"}


def _filter(items, category, show):
    if category:
        items = [i for i in items if i.product.category == category]
    if show == "at_risk":
        items = [i for i in items if i.at_risk]
    elif show == "overstock":
        items = [i for i in items if i.overstock]
    elif show == "retarget":
        items = [i for i in items if i.needs_new_targets]
    elif show in ("fast", "steady", "slow", "none"):
        items = [i for i in items if i.label == show]
    return items


@router.get("")
def page(request: Request, category: str = "", show: str = "", user: User = Depends(shop_user),
         db: Session = Depends(get_db)):
    res = fc.forecast(db, user.shop_id)
    all_items = res.items
    cat_items = [i for i in all_items if not category or i.product.category == category]
    items = _filter(all_items, category, show if show in SHOW else "")
    counts = {k: len(_filter(all_items, category, k)) for k in SHOW}
    return render(request, "forecast/page.html", user=user, nav="forecast", res=res, items=items,
                  summary=fc.category_summary(all_items), categories=categories(db, user.shop_id), category=category,
                  show=show, shows=SHOW, counts=counts, methods=METHODS,
                  cat_weekly=sum(i.weekly for i in cat_items), cat_last4=sum(i.last4 for i in cat_items))


@router.get("/export.csv")
def export(category: str = "", show: str = "", user: User = Depends(shop_user), db: Session = Depends(get_db)):
    res = fc.forecast(db, user.shop_id)
    items = _filter(res.items, category, show)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["product", "category", "stock", "label", "forecast_per_week", "low", "high", "next_4_weeks",
                "sold_last_4_weeks", "trend_pct", "weeks_of_cover", "at_risk", "overstock", "min_now", "target_now",
                "smart_min", "smart_target"])
    for i in items:
        p = i.product
        w.writerow([p.name, p.category, p.stock, i.label, i.weekly, i.low, i.high, i.next4, i.last4,
                    "" if i.trend is None else i.trend, "" if i.weeks_cover is None else i.weeks_cover,
                    "yes" if i.at_risk else "", "yes" if i.overstock else "", p.min_stock, p.target_stock,
                    i.smart_min, i.smart_target])
    name = "-".join(x for x in ["stockvane-forecast", category.lower().replace(" ", "-").replace("&", "and"),
                                show.replace("_", "-"), date.today().isoformat()] if x) + ".csv"
    return Response(buf.getvalue(), media_type="text/csv", headers={"Content-Disposition": f"attachment; filename={name}"})


@router.post("/apply", dependencies=[Depends(check_csrf)])
async def apply_targets(request: Request, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    form = await request.form()
    ids = {to_int(v) for k, v in form.multi_items() if k == "pid"}
    if not ids:
        return redirect("/forecast", "Tick the products whose targets you want to update.", "error")
    res = fc.forecast(db, user.shop_id)
    changed = 0
    for i in res.items:
        if i.product.id in ids and i.needs_new_targets:
            p = db.get(Product, i.product.id)
            p.min_stock, p.target_stock = i.smart_min, i.smart_target
            changed += 1
    db.commit()
    back = "/forecast?" + "&".join(f"{k}={form.get(k)}" for k in ("category", "show") if form.get(k))
    return redirect(back, f"Smart targets applied to {changed} product{'s' if changed != 1 else ''}. "
                          f"The suggested order now uses them.")


@router.post("/demo-history", dependencies=[Depends(check_csrf)])
def history(user: User = Depends(shop_user), db: Session = Depends(get_db)):
    n = fc.demo_history(db, user.shop_id)
    if n == -1:
        return redirect("/forecast", "Demo sales history is already loaded.", "error")
    if n == 0:
        return redirect("/forecast", "Add products first (or load sample data from the dashboard).", "error")
    return redirect("/forecast", f"Loaded 12 weeks of demo sales history ({n} trading days). Current stock wasn't changed.")
