"""Abstract supplier adapter interface and shared schemas for dropshipping platforms."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

StockStatusType = Literal["in_stock", "low_stock", "out_of_stock", "unknown"]


class SupplierFormatError(ValueError):
    """Raised when supplier import data cannot be parsed or lacks required headers."""


class RowError(BaseModel):
    """Validation failure tied to a specific 1-based row number."""

    row: int
    message: str


class CleanedSupplierProduct(BaseModel):
    """Validated supplier catalog record ready to upsert into the database."""

    name: str
    category: str | None = None
    supplier_sku: str | None = None
    supplier_price: Decimal
    my_selling_price: Decimal
    margin_inr: Decimal
    margin_percent: float
    rating: float | None = None
    review_count: int | None = None
    image_url: str | None = None
    return_policy: str | None = None
    stock_status: StockStatusType = "unknown"
    estimated_delivery_days: int | None = None


class ImportedItemSummary(BaseModel):
    """Summary of one imported supplier product row."""

    product_id: int | None = None
    name: str
    category: str | None = None
    supplier_sku: str | None = None
    supplier_price: str
    my_selling_price: str
    margin_inr: str
    margin_percent: float
    rating: float | None = None
    review_count: int | None = None
    stock_status: StockStatusType = "unknown"
    estimated_delivery_days: int | None = None
    action: Literal["created", "updated"]


class PriceChangeAlert(BaseModel):
    """Alert emitted when a supplier price changes for a listed storefront product."""

    product_id: int
    listing_id: int
    product_title: str
    supplier_code: str
    previous_price_inr: str
    new_price_inr: str
    price_change_pct: float
    listed_price_inr: str
    recalculated_price_inr: float | None = None
    recalculated_expected_profit_inr: float | None = None
    still_profitable: bool | None = None
    recorded_at: datetime


class SupplierImportResult(BaseModel):
    """Structured result returned by ``SupplierAdapter.import_products``."""

    supplier_code: str
    adapter_type: str
    dry_run: bool = False
    total_rows: int = 0
    created: int = 0
    updated: int = 0
    failed: int = 0
    history_recorded: int = 0
    price_alerts: list[PriceChangeAlert] = Field(default_factory=list)
    errors: list[RowError] = Field(default_factory=list)
    items: list[ImportedItemSummary] = Field(default_factory=list)


class PriceCheckResult(BaseModel):
    """Latest supplier price check result for a product."""

    product_id: int
    supplier_code: str
    current_price_inr: str | None = None
    previous_price_inr: str | None = None
    price_change_pct: float | None = None
    alert_triggered: bool = False
    is_listed: bool = False
    listed_price_inr: str | None = None
    checked_at: datetime | None = None
    source: str = "supplier_price_history"


class StockCheckResult(BaseModel):
    """Latest supplier stock and delivery check result for a product."""

    product_id: int
    supplier_code: str
    stock_status: StockStatusType = "unknown"
    estimated_delivery_days: int | None = None
    checked_at: datetime | None = None
    source: str = "supplier_price_history"


class SupplierAdapter(ABC):
    """Contract implemented by every supplier platform adapter (Meesho CSV, future APIs)."""

    supplier_code: str
    supplier_name: str
    adapter_type: str

    @abstractmethod
    def import_products(
        self,
        db: Session,
        source: str | bytes,
        *,
        dry_run: bool = False,
    ) -> SupplierImportResult:
        """Import, clean, validate, and store supplier products + price/stock history."""

    @abstractmethod
    def check_price(self, db: Session, product_id: int) -> PriceCheckResult:
        """Return latest supplier price and whether a listed product alert fired."""

    @abstractmethod
    def check_stock(self, db: Session, product_id: int) -> StockCheckResult:
        """Return latest supplier stock status and delivery estimate."""
