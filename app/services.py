"""Business logic shared by the pages: stock movements, imports and sample data."""
import csv
import io
import re
from decimal import Decimal
from pathlib import Path

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from .models import Product, Shop, StockMovement, Supplier, User
from .web import to_decimal, to_int


# ---------------------------------------------------------------- stock

def move_stock(db: Session, user: User, product: Product, change: int, kind: str, note: str = "") -> StockMovement | None:
    """Change a product's stock and record why in the stock ledger."""
    if change == 0:
        return None
    product.stock = (product.stock or 0) + change
    mv = StockMovement(shop_id=user.shop_id, product_id=product.id, type=kind, qty_change=change,
                       stock_after=product.stock, note=note[:255], user_email=user.email)
    db.add(mv)
    return mv


def set_counted(db: Session, user: User, product: Product, counted: int, note: str = "") -> int:
    """Record a shelf count. Returns the difference between system stock and the count."""
    diff = counted - (product.stock or 0)
    move_stock(db, user, product, diff, "count", note or "Stock count")
    return diff


# ---------------------------------------------------------------- queries

def shop_products(db: Session, shop_id: str, q: str = "", category: str = "", status: str = "",
                  supplier_id: int | None = None) -> list[Product]:
    stmt = select(Product).where(Product.shop_id == shop_id, Product.active.is_(True))
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(Product.name.ilike(like), Product.barcode == q.strip(),
                              Product.sku.ilike(like), Product.barcode.ilike(like)))
    if category:
        stmt = stmt.where(Product.category == category)
    if supplier_id:
        stmt = stmt.where(Product.supplier_id == supplier_id)
    rows = list(db.scalars(stmt.order_by(Product.category, Product.name)))
    if status:
        rows = [p for p in rows if p.status == status]
    return rows


def categories(db: Session, shop_id: str) -> list[str]:
    stmt = (select(Product.category).where(Product.shop_id == shop_id, Product.active.is_(True))
            .distinct().order_by(Product.category))
    return [c for c in db.scalars(stmt) if c]


def suppliers(db: Session, shop_id: str) -> list[Supplier]:
    return list(db.scalars(select(Supplier).where(Supplier.shop_id == shop_id, Supplier.active.is_(True))
                           .order_by(Supplier.name)))


def find_by_code(db: Session, shop_id: str, code: str) -> Product | None:
    code = code.strip()
    if not code:
        return None
    stmt = select(Product).where(Product.shop_id == shop_id, Product.active.is_(True),
                                 or_(Product.barcode == code, Product.sku == code))
    return db.scalars(stmt).first()


def summary(db: Session, shop_id: str, prods: list | None = None) -> dict:
    prods = shop_products(db, shop_id) if prods is None else prods
    return {
        "products": len(prods),
        "out": sum(p.status == "out" for p in prods),
        "low": sum(p.status == "low" for p in prods),
        "over": sum(p.status == "over" for p in prods),
        "units": sum(max(p.stock, 0) for p in prods),
        "value": sum((p.stock_value for p in prods), Decimal("0")),
        "to_order": sum(p.order_qty for p in prods),
        "suppliers": db.scalar(select(func.count()).select_from(Supplier)
                               .where(Supplier.shop_id == shop_id, Supplier.active.is_(True))) or 0,
    }


# ---------------------------------------------------------------- imports

SYNONYMS = {
    "name": ["name", "product", "product name", "item", "item name", "description", "title",
             "product description", "item description"],
    "sku": ["sku", "code", "product code", "item code", "ref", "reference", "plu", "item no", "item number",
            "article", "article no", "part no", "part number", "stock code"],
    "barcode": ["barcode", "ean", "upc", "gtin", "bar code", "ean13"],
    "category": ["category", "department", "group", "type", "product category"],
    "supplier": ["supplier", "vendor", "brand supplier", "supplier name"],
    "cost_price": ["cost", "cost price", "unit cost", "buy price", "cost price ex vat", "purchase price"],
    "sell_price": ["price", "sell price", "sale price", "retail price", "rrp", "selling price"],
    "stock": ["stock", "qty", "quantity", "on hand", "stock on hand", "current stock", "in stock",
              "qty delivered", "delivered", "quantity delivered", "qty shipped", "shipped", "qty despatched",
              "despatched", "dispatched", "qty dispatched", "units", "received", "qty received",
              "sold", "qty sold", "quantity sold", "units sold", "items sold", "sales qty", "no sold"],
    "date": ["date", "sale date", "transaction date", "day", "date sold", "datetime", "time"],
    "amount": ["amount", "total", "sales", "net sales", "gross sales", "revenue", "sales value", "value",
               "line total", "total sales"],
    "txn": ["receipt", "receipt no", "receipt number", "transaction", "transaction id", "transaction no",
            "order", "order id", "sale id"],
    "min_stock": ["min", "min stock", "minimum", "reorder point", "reorder level", "min level"],
    "target_stock": ["target", "target stock", "max", "max stock", "par", "par level", "order up to"],
}


def _norm(h: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", str(h).lower().replace("_", " ")).strip()


def read_table(filename: str, data: bytes) -> list[dict]:
    """Read a CSV or Excel file into a list of rows with our standard column names."""
    name = filename.lower()
    if name.endswith((".xlsx", ".xlsm")):
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        ws = wb.active
        rows = [list(r) for r in ws.iter_rows(values_only=True)]
        rows = [r for r in rows if any(c not in (None, "") for c in r)]
        if not rows:
            return []
        header, body = [str(c or "") for c in rows[0]], rows[1:]
    else:
        text = data.decode("utf-8-sig", errors="replace")
        try:
            dialect = csv.Sniffer().sniff(text[:2048], delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        reader = list(csv.reader(io.StringIO(text), dialect))
        reader = [r for r in reader if any(c.strip() for c in r)]
        if not reader:
            return []
        header, body = reader[0], reader[1:]
    mapping = {}
    for i, h in enumerate(header):
        n = _norm(h)
        for std, words in SYNONYMS.items():
            if n in words and std not in mapping.values():
                mapping[i] = std
                break
    out = []
    for r in body:
        row = {std: ("" if r[i] is None else str(r[i]).strip()) for i, std in mapping.items() if i < len(r)}
        if row.get("name") or row.get("barcode") or row.get("sku"):
            out.append(row)
    return out


def import_products(db: Session, user: User, rows: list[dict], update_stock: bool = True) -> dict:
    """Add new products and update existing ones (matched by barcode, then SKU, then exact name)."""
    shop_id = user.shop_id
    existing = shop_products(db, shop_id)
    by_bar = {p.barcode: p for p in existing if p.barcode}
    by_sku = {p.sku.lower(): p for p in existing if p.sku}
    by_name = {p.name.lower(): p for p in existing}
    sup_cache = {s.name.lower(): s for s in suppliers(db, shop_id)}
    added = updated = skipped = 0
    for row in rows:
        name = row.get("name", "").strip()
        p = (by_bar.get(row.get("barcode", "")) if row.get("barcode") else None) \
            or (by_sku.get(row.get("sku", "").lower()) if row.get("sku") else None) \
            or by_name.get(name.lower())
        if p is None and not name:
            skipped += 1
            continue
        sup = None
        if row.get("supplier"):
            key = row["supplier"].lower()
            sup = sup_cache.get(key)
            if sup is None:
                sup = Supplier(shop_id=shop_id, name=row["supplier"][:120])
                db.add(sup)
                db.flush()
                sup_cache[key] = sup
        if p is None:
            p = Product(shop_id=shop_id, name=name[:200], stock=0)
            db.add(p)
            added += 1
        else:
            updated += 1
        if name:
            p.name = name[:200]
        for f in ("sku", "barcode"):
            if row.get(f):
                setattr(p, f, row[f][:64])
        if row.get("category"):
            p.category = row["category"][:80]
        if sup:
            p.supplier_id = sup.id
        for f in ("cost_price", "sell_price"):
            if row.get(f):
                setattr(p, f, to_decimal(row[f]))
        for f in ("min_stock", "target_stock"):
            if row.get(f):
                setattr(p, f, max(0, to_int(row[f])))
        db.flush()
        by_bar[p.barcode] = p
        by_name[p.name.lower()] = p
        if p.sku:
            by_sku[p.sku.lower()] = p
        if update_stock and row.get("stock") not in (None, ""):
            new = to_int(row["stock"])
            move_stock(db, user, p, new - (p.stock or 0), "opening" if p.stock == 0 else "count", "Imported stock level")
    db.commit()
    return {"added": added, "updated": updated, "skipped": skipped}


PRODUCT_TEMPLATE = ("name,sku,barcode,category,supplier,cost_price,sell_price,stock,min_stock,target_stock\n"
                    "Example Liquid Strawberry 10ml,SKU001,5012345678900,E-liquid,Example Wholesale,2.10,5.00,6,2,4\n")


def load_sample_data(db: Session, user: User) -> dict:
    path = Path(__file__).parent / "sample_products.csv"
    rows = read_table(path.name, path.read_bytes())
    emails = {"Greenline Wholesale": "orders@greenline.example", "Northpoint Distribution": "sales@northpoint.example",
              "Harbour Vape Supplies": "trade@harbourvape.example", "Atlantic Device Distributors": "trade@atlanticdevices.example"}
    leads = {"Greenline Wholesale": 3, "Northpoint Distribution": 5, "Harbour Vape Supplies": 4, "Atlantic Device Distributors": 7}
    for name, email in emails.items():
        if not db.scalars(select(Supplier).where(Supplier.shop_id == user.shop_id, Supplier.name == name)).first():
            db.add(Supplier(shop_id=user.shop_id, name=name, email=email, lead_time_days=leads[name],
                            notes="Sample supplier (fictional)"))
    db.flush()
    return import_products(db, user, rows)


def create_shop(db: Session, user: User, shop_name: str) -> Shop:
    shop = Shop(name=shop_name.strip()[:120] or "My shop")
    db.add(shop)
    db.flush()
    user.shop_id = shop.id
    db.commit()
    return shop
