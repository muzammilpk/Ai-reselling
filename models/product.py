"""Product catalog and performance metric ORM models."""

from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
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

if TYPE_CHECKING:
    from models.content import ContentPost
    from models.marketing import AdCampaign
    from models.order import Order


class Product(TimestampMixin, Base):
    """Resellable product sourced from Meesho."""

    __tablename__ = "products"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sku: Mapped[str | None] = mapped_column(String(64), unique=True, index=True)
    meesho_product_id: Mapped[str | None] = mapped_column(String(100), unique=True, index=True)
    meesho_url: Mapped[str | None] = mapped_column(String(500))
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    category: Mapped[str | None] = mapped_column(String(100), index=True)
    supplier_name: Mapped[str | None] = mapped_column(String(150))
    image_url: Mapped[str | None] = mapped_column(String(500))
    return_policy: Mapped[str | None] = mapped_column(String(255))
    cost_price_inr: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    selling_price_inr: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    margin_inr: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    margin_percent: Mapped[float | None] = mapped_column(Float)
    shipping_cost_inr: Mapped[Decimal] = mapped_column(
        Numeric(10, 2), nullable=False, default=Decimal("0.00")
    )
    stock_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="unknown"
    )
    estimated_delivery_days: Mapped[int | None] = mapped_column(Integer)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    metrics: Mapped[list["ProductMetric"]] = relationship(
        back_populates="product",
        cascade="all, delete-orphan",
    )
    orders: Mapped[list["Order"]] = relationship(back_populates="product")
    ad_campaigns: Mapped[list["AdCampaign"]] = relationship(back_populates="product")
    content_posts: Mapped[list["ContentPost"]] = relationship(back_populates="product")


class ProductMetric(Base):
    """Time-series snapshot of product views, sales, revenue, and ratings."""

    __tablename__ = "product_metrics"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    product_id: Mapped[int] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        index=True,
    )
    views: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    clicks: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    orders_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    revenue_inr: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0.00")
    )
    profit_inr: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0.00")
    )
    rating: Mapped[float | None] = mapped_column(Float)
    reviews_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    return_rate: Mapped[float | None] = mapped_column(Float)
    source: Mapped[str | None] = mapped_column(String(64))

    product: Mapped["Product"] = relationship(back_populates="metrics")
