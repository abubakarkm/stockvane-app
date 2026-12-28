from fastapi import APIRouter, Depends, Form, Request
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
def dashboard(request: Request, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    prods = shop_products(db, user.shop_id)
    s = summary(db, user.shop_id)
    out = [p for p in prods if p.status == "out"]
    low = sorted([p for p in prods if p.status == "low"], key=lambda p: p.stock - p.min_stock)
    recent = list(db.scalars(select(StockMovement).where(StockMovement.shop_id == user.shop_id)
                             .order_by(StockMovement.created_at.desc(), StockMovement.id.desc()).limit(8)))
    return render(request, "dashboard.html", user=user, nav="dashboard", s=s, out=out[:10], low=low[:10],
                  recent=recent, empty=not prods)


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
