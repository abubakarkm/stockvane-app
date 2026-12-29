from fastapi import APIRouter, BackgroundTasks, Depends, Form, Request
from fastapi.responses import FileResponse, Response
from pathlib import Path
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import StockMovement, User
from ..services import shop_products, summary
from ..web import check_csrf, read_session, redirect, render, shop_user

router = APIRouter()
STATIC = Path(__file__).resolve().parent.parent / "static"


@router.get("/")
def home(request: Request):
    return redirect("/dashboard" if read_session(request).get("uid") else "/login")


@router.get("/dashboard")
def dashboard(request: Request, background: BackgroundTasks, user: User = Depends(shop_user),
              db: Session = Depends(get_db)):
    prods = shop_products(db, user.shop_id)
    s = summary(db, user.shop_id, prods)
    out = [p for p in prods if p.status == "out"]
    low = sorted([p for p in prods if p.status == "low"], key=lambda p: p.stock - p.min_stock)
    recent = list(db.scalars(select(StockMovement).where(StockMovement.shop_id == user.shop_id)
                             .order_by(StockMovement.created_at.desc(), StockMovement.id.desc()).limit(8)))
    from .. import orders as osvc
    from ..models import PurchaseOrder
    open_pos = list(db.scalars(select(PurchaseOrder).where(PurchaseOrder.shop_id == user.shop_id,
                                                         PurchaseOrder.status.in_(("sent", "partial")))
                               .order_by(PurchaseOrder.expected_date)))
    drafts = db.scalars(select(PurchaseOrder).where(PurchaseOrder.shop_id == user.shop_id,
                                                  PurchaseOrder.status == "draft")).all()
    n_suggest = len(osvc.suggestions(db, user.shop_id))
    from .. import connectors as cx
    from .. import sales as ssvc
    week_lines = ssvc.sales_lines(db, user.shop_id, "7d")
    start_today = ssvc.period_start("today")
    today_lines = [l for l in week_lines if ssvc._aware_dt(l.sale.sold_at) >= start_today]
    background.add_task(cx.sync_in_background, user.shop_id)
    from ..models import Connection
    conns = db.scalars(select(Connection).where(Connection.shop_id == user.shop_id, Connection.active.is_(True))).all()
    return render(request, "dashboard.html", user=user, nav="dashboard", s=s, out=out[:10], low=low[:10],
                  recent=recent, empty=not prods, open_pos=open_pos, n_drafts=len(drafts), n_suggest=n_suggest,
                  units_today=sum(l.qty for l in today_lines), units_week=sum(l.qty for l in week_lines),
                  conns=conns, n_unmatched=len(ssvc.unmatched_items(db, user.shop_id)))


@router.get("/settings")
def settings_page(request: Request, user: User = Depends(shop_user)):
    return render(request, "settings.html", user=user, nav="settings")


@router.post("/settings", dependencies=[Depends(check_csrf)])
def settings_save(shop_name: str = Form(...), name: str = Form(""), user: User = Depends(shop_user),
                  db: Session = Depends(get_db)):
    user = db.merge(user)
    if shop_name.strip():
        user.shop.name = shop_name.strip()[:120]
    user.name = name.strip()[:120]
    db.commit()
    return redirect("/settings", "Settings saved.")


@router.get("/manifest.webmanifest")
def manifest():
    return FileResponse(STATIC / "manifest.webmanifest", media_type="application/manifest+json")


@router.get("/sw.js")
def service_worker():
    # Served from the root so it can make the whole app installable.
    return FileResponse(STATIC / "sw.js", media_type="application/javascript",
                        headers={"Cache-Control": "no-cache"})


@router.get("/healthz")
def health():
    return Response("ok", media_type="text/plain")


@router.get("/healthz/db")
def health_db():
    """Speed check: database round trips from the server (no secrets shown)."""
    import time
    from sqlalchemy import text
    from ..db import engine
    times = []
    with engine.connect() as conn:
        for _ in range(5):
            t = time.perf_counter()
            conn.execute(text("select 1"))
            times.append(round((time.perf_counter() - t) * 1000, 1))
    host = engine.url.host or "sqlite"
    return {"db_host": host, "query_ms": times, "average_ms": round(sum(times) / len(times), 1)}
