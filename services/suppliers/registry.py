"""Registry for supplier adapters so additional platforms can be plugged in cleanly."""

from __future__ import annotations

from services.suppliers.base import SupplierAdapter
from services.suppliers.csv_adapter import CsvAdapter

_ADAPTER_REGISTRY: dict[str, SupplierAdapter] = {
    "meesho": CsvAdapter(supplier_code="meesho", supplier_name="Meesho"),
}


def register_supplier_adapter(adapter: SupplierAdapter) -> None:
    """Register a custom SupplierAdapter instance under its ``supplier_code``."""
    _ADAPTER_REGISTRY[adapter.supplier_code.strip().lower()] = adapter


def get_supplier_adapter(supplier_code: str = "meesho") -> SupplierAdapter:
    """Return the registered SupplierAdapter for ``supplier_code``."""
    key = supplier_code.strip().lower()
    if key in _ADAPTER_REGISTRY:
        return _ADAPTER_REGISTRY[key]
    available = ", ".join(sorted(_ADAPTER_REGISTRY))
    raise ValueError(
        f"Unsupported supplier adapter: {supplier_code!r}. Available: {available}."
    )


def list_supplier_adapters() -> list[dict[str, str]]:
    """Return metadata for all registered supplier adapters."""
    return [
        {
            "supplier_code": adapter.supplier_code,
            "supplier_name": adapter.supplier_name,
            "adapter_type": adapter.adapter_type,
        }
        for adapter in _ADAPTER_REGISTRY.values()
    ]
