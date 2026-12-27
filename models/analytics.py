"""ORM models for storefront response A/B experiments and anonymous assignments."""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from models.base import Base, TimestampMixin


class ResponseABTest(TimestampMixin, Base):
    """A/B test comparing two honest storefront responses for a visitor segment."""

    __tablename__ = "response_ab_tests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    segment: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    variant_a: Mapped[str] = mapped_column(String(64), nullable=False)
    variant_b: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="active", index=True
    )
    winner: Mapped[str | None] = mapped_column(String(64))
    min_samples_per_variant: Mapped[int] = mapped_column(
        Integer, nullable=False, default=20
    )

    assignments: Mapped[list["ResponseABAssignment"]] = relationship(
        back_populates="experiment",
        cascade="all, delete-orphan",
    )


class ResponseABAssignment(Base):
    """Anonymous session-level assignment for a storefront response A/B test."""

    __tablename__ = "response_ab_assignments"
    __table_args__ = (
        UniqueConstraint(
            "experiment_id",
            "session_id",
            name="uq_response_ab_exp_session",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    experiment_id: Mapped[int] = mapped_column(
        ForeignKey("response_ab_tests.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    session_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    segment: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    variant: Mapped[str] = mapped_column(String(16), nullable=False)  # "A" or "B"
    response_key: Mapped[str] = mapped_column(String(64), nullable=False)
    converted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    order_value_inr: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0.00")
    )
    assigned_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    converted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    experiment: Mapped["ResponseABTest"] = relationship(back_populates="assignments")
