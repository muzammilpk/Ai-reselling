"""Supplier adapter interface and implementations."""

from services.suppliers.base import (
    CleanedSupplierProduct,
    ImportedItemSummary,
    PriceChangeAlert,
    PriceCheckResult,
    RowError,
    StockCheckResult,
    SupplierAdapter,
    SupplierFormatError,
    SupplierImportResult,
)
from services.suppliers.csv_adapter import (
    REQUIRED_COLUMNS,
    CsvAdapter,
    calculate_margin,
    clean_and_validate_row,
)
from services.suppliers.registry import (
    get_supplier_adapter,
    list_supplier_adapters,
    register_supplier_adapter,
)

__all__ = [
    "REQUIRED_COLUMNS",
    "CleanedSupplierProduct",
    "CsvAdapter",
    "ImportedItemSummary",
    "PriceChangeAlert",
    "PriceCheckResult",
    "RowError",
    "StockCheckResult",
    "SupplierAdapter",
    "SupplierFormatError",
    "SupplierImportResult",
    "calculate_margin",
    "clean_and_validate_row",
    "get_supplier_adapter",
    "list_supplier_adapters",
    "register_supplier_adapter",
]
