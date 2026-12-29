"""Database tables. Every business table carries shop_id so each shop only sees its own data."""
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

from sqlalchemy import (Boolean, Date, DateTime, ForeignKey, Index, Integer, Numeric, String, Text,
                        UniqueConstraint)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def now() -> datetime:
    return datetime.now(timezone.utc)


def new_id() -> str:
    return str(uuid.uuid4())


class Shop(Base):
    __tablename__ = "shops"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(120))
    currency: Mapped[str] = mapped_column(String(3), default="EUR")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # Supabase auth user id
    email: Mapped[str] = mapped_column(String(255), unique=True)
    name: Mapped[str] = mapped_column(String(120), default="")
    shop_id: Mapped[str | None] = mapped_column(ForeignKey("shops.id"), nullable=True, index=True)
    role: Mapped[str] = mapped_column(String(20), default="owner")
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)  # local dev login only
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    shop: Mapped[Shop | None] = relationship(lazy="selectin")


class Supplier(Base):
    __tablename__ = "suppliers"
    __table_args__ = (UniqueConstraint("shop_id", "name", name="uq_supplier_name"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    shop_id: Mapped[str] = mapped_column(ForeignKey("shops.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    contact_name: Mapped[str] = mapped_column(String(120), default="")
    email: Mapped[str] = mapped_column(String(255), default="")
    phone: Mapped[str] = mapped_column(String(50), default="")
    lead_time_days: Mapped[int] = mapped_column(Integer, default=7)
    notes: Mapped[str] = mapped_column(Text, default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Product(Base):
    __tablename__ = "products"
    __table_args__ = (Index("ix_products_shop_barcode", "shop_id", "barcode"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    shop_id: Mapped[str] = mapped_column(ForeignKey("shops.id"), index=True)
    sku: Mapped[str] = mapped_column(String(64), default="")
    barcode: Mapped[str] = mapped_column(String(64), default="")
    name: Mapped[str] = mapped_column(String(200))
    category: Mapped[str] = mapped_column(String(80), default="Uncategorised")
    supplier_id: Mapped[int | None] = mapped_column(ForeignKey("suppliers.id"), nullable=True)
    cost_price: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("0"))
    sell_price: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("0"))
    stock: Mapped[int] = mapped_column(Integer, default=0)
    min_stock: Mapped[int] = mapped_column(Integer, default=1)      # reorder point
    target_stock: Mapped[int] = mapped_column(Integer, default=3)   # order up to this level
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)
    supplier: Mapped[Supplier | None] = relationship()  # few suppliers: identity map makes this cheap

    @property
    def status(self) -> str:
        if self.stock <= 0:
            return "out"
        if self.stock < self.min_stock:
            return "low"
        if self.target_stock and self.stock > self.target_stock * 2 + 2:
            return "over"
        return "ok"

    @property
    def order_qty(self) -> int:
        return max(0, self.target_stock - self.stock) if self.stock < self.min_stock else 0

    @property
    def stock_value(self) -> Decimal:
        return Decimal(max(self.stock, 0)) * (self.cost_price or Decimal("0"))


MOVEMENT_TYPES = {
    "count": "Stock count",
    "goods_in": "Goods in",
    "sale": "Sale",
    "damaged": "Damaged",
    "expired": "Expired",
    "return_supplier": "Returned to supplier",
    "customer_return": "Customer return",
    "adjustment": "Adjustment",
    "opening": "Opening stock",
}


class StockMovement(Base):
    __tablename__ = "stock_movements"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    shop_id: Mapped[str] = mapped_column(ForeignKey("shops.id"), index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    type: Mapped[str] = mapped_column(String(30))
    qty_change: Mapped[int] = mapped_column(Integer)
    stock_after: Mapped[int] = mapped_column(Integer)
    note: Mapped[str] = mapped_column(String(255), default="")
    user_email: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)
    product: Mapped[Product] = relationship(lazy="selectin")

    @property
    def type_label(self) -> str:
        return MOVEMENT_TYPES.get(self.type, self.type.title())


PO_STATUS = {
    "draft": "Draft",
    "sent": "Sent",
    "partial": "Part received",
    "received": "Received",
    "cancelled": "Cancelled",
}


class PurchaseOrder(Base):
    __tablename__ = "purchase_orders"
    __table_args__ = (UniqueConstraint("shop_id", "number", name="uq_po_number"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    shop_id: Mapped[str] = mapped_column(ForeignKey("shops.id"), index=True)
    number: Mapped[str] = mapped_column(String(20))
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"), index=True)
    status: Mapped[str] = mapped_column(String(20), default="draft", index=True)
    notes: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expected_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    supplier: Mapped[Supplier] = relationship(lazy="selectin")
    lines: Mapped[list["PurchaseOrderLine"]] = relationship(back_populates="po", cascade="all, delete-orphan",
                                                            order_by="PurchaseOrderLine.id", lazy="selectin")

    @property
    def status_label(self) -> str:
        return PO_STATUS.get(self.status, self.status)

    @property
    def is_open(self) -> bool:
        return self.status in ("sent", "partial")

    @property
    def units_ordered(self) -> int:
        return sum(l.qty_ordered for l in self.lines)

    @property
    def units_received(self) -> int:
        return sum(l.qty_received for l in self.lines)

    @property
    def total_cost(self) -> Decimal:
        return sum((l.line_cost for l in self.lines), Decimal("0"))


class PurchaseOrderLine(Base):
    __tablename__ = "purchase_order_lines"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    po_id: Mapped[int] = mapped_column(ForeignKey("purchase_orders.id", ondelete="CASCADE"), index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    qty_ordered: Mapped[int] = mapped_column(Integer, default=0)
    qty_received: Mapped[int] = mapped_column(Integer, default=0)
    unit_cost: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("0"))
    po: Mapped[PurchaseOrder] = relationship(back_populates="lines")
    product: Mapped[Product] = relationship(lazy="selectin")

    @property
    def outstanding(self) -> int:
        return max(0, self.qty_ordered - self.qty_received)

    @property
    def line_cost(self) -> Decimal:
        return Decimal(self.qty_ordered) * (self.unit_cost or Decimal("0"))


RECEIPT_METHODS = {"upload": "Uploaded file", "typed": "Typed in", "scan": "Scanned", "photo": "Photo (AI)"}


class GoodsReceipt(Base):
    __tablename__ = "goods_receipts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    shop_id: Mapped[str] = mapped_column(ForeignKey("shops.id"), index=True)
    po_id: Mapped[int | None] = mapped_column(ForeignKey("purchase_orders.id"), nullable=True, index=True)
    supplier_id: Mapped[int | None] = mapped_column(ForeignKey("suppliers.id"), nullable=True, index=True)
    reference: Mapped[str] = mapped_column(String(100), default="")
    method: Mapped[str] = mapped_column(String(20), default="typed")
    notes: Mapped[str] = mapped_column(Text, default="")
    user_email: Mapped[str] = mapped_column(String(255), default="")
    on_time: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)
    po: Mapped[PurchaseOrder | None] = relationship()
    supplier: Mapped[Supplier | None] = relationship(lazy="selectin")
    lines: Mapped[list["GoodsReceiptLine"]] = relationship(back_populates="receipt", cascade="all, delete-orphan",
                                                           order_by="GoodsReceiptLine.id", lazy="selectin")

    @property
    def method_label(self) -> str:
        return RECEIPT_METHODS.get(self.method, self.method)

    @property
    def units(self) -> int:
        return sum(l.qty_received for l in self.lines)

    @property
    def issues(self) -> int:
        return sum(l.outcome not in ("complete",) for l in self.lines)


LINE_OUTCOMES = {"complete": "Complete", "short": "Short", "missing": "Missing", "over": "Over",
                 "extra": "Not ordered"}


class GoodsReceiptLine(Base):
    __tablename__ = "goods_receipt_lines"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    receipt_id: Mapped[int] = mapped_column(ForeignKey("goods_receipts.id", ondelete="CASCADE"), index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    qty_expected: Mapped[int] = mapped_column(Integer, default=0)
    qty_received: Mapped[int] = mapped_column(Integer, default=0)
    outcome: Mapped[str] = mapped_column(String(20), default="complete")
    receipt: Mapped[GoodsReceipt] = relationship(back_populates="lines")
    product: Mapped[Product] = relationship(lazy="selectin")

    @property
    def outcome_label(self) -> str:
        return LINE_OUTCOMES.get(self.outcome, self.outcome)


SALE_SOURCES = {"csv": "File import", "eposnow": "Epos Now", "sumup": "SumUp", "demo": "Demo till", "manual": "Manual"}


class Sale(Base):
    __tablename__ = "sales"
    __table_args__ = (UniqueConstraint("shop_id", "source", "external_id", name="uq_sale_external"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    shop_id: Mapped[str] = mapped_column(ForeignKey("shops.id"), index=True)
    source: Mapped[str] = mapped_column(String(20), index=True)
    external_id: Mapped[str] = mapped_column(String(120))
    sold_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)
    total: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=Decimal("0"))
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    lines: Mapped[list["SaleLine"]] = relationship(back_populates="sale", cascade="all, delete-orphan", lazy="selectin")

    @property
    def source_label(self) -> str:
        return SALE_SOURCES.get(self.source, self.source)


class SaleLine(Base):
    __tablename__ = "sale_lines"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    sale_id: Mapped[int] = mapped_column(ForeignKey("sales.id", ondelete="CASCADE"), index=True)
    shop_id: Mapped[str] = mapped_column(ForeignKey("shops.id"), index=True)
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"), nullable=True, index=True)
    external_key: Mapped[str] = mapped_column(String(250), default="")
    name: Mapped[str] = mapped_column(String(250), default="")
    qty: Mapped[int] = mapped_column(Integer, default=0)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=Decimal("0"))
    sale: Mapped[Sale] = relationship(back_populates="lines", lazy="selectin")
    product: Mapped[Product | None] = relationship(lazy="selectin")


class ProductLink(Base):
    """Remembers which Stockvane product an item from a till or file refers to."""
    __tablename__ = "product_links"
    __table_args__ = (UniqueConstraint("shop_id", "source", "external_key", name="uq_product_link"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    shop_id: Mapped[str] = mapped_column(ForeignKey("shops.id"), index=True)
    source: Mapped[str] = mapped_column(String(20))
    external_key: Mapped[str] = mapped_column(String(250))
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"), nullable=True)  # None = ignore
    product: Mapped[Product | None] = relationship(lazy="selectin")


class Connection(Base):
    __tablename__ = "connections"
    __table_args__ = (UniqueConstraint("shop_id", "provider", name="uq_connection"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    shop_id: Mapped[str] = mapped_column(ForeignKey("shops.id"), index=True)
    provider: Mapped[str] = mapped_column(String(20))
    secret: Mapped[str] = mapped_column(Text, default="")          # encrypted JSON of credentials
    hook_token: Mapped[str] = mapped_column(String(64), default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    sync_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_status: Mapped[str] = mapped_column(String(20), default="")
    last_message: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

    @property
    def label(self) -> str:
        return SALE_SOURCES.get(self.provider, self.provider)


class ImportBatch(Base):
    __tablename__ = "import_batches"
    __table_args__ = (UniqueConstraint("shop_id", "checksum", name="uq_import_checksum"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    shop_id: Mapped[str] = mapped_column(ForeignKey("shops.id"), index=True)
    checksum: Mapped[str] = mapped_column(String(64))
    filename: Mapped[str] = mapped_column(String(255), default="")
    rows: Mapped[int] = mapped_column(Integer, default=0)
    units: Mapped[int] = mapped_column(Integer, default=0)
    user_email: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
