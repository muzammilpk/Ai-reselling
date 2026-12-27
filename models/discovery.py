"""ORM models for user-initiated product discovery keywords and candidate intake."""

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
from sqlalchemy.orm import Mapped, mapped_column

from models.base import Base, TimestampMixin


class DiscoveryKeyword(Base):
    """Daily demand keyword & category recommendation from the relevance engine."""

    __tablename__ = "discovery_keywords"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    keyword: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    category: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    event_id: Mapped[str | None] = mapped_column(String(64), index=True)
    event_name: Mapped[str | None] = mapped_column(String(120))
    days_until_event: Mapped[int | None] = mapped_column(Integer)
    season_score: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    trend_score: Mapped[float | None] = mapped_column(Float)
    trend_direction: Mapped[str] = mapped_column(
        String(20), nullable=False, default="unknown"
    )
    demand_score: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    search_tip: Mapped[str] = mapped_column(Text, nullable=False)
    has_matching_candidates: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    alert_sent: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    alerted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    generated_for_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class DiscoveryCandidate(TimestampMixin, Base):
    """User-initiated candidate product (paste, single-page extension, or CSV upload)."""

    __tablename__ = "discovery_candidates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(
        String(32), nullable=False, default="manual", index=True
    )
    meesho_url: Mapped[str | None] = mapped_column(String(500), index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    category: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    supplier_price_inr: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    sizes: Mapped[str | None] = mapped_column(String(255))
    rating: Mapped[float | None] = mapped_column(Float)
    review_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    image_url: Mapped[str | None] = mapped_column(String(500))
    return_policy: Mapped[str | None] = mapped_column(String(255))
    estimated_delivery_days: Mapped[int | None] = mapped_column(Integer)

    # Lifecycle status: new | scored | alerted | approved | rejected | listed
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="new", index=True
    )
    snoozed_until: Mapped[date | None] = mapped_column(Date)

    # Pricing & scoring snapshot
    recommended_price_inr: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    expected_profit_inr: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    gross_margin_pct: Mapped[float | None] = mapped_column(Float)
    promotion_score: Mapped[float | None] = mapped_column(Float)
    prob_sale: Mapped[float | None] = mapped_column(Float)
    prob_return: Mapped[float | None] = mapped_column(Float)
    season_score: Mapped[float | None] = mapped_column(Float)
    trend_score: Mapped[float | None] = mapped_column(Float)
    season_reason: Mapped[str | None] = mapped_column(Text)
    trend_reason: Mapped[str | None] = mapped_column(Text)
    return_risk_level: Mapped[str | None] = mapped_column(String(32))
    score_reason: Mapped[str | None] = mapped_column(Text)
    auto_reject_reason: Mapped[str | None] = mapped_column(Text)

    # Alerts & owner decisions (used as feedback features for scoring)
    alert_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    telegram_message_id: Mapped[str | None] = mapped_column(String(64))
    decision: Mapped[str | None] = mapped_column(String(32), index=True)
    decision_reason: Mapped[str | None] = mapped_column(Text)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # Links created when approved (Listing stays status="draft" until explicit publish)
    product_id: Mapped[int | None] = mapped_column(
        ForeignKey("products.id", ondelete="SET NULL"),
        index=True,
    )
    listing_id: Mapped[int | None] = mapped_column(
        ForeignKey("listings.id", ondelete="SET NULL"),
        index=True,
    )
    ab_group_id: Mapped[str | None] = mapped_column(String(64))
