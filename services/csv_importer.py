"""Manual Meesho CSV product importer (no scraping).

Parses a user-exported CSV file with the required columns:
    name, category, supplier_price, my_selling_price,
    rating, review_count, image_url, return_policy

Cleans and validates each row, computes:
    margin_inr     = my_selling_price - supplier_price
    margin_percent = (margin_inr / my_selling_price) * 100

and upserts valid rows into ``products`` (and ``product_metrics`` when rating
or review count is provided).
"""

from __future__ import annotations

import csv
import io
import math
import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from models.product import Product, ProductMetric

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


class CSVFormatError(ValueError):
    """Raised when the CSV file itself cannot be parsed or lacks required headers."""


class RowError(BaseModel):
    """Validation failure tied to a specific 1-based CSV row number."""

    row: int
    message: str


class CleanedProductRow(BaseModel):
    """Validated and enriched product record ready for persistence."""

    name: str
    category: str | None = None
    supplier_price: Decimal
    my_selling_price: Decimal
    margin_inr: Decimal
    margin_percent: float
    rating: float | None = None
    review_count: int | None = None
    image_url: str | None = None
    return_policy: str | None = None


class ImportedItemSummary(BaseModel):
    """Summary of a single processed product row."""

    name: str
    category: str | None = None
    supplier_price: str
    my_selling_price: str
    margin_inr: str
    margin_percent: float
    rating: float | None = None
    review_count: int | None = None
    action: Literal["created", "updated"]


class ImportResult(BaseModel):
    """Structured result returned by the CSV import service."""

    dry_run: bool = False
    total_rows: int = 0
    created: int = 0
    updated: int = 0
    failed: int = 0
    errors: list[RowError] = Field(default_factory=list)
    items: list[ImportedItemSummary] = Field(default_factory=list)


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


def calculate_margin(
    supplier_price: Decimal, my_selling_price: Decimal
) -> tuple[Decimal, float]:
    """Calculate profit margin in INR and margin percentage of selling price."""
    margin_inr = (my_selling_price - supplier_price).quantize(
        _TWO_DP, rounding=ROUND_HALF_UP
    )
    margin_percent = float(
        ((margin_inr / my_selling_price) * _HUNDRED).quantize(
            _TWO_DP, rounding=ROUND_HALF_UP
        )
    )
    return margin_inr, margin_percent


def clean_and_validate_row(raw_row: dict[str, str | None]) -> CleanedProductRow:
    """Clean, validate, and compute margins for a single normalized CSV row."""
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

    if errors:
        raise ValueError("; ".join(errors))

    assert supplier_price is not None and my_selling_price is not None
    margin_inr, margin_percent = calculate_margin(supplier_price, my_selling_price)

    return CleanedProductRow(
        name=name,
        category=category,
        supplier_price=supplier_price,
        my_selling_price=my_selling_price,
        margin_inr=margin_inr,
        margin_percent=margin_percent,
        rating=rating,
        review_count=review_count,
        image_url=image_url,
        return_policy=return_policy,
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


def import_products_csv_text(
    db: Session,
    csv_text: str,
    *,
    dry_run: bool = False,
) -> ImportResult:
    """Parse, validate, calculate margins, and upsert Meesho products from CSV text."""
    reader = csv.reader(io.StringIO(csv_text, newline=""), skipinitialspace=True)
    try:
        raw_headers = next(reader)
    except StopIteration as exc:
        raise CSVFormatError("CSV file is empty.") from exc

    headers = [_normalize_header(h) for h in raw_headers]
    if len(headers) != len(set(headers)):
        duplicates = sorted({h for h in headers if headers.count(h) > 1})
        raise CSVFormatError(
            f"CSV contains duplicate column headers: {', '.join(duplicates)}."
        )

    missing_columns = [col for col in REQUIRED_COLUMNS if col not in headers]
    if missing_columns:
        raise CSVFormatError(
            f"CSV is missing required columns: {', '.join(missing_columns)}."
        )

    result = ImportResult(dry_run=dry_run)
    seen_products: dict[tuple[str, str], Product] = {}

    for row_number, cells in enumerate(reader, start=2):
        # Skip completely empty lines common at the end of spreadsheet exports.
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

        if existing is not None:
            action: Literal["created", "updated"] = "updated"
            existing.cost_price_inr = cleaned.supplier_price
            existing.selling_price_inr = cleaned.my_selling_price
            existing.margin_inr = cleaned.margin_inr
            existing.margin_percent = cleaned.margin_percent
            if cleaned.image_url is not None:
                existing.image_url = cleaned.image_url
            if cleaned.return_policy is not None:
                existing.return_policy = cleaned.return_policy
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
            )
            db.add(product)
            result.created += 1

        if not dry_run:
            db.flush()
            seen_products[key] = product
            if cleaned.rating is not None or cleaned.review_count is not None:
                db.add(
                    ProductMetric(
                        product_id=product.id,
                        rating=cleaned.rating,
                        reviews_count=cleaned.review_count or 0,
                        source="csv_import",
                    )
                )
        else:
            # Track in-memory so duplicate rows within a dry-run CSV report as updated.
            seen_products[key] = product

        result.items.append(
            ImportedItemSummary(
                name=cleaned.name,
                category=cleaned.category,
                supplier_price=f"{cleaned.supplier_price:.2f}",
                my_selling_price=f"{cleaned.my_selling_price:.2f}",
                margin_inr=f"{cleaned.margin_inr:.2f}",
                margin_percent=cleaned.margin_percent,
                rating=cleaned.rating,
                review_count=cleaned.review_count,
                action=action,
            )
        )

    if dry_run:
        db.rollback()
    else:
        db.commit()

    return result


def import_products_csv_bytes(
    db: Session,
    content: bytes,
    *,
    dry_run: bool = False,
) -> ImportResult:
    """Decode UTF-8/UTF-8-SIG CSV bytes and import Meesho products."""
    try:
        csv_text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise CSVFormatError("CSV file must be UTF-8 encoded.") from exc
    return import_products_csv_text(db, csv_text, dry_run=dry_run)


def import_products_csv_file(
    db: Session,
    file_path: str | Path,
    *,
    dry_run: bool = False,
) -> ImportResult:
    """Read a local CSV file and import Meesho products."""
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"CSV file not found: {path}")
    return import_products_csv_bytes(db, path.read_bytes(), dry_run=dry_run)
