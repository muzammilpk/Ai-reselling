"""Shopify and WooCommerce CSV exporters for approved/draft storefront listings."""

from __future__ import annotations

import csv
import io
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from models.discovery import DiscoveryCandidate
from models.dropshipping import Listing
from models.product import Product


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").strip().lower()).strip("-")
    return slug or "product"


def _fetch_export_rows(
    db: Session,
    *,
    include_listed: bool = False,
) -> list[tuple[DiscoveryCandidate, Product, Listing]]:
    allowed_statuses = ("approved", "listed") if include_listed else ("approved",)
    rows = db.execute(
        select(DiscoveryCandidate, Product, Listing)
        .join(Product, DiscoveryCandidate.product_id == Product.id)
        .join(Listing, DiscoveryCandidate.listing_id == Listing.id)
        .where(DiscoveryCandidate.status.in_(allowed_statuses))
        .order_by(DiscoveryCandidate.id)
    ).all()
    return [(c, p, l) for c, p, l in rows]


def export_shopify_csv(
    db: Session,
    *,
    include_listed: bool = False,
) -> str:
    """Export approved (draft) listings as a Shopify-compatible product CSV."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "Handle",
            "Title",
            "Body (HTML)",
            "Vendor",
            "Product Category",
            "Type",
            "Tags",
            "Published",
            "Option1 Name",
            "Option1 Value",
            "Variant SKU",
            "Variant Price",
            "Variant Inventory Policy",
            "Image Src",
            "Status",
        ]
    )
    for cand, prod, listing in _fetch_export_rows(db, include_listed=include_listed):
        handle = listing.storefront_slug or _slugify(prod.title)
        is_live = listing.status == "listed"
        sizes = [s.strip() for s in (cand.sizes or "Free Size").split(",") if s.strip()] or ["Free Size"]
        desc_html = f"<p>{prod.description or prod.title}</p>"
        if prod.return_policy:
            desc_html += f"<p>Return policy: {prod.return_policy}</p>"
        for idx, size in enumerate(sizes):
            sku = f"{prod.sku or f'DISC-{cand.id}'}-{_slugify(size).upper()}"
            writer.writerow(
                [
                    handle,
                    prod.title if idx == 0 else "",
                    desc_html if idx == 0 else "",
                    prod.supplier_name or "Amina",
                    prod.category or "",
                    prod.category or "",
                    prod.category or "",
                    ("true" if is_live else "false") if idx == 0 else "",
                    "Size" if idx == 0 else "",
                    size,
                    sku,
                    f"{float(listing.listed_price_inr):.2f}",
                    "continue",
                    (prod.image_url or cand.image_url or "") if idx == 0 else "",
                    ("active" if is_live else "draft") if idx == 0 else "",
                ]
            )
    return buf.getvalue()


def export_woocommerce_csv(
    db: Session,
    *,
    include_listed: bool = False,
) -> str:
    """Export approved (draft) listings as a WooCommerce-compatible product CSV."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "Type",
            "SKU",
            "Name",
            "Published",
            "Short description",
            "Description",
            "Regular price",
            "Categories",
            "Images",
            "In stock?",
            "Attribute 1 name",
            "Attribute 1 value(s)",
        ]
    )
    for cand, prod, listing in _fetch_export_rows(db, include_listed=include_listed):
        is_live = listing.status == "listed"
        sizes = (cand.sizes or "Free Size").strip()
        desc = prod.description or prod.title
        short_desc = desc[:160]
        if prod.return_policy:
            desc = f"{desc}\n\nReturn policy: {prod.return_policy}"
        writer.writerow(
            [
                "simple",
                prod.sku or f"DISC-{cand.id}",
                prod.title,
                "1" if is_live else "0",
                short_desc,
                desc,
                f"{float(listing.listed_price_inr):.2f}",
                prod.category or "",
                prod.image_url or cand.image_url or "",
                "1" if prod.stock_status != "out_of_stock" else "0",
                "Size",
                sizes,
            ]
        )
    return buf.getvalue()
