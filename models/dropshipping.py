"""Dropshipping ORM models for suppliers, listings, fulfillment, analytics, and AI logs."""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from models.base import Base, TimestampMixin


class Supplier(TimestampMixin, Base):
    """External supplier platform (e.g. Meesho) integrated via a SupplierAdapter."""

    __tablename__ = "suppliers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    adapter_type: Mapped[str] = mapped_column(String(64), nullable=False, default="csv")
    base_url: Mapped[str | None] = mapped_column(String(500))
    avg_delivery_days: Mapped[int | None] = mapped_column(Integer)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    listings: Mapped[list["Listing"]] = relationship(back_populates="supplier")
    price_history: Mapped[list["SupplierPriceHistory"]] = relationship(
        back_populates="supplier",
        cascade="all, delete-orphan",
    )
    supplier_orders: Mapped[list["SupplierOrder"]] = relationship(
        back_populates="supplier"
    )


class Listing(TimestampMixin, Base):
    """Product listed on the user's own storefront, mapped back to a supplier."""

    __tablename__ = "listings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    product_id: Mapped[int] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    supplier_id: Mapped[int | None] = mapped_column(
        ForeignKey("suppliers.id", ondelete="SET NULL"),
        index=True,
    )
    supplier_sku: Mapped[str | None] = mapped_column(String(100), index=True)
    storefront_slug: Mapped[str | None] = mapped_column(
        String(255), unique=True, index=True
    )
    storefront_url: Mapped[str | None] = mapped_column(String(500))
    listed_price_inr: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="draft", index=True
    )
    is_price_alert_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    last_price_alert_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    supplier: Mapped["Supplier | None"] = relationship(back_populates="listings")


class SupplierPriceHistory(Base):
    """Historical snapshots of supplier prices, stock status, and delivery estimates."""

    __tablename__ = "supplier_price_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    supplier_id: Mapped[int] = mapped_column(
        ForeignKey("suppliers.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    product_id: Mapped[int] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    supplier_sku: Mapped[str | None] = mapped_column(String(100), index=True)
    supplier_price_inr: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    previous_price_inr: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    price_change_pct: Mapped[float | None] = mapped_column(Float)
    stock_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="unknown"
    )
    estimated_delivery_days: Mapped[int | None] = mapped_column(Integer)
    alert_triggered: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    source: Mapped[str] = mapped_column(String(64), nullable=False, default="csv_adapter")
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        index=True,
    )

    supplier: Mapped["Supplier"] = relationship(back_populates="price_history")


class OrderItem(Base):
    """Individual line item inside a storefront customer order."""

    __tablename__ = "order_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    product_id: Mapped[int] = mapped_column(
        ForeignKey("products.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    listing_id: Mapped[int | None] = mapped_column(
        ForeignKey("listings.id", ondelete="SET NULL"),
        index=True,
    )
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    unit_price_inr: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    supplier_cost_inr: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    line_total_inr: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    line_margin_inr: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class SupplierOrder(TimestampMixin, Base):
    """Order placed by the store owner on the supplier platform (e.g. Meesho)."""

    __tablename__ = "supplier_orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    supplier_id: Mapped[int] = mapped_column(
        ForeignKey("suppliers.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    external_order_id: Mapped[str | None] = mapped_column(
        String(128), unique=True, index=True
    )
    supplier_cost_inr: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    shipping_cost_inr: Mapped[Decimal] = mapped_column(
        Numeric(10, 2), nullable=False, default=Decimal("0.00")
    )
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="pending_placement", index=True
    )
    customer_shipping_address: Mapped[str] = mapped_column(Text, nullable=False)
    placed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    supplier: Mapped["Supplier"] = relationship(back_populates="supplier_orders")


class Shipment(TimestampMixin, Base):
    """Fulfillment tracking record for a storefront/supplier order."""

    __tablename__ = "shipments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    supplier_order_id: Mapped[int | None] = mapped_column(
        ForeignKey("supplier_orders.id", ondelete="SET NULL"),
        index=True,
    )
    carrier: Mapped[str | None] = mapped_column(String(100))
    tracking_number: Mapped[str | None] = mapped_column(
        String(128), unique=True, index=True
    )
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="pending", index=True
    )
    estimated_delivery_date: Mapped[date | None] = mapped_column(Date)
    shipped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ReturnRecord(TimestampMixin, Base):
    """Customer return, RTO, or damaged-item claim linked to an order."""

    __tablename__ = "returns"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    supplier_order_id: Mapped[int | None] = mapped_column(
        ForeignKey("supplier_orders.id", ondelete="SET NULL"),
        index=True,
    )
    return_type: Mapped[str] = mapped_column(
        String(32), nullable=False, default="customer_return"
    )
    reason: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="requested", index=True
    )
    refund_amount_inr: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0.00")
    )
    reverse_shipping_cost_inr: Mapped[Decimal] = mapped_column(
        Numeric(10, 2), nullable=False, default=Decimal("0.00")
    )
    loss_bearer: Mapped[str] = mapped_column(
        String(32), nullable=False, default="seller"
    )
    seller_loss_share_pct: Mapped[float] = mapped_column(
        Float, nullable=False, default=100.0
    )
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class BehaviorEvent(Base):
    """Storefront shopper analytics event (views, add-to-cart, checkout, purchase)."""

    __tablename__ = "behavior_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str | None] = mapped_column(String(128), index=True)
    customer_id: Mapped[int | None] = mapped_column(
        ForeignKey("customers.id", ondelete="SET NULL"),
        index=True,
    )
    product_id: Mapped[int | None] = mapped_column(
        ForeignKey("products.id", ondelete="SET NULL"),
        index=True,
    )
    listing_id: Mapped[int | None] = mapped_column(
        ForeignKey("listings.id", ondelete="SET NULL"),
        index=True,
    )
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    channel: Mapped[str | None] = mapped_column(String(50), index=True)
    utm_source: Mapped[str | None] = mapped_column(String(100))
    utm_campaign: Mapped[str | None] = mapped_column(String(150))
    metadata_json: Mapped[str | None] = mapped_column(Text)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        index=True,
    )


class AIDecisionLog(Base):
    """Audit trail of automated recommendations, scores, content generations, and alerts."""

    __tablename__ = "ai_decision_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    module: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    decision_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    entity_type: Mapped[str | None] = mapped_column(String(64))
    entity_id: Mapped[int | None] = mapped_column(Integer, index=True)
    model_name: Mapped[str | None] = mapped_column(String(100))
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    input_json: Mapped[str | None] = mapped_column(Text)
    output_json: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        index=True,
    )
