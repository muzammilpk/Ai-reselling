"""ORM model for daily cached Google Trends category scores."""

from datetime import date, datetime

from sqlalchemy import Date, DateTime, Float, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from models.base import Base


class TrendCache(Base):
    """Daily cache of Google Trends scores per (category, geo, timeframe)."""

    __tablename__ = "trend_cache"
    __table_args__ = (
        UniqueConstraint(
            "category_key",
            "geo",
            "timeframe",
            "cache_date",
            name="uq_trend_cache_key_geo_tf_date",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    category_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    category_label: Mapped[str] = mapped_column(String(128), nullable=False)
    geo: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    timeframe: Mapped[str] = mapped_column(String(32), nullable=False)
    cache_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    trend_score: Mapped[float] = mapped_column(Float, nullable=False)
    trend_direction: Mapped[str] = mapped_column(
        String(16), nullable=False, default="unknown"
    )
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
