from collections import defaultdict
from datetime import date, datetime, time, timezone
from decimal import Decimal
from urllib.parse import urlencode

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse, Response
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import connectors as cx
from .. import sales as svc
from ..config import settings
from ..db import get_db
from ..models import SALE_SOURCES, Connection, ImportBatch, Product, User
from ..services import read_table, shop_products
from ..web import check_csrf, redirect, render, shop_user, to_int

router = APIRouter()
_payload = URLSafeTimedSerializer(settings.secret_key, salt="stockvane-sales-import")
PERIODS = {"today": "Today", "7d": "Last 7 days", "30d": "Last 30 days", "90d": "Last 3 months", "365d": "Last year"}


# ------------------------------------------------------------------ sales overview

@router.get("/sales")
def sales_page(request: Request, background: BackgroundTasks, period: str = "7d", source: str = "", q: str = "",
               user: User = Depends(shop_user), db: Session = Depends(get_db)):
    period = period if period in PERIODS else "7d"
    lines = svc.sales_lines(db, user.shop_id, period, source, q)
    sales = {l.sale_id: l.sale for l in lines}
    top: dict = defaultdict(lambda: {"qty": 0, "amount": Decimal("0"), "product": None, "name": ""})
    by_day: dict = defaultdict(int)
    items_per_sale: dict = defaultdict(int)
    for l in lines:
        items_per_sale[l.sale_id] += l.qty
        key = l.product_id or f"x{l.external_key}"
        t = top[key]
        t["qty"] += l.qty
        t["amount"] += l.amount or 0
        t["product"] = l.product
        t["name"] = l.product.name if l.product else l.name
        by_day[l.sale.sold_at.date().isoformat()] += l.qty
    top_rows = sorted(top.values(), key=lambda x: -x["qty"])[:15]
    params = {k: v for k, v in (("period", period), ("source", source), ("q", q)) if v}
    unmatched = svc.unmatched_items(db, user.shop_id)
    background.add_task(cx.sync_in_background, user.shop_id)
    days = sorted(by_day.items())
    peak = max(by_day.values()) if by_day else 0
    return render(request, "sales/list.html", user=user, nav="sales", period=period, periods=PERIODS, source=source,
                  q=q, sources=SALE_SOURCES, n_sales=len(sales), units=sum(l.qty for l in lines),
                  revenue=sum((l.amount or 0 for l in lines), Decimal("0")), top=top_rows,
                  recent=sorted(sales.values(), key=lambda s: s.sold_at, reverse=True)[:25], days=days, peak=peak,
                  items_per_sale=items_per_sale, unmatched=len(unmatched), export_url="/sales/export.csv?" + urlencode(params), filtered=bool(source or q))


@router.get("/sales/export.csv")
def sales_export(period: str = "7d", source: str = "", q: str = "", user: User = Depends(shop_user),
                 db: Session = Depends(get_db)):
    lines = svc.sales_lines(db, user.shop_id, period if period in PERIODS else "7d", source, q)
    parts = ["stockvane-sales", PERIODS.get(period, "7d").lower().replace(" ", "-")]
    if source:
        parts.append(source)
    name = "-".join(parts) + f"-{date.today().isoformat()}.csv"
    return Response(svc.sales_csv(lines), media_type="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={name}"})


# ------------------------------------------------------------------ file import

@router.get("/sales/import")
def import_page(request: Request, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    batches = list(db.scalars(select(ImportBatch).where(ImportBatch.shop_id == user.shop_id)
                              .order_by(ImportBatch.created_at.desc()).limit(10)))
    return render(request, "sales/import.html", user=user, nav="sales", batches=batches)


@router.get("/sales/import/template.csv")
def import_template(user: User = Depends(shop_user)):
    body = "date,barcode,product,qty sold,total\n2026-12-21,5012345678900,Example Liquid Strawberry 10ml,3,15.00\n"
    return Response(body, media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=stockvane-sales-template.csv"})


@router.post("/sales/import", dependencies=[Depends(check_csrf)])
async def import_preview(request: Request, file: UploadFile = File(...), user: User = Depends(shop_user),
                         db: Session = Depends(get_db)):
    data = await file.read()
    if len(data) > 10 * 1024 * 1024:
        return redirect("/sales/import", "File is too large (max 10 MB).", "error")
    digest = svc.checksum(data)
    dup = db.scalars(select(ImportBatch).where(ImportBatch.shop_id == user.shop_id, ImportBatch.checksum == digest)).first()
    if dup:
        return redirect("/sales/import", f"This exact file was already imported on {dup.created_at:%d %b %Y} "
                                          f"({dup.units} units). Importing it again would reduce stock twice.", "error")
    try:
        rows = read_table(file.filename or "sales.csv", data)
    except Exception:
        rows = []
    matcher = svc.Matcher(db, user.shop_id, "csv")
    prep = svc.prepare_file_rows(rows, matcher)
    if not prep["preview"]:
        return redirect("/sales/import", "Couldn't find any sales in that file. It needs a product (name, barcode "
                                         "or SKU) column and a quantity sold column.", "error")
    for ln in prep["preview"]:
        ln["product_id"] = ln.pop("product").id if ln.get("product") else None
    token = _payload.dumps({"days": prep["days"], "checksum": digest, "filename": file.filename or "",
                            "rows": len(rows)})
    preview = sorted(prep["preview"], key=lambda x: (x["product_id"] is not None, -x["qty"]))
    by_id = {p.id: p for p in shop_products(db, user.shop_id)}
    return render(request, "sales/preview.html", user=user, nav="sales", preview=preview, by_id=by_id,
                  products=list(by_id.values()), token=token, n_days=len(prep["days"]),
                  first=min(prep["days"]), last=max(prep["days"]), filename=file.filename)


@router.post("/sales/import/confirm", dependencies=[Depends(check_csrf)])
async def import_confirm(request: Request, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    form = await request.form()
    try:
        data = _payload.loads(form.get("token", ""), max_age=3600)
    except BadSignature:
        return redirect("/sales/import", "That preview expired. Please upload the file again.", "error")
    if db.scalars(select(ImportBatch).where(ImportBatch.shop_id == user.shop_id,
                                            ImportBatch.checksum == data["checksum"])).first():
        return redirect("/sales", "This file was already imported.", "error")
    mapping = {}
    i = 0
    while f"key_{i}" in form:
        choice = form.get(f"map_{i}", "")
        if choice != "":
            mapping[form.get(f"key_{i}")] = to_int(choice) or None  # "0" means ignore
        i += 1
    batch = ImportBatch(shop_id=user.shop_id, checksum=data["checksum"], filename=data["filename"][:255],
                        rows=data["rows"], user_email=user.email)
    db.add(batch)
    db.flush()
    matcher = svc.Matcher(db, user.shop_id, "csv")
    res = svc.import_file(db, user.shop_id, batch.id, data["days"], mapping, matcher, user.email)
    batch.units = res["units"]
    db.commit()
    msg = f"Imported {res['units']} units sold. Stock reduced for {res['matched']} units."
    if res["units"] - res["matched"]:
        msg += f" {res['units'] - res['matched']} units need matching to products."
    return redirect("/sales", msg)


# ------------------------------------------------------------------ unmatched items

@router.get("/sales/unmatched")
def unmatched_page(request: Request, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    return render(request, "sales/unmatched.html", user=user, nav="sales", items=svc.unmatched_items(db, user.shop_id),
                  products=shop_products(db, user.shop_id), sources=SALE_SOURCES)


@router.post("/sales/unmatched", dependencies=[Depends(check_csrf)])
def unmatched_link(source: str = Form(...), key: str = Form(...), product_id: str = Form(""),
                   user: User = Depends(shop_user), db: Session = Depends(get_db)):
    if product_id == "":
        return redirect("/sales/unmatched", "Choose a product, or 'Not a stock item' to ignore it.", "error")
    product = None
    if to_int(product_id):
        product = db.get(Product, to_int(product_id))
        if not product or product.shop_id != user.shop_id:
            return redirect("/sales/unmatched", "Product not found.", "error")
    applied = svc.link_item(db, user.shop_id, source, key, product, user.email)
    if product:
        return redirect("/sales/unmatched", f"Linked to {product.name}. Stock reduced by {applied} for earlier sales; "
                                            f"future sales match automatically.")
    return redirect("/sales/unmatched", "Marked as not a stock item. It will be ignored from now on.")


# ------------------------------------------------------------------ connections

def _conn(db: Session, user: User, provider: str) -> Connection | None:
    return db.scalars(select(Connection).where(Connection.shop_id == user.shop_id,
                                               Connection.provider == provider)).first()


@router.get("/connections")
def connections_page(request: Request, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    conns = {c.provider: c for c in db.scalars(select(Connection).where(Connection.shop_id == user.shop_id))}
    base = settings.site_url or str(request.base_url).rstrip("/")
    return render(request, "sales/connections.html", user=user, nav="connections", conns=conns, base=base,
                  n_unmatched=len(svc.unmatched_items(db, user.shop_id)))


@router.post("/connections/{provider}", dependencies=[Depends(check_csrf)])
async def connect(request: Request, provider: str, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    if provider not in cx.PROVIDERS:
        return redirect("/connections", "Unknown connection.", "error")
    form = await request.form()
    if provider == "eposnow":
        creds = {"api_key": str(form.get("api_key", "")).strip(), "api_secret": str(form.get("api_secret", "")).strip()}
        if not creds["api_key"] or not creds["api_secret"]:
            return redirect("/connections", "Enter both the Epos Now API key and API secret.", "error")
    else:
        creds = {"api_key": str(form.get("api_key", "")).strip(), "merchant_code": str(form.get("merchant_code", "")).strip()}
        if not creds["api_key"] or not creds["merchant_code"]:
            return redirect("/connections", "Enter both the SumUp API key and merchant code.", "error")
    try:
        message = cx.PROVIDERS[provider](creds).test()
    except cx.ConnectorError as e:
        return redirect("/connections", f"Couldn't connect: {e}", "error")
    conn = _conn(db, user, provider) or Connection(shop_id=user.shop_id, provider=provider, hook_token=cx.new_hook_token())
    conn.secret = cx.seal(creds)
    conn.active = True
    start = form.get("start", "now")
    now = datetime.now(timezone.utc)
    if not conn.id or form.get("start"):
        conn.sync_from = datetime.combine(date.today(), time.min, tzinfo=timezone.utc) if start == "today" else now
        conn.last_sync_at = None
    conn.last_status, conn.last_message = "ok", message
    db.add(conn)
    db.commit()
    return redirect("/connections", f"{message} New sales will reduce stock automatically.")


@router.post("/connections/{provider}/sync", dependencies=[Depends(check_csrf)])
def sync_now(provider: str, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    conn = _conn(db, user, provider)
    if not conn or not conn.active:
        return redirect("/connections", "Not connected.", "error")
    res = cx.sync(db, conn)
    if res.get("error"):
        return redirect("/connections", f"Sync failed: {res['error']}", "error")
    return redirect("/connections", f"{conn.label}: {conn.last_message}.")


@router.post("/connections/{provider}/disconnect", dependencies=[Depends(check_csrf)])
def disconnect(provider: str, user: User = Depends(shop_user), db: Session = Depends(get_db)):
    conn = _conn(db, user, provider)
    if conn:
        conn.active = False
        conn.secret = ""
        db.commit()
    return redirect("/connections", "Disconnected. Past sales are kept; the saved credentials were deleted.")


@router.post("/connections/demo/simulate", dependencies=[Depends(check_csrf)])
def simulate(user: User = Depends(shop_user), db: Session = Depends(get_db)):
    n = svc.demo_sales(db, user.shop_id, n=20)
    if not n:
        return redirect("/connections", "No products in stock to sell. Load sample data or add stock first.", "error")
    return redirect("/sales?period=today&source=demo", f"Demo till rang up {n} sales. Stock has gone down to match.")


@router.post("/hooks/{provider}/{token}")
def hook(provider: str, token: str, background: BackgroundTasks, db: Session = Depends(get_db)):
    """Optional: a till can call this when something changes; Stockvane then fetches new sales."""
    conn = db.scalars(select(Connection).where(Connection.provider == provider, Connection.hook_token == token,
                                               Connection.active.is_(True))).first()
    if conn:
        background.add_task(cx.sync_in_background, conn.shop_id)
    return JSONResponse({"ok": True})
