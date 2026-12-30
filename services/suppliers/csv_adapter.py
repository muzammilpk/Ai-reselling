"""CSV-based supplier adapter (default implementation for Meesho manual exports).

Does NOT scrape Meesho or any external supplier site. Imports manually exported
UTF-8 / UTF-8-SIG CSV files with the required columns:
    name, category, supplier_price, my_selling_price,
    rating, review_count, image_url, return_policy

Optional bonus columns supported automatically:
    supplier_sku, stock_status, estimated_delivery_days

Every import records ``supplier_price_history`` snapshots and raises price-change
alerts whenever a product with an active storefront ``Listing`` changes price
beyond the configured threshold.
"""

from __future__ import annotations

import csv
import io
import json
import math
import re
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session

from config import get_settings
from models.dropshipping import (
    AIDecisionLog,
    Listing,
    Supplier,
    SupplierPriceHistory,
)
from models.product import Product, ProductMetric
from pricing.engine import PricingInput, calculate_recommended_price
from services.suppliers.base import (
    CleanedSupplierProduct,
    ImportedItemSummary,
    PriceChangeAlert,
    PriceCheckResult,
    RowError,
    StockCheckResult,
    StockStatusType,
    SupplierAdapter,
    SupplierFormatError,
    SupplierImportResult,
)

REQUIRED_COLUMNS: tuple[str, ...] = (
    "name",
    "category",
    "supplier_price",
    "my_selling_price",
    "rating",
    "review_count",
    "image_url",
    "return_policy",
)

_WHITESPACE_RE = re.compile(r"\s+")
_HEADER_SEP_RE = re.compile(r"[\s\-]+")
_CURRENCY_PREFIX_RE = re.compile(r"^(?:₹|rs\.?|inr)\s*", re.IGNORECASE)
_RATING_SUFFIX_RE = re.compile(r"\s*/\s*5(?:\.0+)?$", re.IGNORECASE)
_TWO_DP = Decimal("0.01")
_HUNDRED = Decimal("100")

_STOCK_ALIASES: dict[str, StockStatusType] = {
    "in_stock": "in_stock",
    "in stock": "in_stock",
    "available": "in_stock",
    "yes": "in_stock",
    "low_stock": "low_stock",
    "low stock": "low_stock",
    "out_of_stock": "out_of_stock",
    "out of stock": "out_of_stock",
    "unavailable": "out_of_stock",
    "no": "out_of_stock",
    "unknown": "unknown",
}


def _normalize_header(raw: str) -> str:
    cleaned = raw.lstrip("\ufeff").strip().lower()
    cleaned = _HEADER_SEP_RE.sub("_", cleaned)
    return re.sub(r"_+", "_", cleaned).strip("_")


def _clean_text(raw: str | None) -> str:
    if raw is None:
        return ""
    return _WHITESPACE_RE.sub(" ", raw).strip()


def _parse_price(raw: str, field_name: str) -> Decimal:
    text = _clean_text(raw)
    if not text:
        raise ValueError(f"{field_name} is required.")
    normalized = _CURRENCY_PREFIX_RE.sub("", text).replace(",", "").strip()
    try:
        value = Decimal(normalized)
    except InvalidOperation as exc:
        raise ValueError(f"{field_name} is not a valid number: {raw!r}.") from exc
    if not value.is_finite():
        raise ValueError(f"{field_name} must be a finite number: {raw!r}.")
    if value <= 0:
        raise ValueError(f"{field_name} must be greater than 0 (got {value}).")
    return value.quantize(_TWO_DP, rounding=ROUND_HALF_UP)


def _parse_rating(raw: str) -> float | None:
    text = _clean_text(raw)
    if not text:
        return None
    normalized = _RATING_SUFFIX_RE.sub("", text).strip()
    try:
        value = float(normalized)
    except ValueError as exc:
        raise ValueError(f"rating is not a valid number: {raw!r}.") from exc
    if not math.isfinite(value) or value < 0.0 or value > 5.0:
        raise ValueError(f"rating must be between 0 and 5 (got {raw!r}).")
    return round(value, 2)


def _parse_review_count(raw: str) -> int | None:
    text = _clean_text(raw)
    if not text:
        return None
    normalized = text.replace(",", "").strip()
    if not re.fullmatch(r"\d+", normalized):
        raise ValueError(
            f"review_count must be a non-negative integer (got {raw!r})."
        )
    return int(normalized)


def _parse_image_url(raw: str) -> str | None:
    text = _clean_text(raw)
    if not text:
        return None
    if len(text) > 500:
        raise ValueError("image_url exceeds maximum length of 500 characters.")
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"image_url must be a valid http(s) URL (got {raw!r}).")
    return text


def _parse_stock_status(raw: str) -> StockStatusType:
    text = _clean_text(raw).lower()
    if not text:
        return "unknown"
    if text in _STOCK_ALIASES:
        return _STOCK_ALIASES[text]
    return "unknown"


def _parse_delivery_days(raw: str) -> int | None:
    text = _clean_text(raw)
    if not text:
        return None
    if not re.fullmatch(r"\d+", text):
        raise ValueError(
            f"estimated_delivery_days must be a positive integer (got {raw!r})."
        )
    days = int(text)
    if days <= 0 or days > 60:
        raise ValueError(
            f"estimated_delivery_days must be between 1 and 60 (got {days})."
        )
    return days


def calculate_margin(
    supplier_price: Decimal, my_selling_price: Decimal
) -> tuple[Decimal, float]:
    """Calculate gross profit margin in INR and margin percentage of selling price."""
    margin_inr = (my_selling_price - supplier_price).quantize(
        _TWO_DP, rounding=ROUND_HALF_UP
    )
    margin_percent = float(
        ((margin_inr / my_selling_price) * _HUNDRED).quantize(
            _TWO_DP, rounding=ROUND_HALF_UP
        )
    )
    return margin_inr, margin_percent


def clean_and_validate_row(raw_row: dict[str, str | None]) -> CleanedSupplierProduct:
    """Clean, validate, and compute margin for a single normalized CSV row."""
    errors: list[str] = []

    name = _clean_text(raw_row.get("name"))
    if not name:
        errors.append("name is required.")
    elif len(name) > 255:
        errors.append("name exceeds maximum length of 255 characters.")

    category_text = _clean_text(raw_row.get("category"))
    category: str | None = category_text or None
    if category and len(category) > 100:
        errors.append("category exceeds maximum length of 100 characters.")

    sku_text = _clean_text(raw_row.get("supplier_sku"))
    supplier_sku: str | None = sku_text or None

    supplier_price: Decimal | None = None
    try:
        supplier_price = _parse_price(
            raw_row.get("supplier_price") or "", "supplier_price"
        )
    except ValueError as exc:
        errors.append(str(exc))

    my_selling_price: Decimal | None = None
    try:
        my_selling_price = _parse_price(
            raw_row.get("my_selling_price") or "", "my_selling_price"
        )
    except ValueError as exc:
        errors.append(str(exc))

    rating: float | None = None
    try:
        rating = _parse_rating(raw_row.get("rating") or "")
    except ValueError as exc:
        errors.append(str(exc))

    review_count: int | None = None
    try:
        review_count = _parse_review_count(raw_row.get("review_count") or "")
    except ValueError as exc:
        errors.append(str(exc))

    image_url: str | None = None
    try:
        image_url = _parse_image_url(raw_row.get("image_url") or "")
    except ValueError as exc:
        errors.append(str(exc))

    return_policy_text = _clean_text(raw_row.get("return_policy"))
    return_policy: str | None = return_policy_text or None
    if return_policy and len(return_policy) > 255:
        errors.append("return_policy exceeds maximum length of 255 characters.")

    stock_status = _parse_stock_status(raw_row.get("stock_status") or "")

    delivery_days: int | None = None
    try:
        delivery_days = _parse_delivery_days(raw_row.get("estimated_delivery_days") or "")
    except ValueError as exc:
        errors.append(str(exc))

    if errors:
        raise ValueError("; ".join(errors))

    assert supplier_price is not None and my_selling_price is not None
    margin_inr, margin_percent = calculate_margin(supplier_price, my_selling_price)

    return CleanedSupplierProduct(
        name=name,
        category=category,
        supplier_sku=supplier_sku,
        supplier_price=supplier_price,
        my_selling_price=my_selling_price,
        margin_inr=margin_inr,
        margin_percent=margin_percent,
        rating=rating,
        review_count=review_count,
        image_url=image_url,
        return_policy=return_policy,
        stock_status=stock_status,
        estimated_delivery_days=delivery_days,
    )


def _lookup_key(name: str, category: str | None) -> tuple[str, str]:
    return (name.lower(), (category or "").lower())


def _find_existing_product(
    db: Session,
    name: str,
    category: str | None,
) -> Product | None:
    stmt = select(Product).where(
        func.lower(Product.title) == name.lower(),
        func.lower(func.coalesce(Product.category, "")) == (category or "").lower(),
    )
    return db.execute(stmt).scalars().first()


def _ensure_supplier(
    db: Session,
    *,
    code: str,
    name: str,
    adapter_type: str,
    avg_delivery_days: int | None = None,
) -> Supplier:
    supplier = db.execute(
        select(Supplier).where(Supplier.code == code)
    ).scalars().first()
    if supplier is not None:
        return supplier
    supplier = Supplier(
        code=code,
        name=name,
        adapter_type=adapter_type,
        avg_delivery_days=avg_delivery_days,
        is_active=True,
    )
    db.add(supplier)
    db.flush()
    return supplier


def _latest_price_history(
    db: Session,
    supplier_id: int,
    product_id: int,
) -> SupplierPriceHistory | None:
    return db.execute(
        select(SupplierPriceHistory)
        .where(
            SupplierPriceHistory.supplier_id == supplier_id,
            SupplierPriceHistory.product_id == product_id,
        )
        .order_by(desc(SupplierPriceHistory.id))
        .limit(1)
    ).scalars().first()


class CsvAdapter(SupplierAdapter):
    """SupplierAdapter for manually exported supplier CSV files (Meesho by default)."""

    def __init__(
        self,
        *,
        supplier_code: str = "meesho",
        supplier_name: str = "Meesho",
        price_alert_threshold_pct: float | None = None,
        default_delivery_days: int | None = 6,
    ) -> None:
        self.supplier_code = supplier_code.strip().lower()
        self.supplier_name = supplier_name.strip()
        self.adapter_type = "csv"
        self.default_delivery_days = default_delivery_days
        self._price_alert_threshold_pct = price_alert_threshold_pct

    def _alert_threshold_pct(self) -> float:
        if self._price_alert_threshold_pct is not None:
            return self._price_alert_threshold_pct
        return get_settings().dropship_price_alert_threshold_pct

    def import_products(
        self,
        db: Session,
        source: str | bytes,
        *,
        dry_run: bool = False,
    ) -> SupplierImportResult:
        """Import products from CSV text or UTF-8 bytes and record price/stock history."""
        if isinstance(source, bytes):
            try:
                csv_text = source.decode("utf-8-sig")
            except UnicodeDecodeError as exc:
                raise SupplierFormatError("CSV file must be UTF-8 encoded.") from exc
        else:
            csv_text = source

        reader = csv.reader(io.StringIO(csv_text, newline=""), skipinitialspace=True)
        try:
            raw_headers = next(reader)
        except StopIteration as exc:
            raise SupplierFormatError("CSV file is empty.") from exc

        headers = [_normalize_header(h) for h in raw_headers]
        if len(headers) != len(set(headers)):
            duplicates = sorted({h for h in headers if headers.count(h) > 1})
            raise SupplierFormatError(
                f"CSV contains duplicate column headers: {', '.join(duplicates)}."
            )

        missing_columns = [col for col in REQUIRED_COLUMNS if col not in headers]
        if missing_columns:
            raise SupplierFormatError(
                f"CSV is missing required columns: {', '.join(missing_columns)}."
            )

        result = SupplierImportResult(
            supplier_code=self.supplier_code,
            adapter_type=self.adapter_type,
            dry_run=dry_run,
        )
        supplier = (
            _ensure_supplier(
                db,
                code=self.supplier_code,
                name=self.supplier_name,
                adapter_type=self.adapter_type,
                avg_delivery_days=self.default_delivery_days,
            )
            if not dry_run
            else None
        )

        threshold_pct = self._alert_threshold_pct()
        seen_products: dict[tuple[str, str], Product] = {}
        seen_prices: dict[tuple[str, str], Decimal] = {}

        for row_number, cells in enumerate(reader, start=2):
            if not any(_clean_text(cell) for cell in cells):
                continue

            result.total_rows += 1
            row_dict: dict[str, str | None] = {
                headers[idx]: (cells[idx] if idx < len(cells) else "")
                for idx in range(len(headers))
            }

            try:
                cleaned = clean_and_validate_row(row_dict)
            except ValueError as exc:
                result.failed += 1
                result.errors.append(RowError(row=row_number, message=str(exc)))
                continue

            key = _lookup_key(cleaned.name, cleaned.category)
            existing = seen_products.get(key) or _find_existing_product(
                db, cleaned.name, cleaned.category
            )

            previous_price: Decimal | None = seen_prices.get(key)
            if existing is not None:
                if previous_price is None:
                    previous_price = Decimal(existing.cost_price_inr)
                action: Literal["created", "updated"] = "updated"
                existing.cost_price_inr = cleaned.supplier_price
                existing.selling_price_inr = cleaned.my_selling_price
                existing.margin_inr = cleaned.margin_inr
                existing.margin_percent = cleaned.margin_percent
                if cleaned.image_url is not None:
                    existing.image_url = cleaned.image_url
                if cleaned.return_policy is not None:
                    existing.return_policy = cleaned.return_policy
                if cleaned.stock_status != "unknown":
                    existing.stock_status = cleaned.stock_status
                if cleaned.estimated_delivery_days is not None:
                    existing.estimated_delivery_days = cleaned.estimated_delivery_days
                product = existing
                result.updated += 1
            else:
                action = "created"
                product = Product(
                    title=cleaned.name,
                    category=cleaned.category,
                    image_url=cleaned.image_url,
                    return_policy=cleaned.return_policy,
                    cost_price_inr=cleaned.supplier_price,
                    selling_price_inr=cleaned.my_selling_price,
                    margin_inr=cleaned.margin_inr,
                    margin_percent=cleaned.margin_percent,
                    stock_status=cleaned.stock_status,
                    estimated_delivery_days=cleaned.estimated_delivery_days,
                )
                db.add(product)
                result.created += 1

            seen_products[key] = product
            seen_prices[key] = cleaned.supplier_price
            price_change_pct: float | None = None
            if previous_price is not None and previous_price > 0:
                price_change_pct = round(
                    float(
                        ((cleaned.supplier_price - previous_price) / previous_price)
                        * _HUNDRED
                    ),
                    2,
                )

            product_id_out: int | None = None
            if not dry_run and supplier is not None:
                db.flush()
                product_id_out = product.id

                if cleaned.rating is not None or cleaned.review_count is not None:
                    db.add(
                        ProductMetric(
                            product_id=product.id,
                            rating=cleaned.rating,
                            reviews_count=cleaned.review_count or 0,
                            source=f"{self.supplier_code}_csv_adapter",
                        )
                    )

                now_utc = datetime.now(timezone.utc)
                alert_triggered = False
                active_listing = db.execute(
                    select(Listing).where(
                        Listing.product_id == product.id,
                        Listing.status == "listed",
                    )
                ).scalars().first()

                if (
                    active_listing is not None
                    and previous_price is not None
                    and price_change_pct is not None
                    and abs(price_change_pct) >= threshold_pct
                ):
                    alert_triggered = True
                    active_listing.is_price_alert_active = True
                    active_listing.last_price_alert_at = now_utc
                    active_listing.last_checked_at = now_utc

                    # Recalculate recommended selling price using the updated supplier cost.
                    recalc = calculate_recommended_price(
                        PricingInput(
                            supplier_price_inr=float(cleaned.supplier_price),
                            shipping_cost_inr=float(product.shipping_cost_inr)
                            if product.shipping_cost_inr
                            else None,
                        )
                    )

                    alert = PriceChangeAlert(
                        product_id=product.id,
                        listing_id=active_listing.id,
                        product_title=product.title,
                        supplier_code=self.supplier_code,
                        previous_price_inr=f"{previous_price:.2f}",
                        new_price_inr=f"{cleaned.supplier_price:.2f}",
                        price_change_pct=price_change_pct,
                        listed_price_inr=f"{Decimal(active_listing.listed_price_inr):.2f}",
                        recalculated_price_inr=recalc.recommended_selling_price_inr,
                        recalculated_expected_profit_inr=recalc.expected_profit_inr,
                        still_profitable=recalc.recommend_listing,
                        recorded_at=now_utc,
                    )
                    result.price_alerts.append(alert)
                    db.add(
                        AIDecisionLog(
                            module="supplier_adapter",
                            decision_type="price_change_alert",
                            entity_type="listing",
                            entity_id=active_listing.id,
                            model_name="pricing_engine",
                            summary=(
                                f"Supplier price for listed product '{product.title}' changed "
                                f"from INR {previous_price:.2f} to INR {cleaned.supplier_price:.2f} "
                                f"({price_change_pct:+.2f}%). Recalculated price: "
                                f"INR {recalc.recommended_selling_price_inr:.2f} "
                                f"(expected profit INR {recalc.expected_profit_inr:.2f})."
                            ),
                            input_json=json.dumps(
                                {
                                    "previous_price_inr": f"{previous_price:.2f}",
                                    "new_price_inr": f"{cleaned.supplier_price:.2f}",
                                    "threshold_pct": threshold_pct,
                                }
                            ),
                            output_json=alert.model_dump_json(),
                        )
                    )
                elif active_listing is not None:
                    active_listing.last_checked_at = now_utc

                db.add(
                    SupplierPriceHistory(
                        supplier_id=supplier.id,
                        product_id=product.id,
                        supplier_sku=cleaned.supplier_sku,
                        supplier_price_inr=cleaned.supplier_price,
                        previous_price_inr=previous_price,
                        price_change_pct=price_change_pct,
                        stock_status=cleaned.stock_status,
                        estimated_delivery_days=cleaned.estimated_delivery_days,
                        alert_triggered=alert_triggered,
                        source=f"{self.supplier_code}_csv_adapter",
                        recorded_at=now_utc,
                    )
                )
                result.history_recorded += 1

            result.items.append(
                ImportedItemSummary(
                    product_id=product_id_out,
                    name=cleaned.name,
                    category=cleaned.category,
                    supplier_sku=cleaned.supplier_sku,
                    supplier_price=f"{cleaned.supplier_price:.2f}",
                    my_selling_price=f"{cleaned.my_selling_price:.2f}",
                    margin_inr=f"{cleaned.margin_inr:.2f}",
                    margin_percent=cleaned.margin_percent,
                    rating=cleaned.rating,
                    review_count=cleaned.review_count,
                    stock_status=cleaned.stock_status,
                    estimated_delivery_days=cleaned.estimated_delivery_days,
                    action=action,
                )
            )

        if dry_run:
            db.rollback()
        else:
            db.commit()

        return result

    def import_file(
        self,
        db: Session,
        file_path: str | Path,
        *,
        dry_run: bool = False,
    ) -> SupplierImportResult:
        """Read a local CSV export file and import via ``import_products``."""
        path = Path(file_path)
        if not path.is_file():
            raise FileNotFoundError(f"CSV file not found: {path}")
        return self.import_products(db, path.read_bytes(), dry_run=dry_run)

    def check_price(self, db: Session, product_id: int) -> PriceCheckResult:
        """Return latest recorded supplier price and listing alert status."""
        product = db.get(Product, product_id)
        if product is None:
            raise LookupError(f"Product {product_id} not found.")

        supplier = db.execute(
            select(Supplier).where(Supplier.code == self.supplier_code)
        ).scalars().first()
        listing = db.execute(
            select(Listing).where(
                Listing.product_id == product_id,
                Listing.status == "listed",
            )
        ).scalars().first()

        history = (
            _latest_price_history(db, supplier.id, product_id)
            if supplier is not None
            else None
        )

        if history is None:
            return PriceCheckResult(
                product_id=product_id,
                supplier_code=self.supplier_code,
                current_price_inr=f"{Decimal(product.cost_price_inr):.2f}",
                is_listed=listing is not None,
                listed_price_inr=(
                    f"{Decimal(listing.listed_price_inr):.2f}" if listing else None
                ),
                source="product_record",
            )

        return PriceCheckResult(
            product_id=product_id,
            supplier_code=self.supplier_code,
            current_price_inr=f"{Decimal(history.supplier_price_inr):.2f}",
            previous_price_inr=(
                f"{Decimal(history.previous_price_inr):.2f}"
                if history.previous_price_inr is not None
                else None
            ),
            price_change_pct=history.price_change_pct,
            alert_triggered=history.alert_triggered,
            is_listed=listing is not None,
            listed_price_inr=(
                f"{Decimal(listing.listed_price_inr):.2f}" if listing else None
            ),
            checked_at=history.recorded_at,
            source="supplier_price_history",
        )

    def check_stock(self, db: Session, product_id: int) -> StockCheckResult:
        """Return latest recorded supplier stock status and delivery estimate."""
        product = db.get(Product, product_id)
        if product is None:
            raise LookupError(f"Product {product_id} not found.")

        supplier = db.execute(
            select(Supplier).where(Supplier.code == self.supplier_code)
        ).scalars().first()
        history = (
            _latest_price_history(db, supplier.id, product_id)
            if supplier is not None
            else None
        )

        if history is None:
            return StockCheckResult(
                product_id=product_id,
                supplier_code=self.supplier_code,
                stock_status=product.stock_status,  # type: ignore[arg-type]
                estimated_delivery_days=product.estimated_delivery_days
                or (supplier.avg_delivery_days if supplier else None),
                source="product_record",
            )

        return StockCheckResult(
            product_id=product_id,
            supplier_code=self.supplier_code,
            stock_status=history.stock_status,  # type: ignore[arg-type]
            estimated_delivery_days=history.estimated_delivery_days
            or product.estimated_delivery_days
            or (supplier.avg_delivery_days if supplier else None),
            checked_at=history.recorded_at,
            source="supplier_price_history",
        )
