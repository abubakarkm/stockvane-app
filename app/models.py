"""Database tables. Every business table carries shop_id so each shop only sees its own data."""
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import (Boolean, DateTime, ForeignKey, Index, Integer, Numeric, String, Text,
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
    shop: Mapped[Shop | None] = relationship()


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
    supplier: Mapped[Supplier | None] = relationship()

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
    product: Mapped[Product] = relationship()

    @property
    def type_label(self) -> str:
        return MOVEMENT_TYPES.get(self.type, self.type.title())
