"""Weekly performance report explaining what worked, what failed, and what to do next."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session

from analytics.service import FunnelReport, SegmentSummaryReport, build_funnel_report, segment_visitors
from models.dropshipping import AIDecisionLog, Listing
from models.marketing import AdCampaign, AdResult
from models.order import Order
from models.product import Product
from orders.service import compute_true_order_profit


class ProductPerformanceRow(BaseModel):
    product_id: int
    title: str
    orders: int
    delivered: int
    returned_or_rto: int
    revenue_inr: float
    true_profit_inr: float
    return_rate_pct: float


class PriceAlertSummary(BaseModel):
    listing_id: int
    product_id: int
    title: str
    listed_price_inr: float
    supplier_cost_inr: float


class WeeklyReport(BaseModel):
    window_days: int
    generated_at: str
    revenue_inr: float
    true_profit_after_returns_and_ads_inr: float
    total_orders: int
    delivered_orders: int
    returned_or_rto_orders: int
    return_rate_pct: float
    total_ad_spend_inr: float
    total_ad_purchases: int
    cost_per_purchase_inr: float | None = None
    best_products: list[ProductPerformanceRow] = Field(default_factory=list)
    worst_products: list[ProductPerformanceRow] = Field(default_factory=list)
    supplier_price_alerts: list[PriceAlertSummary] = Field(default_factory=list)
    funnel: FunnelReport
    segments: SegmentSummaryReport
    what_worked: list[str] = Field(default_factory=list)
    what_failed: list[str] = Field(default_factory=list)
    what_to_do_next: list[str] = Field(default_factory=list)


def _compute_order_stats(
    db: Session,
    *,
    days: int,
) -> tuple[float, float, int, int, int, list[ProductPerformanceRow]]:
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    orders = db.execute(
        select(Order).where(Order.ordered_at >= cutoff)
    ).scalars().all()

    total_rev = Decimal("0.00")
    total_profit = Decimal("0.00")
    delivered = 0
    returned_rto = 0
    by_product: dict[int, dict[str, Any]] = {}

    for ord_row in orders:
        tp = compute_true_order_profit(db, ord_row.id)
        rev = Decimal(tp.customer_payment_inr)
        prof = Decimal(tp.true_profit_inr)
        total_rev += rev
        total_profit += prof

        st = (ord_row.status or "").strip().lower()
        is_del = st in ("delivered", "sold")
        is_ret = st in ("returned", "rto")
        if is_del:
            delivered += 1
        if is_ret:
            returned_rto += 1

        bucket = by_product.setdefault(
            ord_row.product_id,
            {"orders": 0, "delivered": 0, "ret": 0, "rev": Decimal("0.00"), "prof": Decimal("0.00")},
        )
        bucket["orders"] += 1
        bucket["delivered"] += 1 if is_del else 0
        bucket["ret"] += 1 if is_ret else 0
        bucket["rev"] += rev
        bucket["prof"] += prof

    product_rows: list[ProductPerformanceRow] = []
    for pid, b in by_product.items():
        prod = db.get(Product, pid)
        title = prod.title if prod else f"Product #{pid}"
        term = b["delivered"] + b["ret"]
        rr = round((b["ret"] / term) * 100.0, 2) if term > 0 else 0.0
        product_rows.append(
            ProductPerformanceRow(
                product_id=pid,
                title=title,
                orders=b["orders"],
                delivered=b["delivered"],
                returned_or_rto=b["ret"],
                revenue_inr=round(float(b["rev"]), 2),
                true_profit_inr=round(float(b["prof"]), 2),
                return_rate_pct=rr,
            )
        )

    return (
        round(float(total_rev), 2),
        round(float(total_profit), 2),
        len(orders),
        delivered,
        returned_rto,
        product_rows,
    )


def generate_weekly_report(
    db: Session,
    *,
    days: int = 7,
    log_decision: bool = True,
) -> WeeklyReport:
    """Build a plain-English weekly report explaining what worked, failed, and next steps."""
    now_utc = datetime.now(timezone.utc)
    cutoff_date = (now_utc - timedelta(days=days)).date()

    revenue, true_profit, total_orders, delivered, ret_rto, prod_rows = _compute_order_stats(
        db, days=days
    )
    terminal = delivered + ret_rto
    return_rate_pct = round((ret_rto / terminal) * 100.0, 2) if terminal > 0 else 0.0

    ad_totals = db.execute(
        select(
            func.coalesce(func.sum(AdResult.spend_inr), 0),
            func.coalesce(func.sum(AdResult.conversions), 0),
        ).where(AdResult.report_date >= cutoff_date)
    ).one()
    ad_spend = round(float(ad_totals[0] or 0), 2)
    ad_purchases = int(ad_totals[1] or 0)
    cpp = round(ad_spend / ad_purchases, 2) if ad_purchases > 0 else None

    sorted_best = sorted(prod_rows, key=lambda r: r.true_profit_inr, reverse=True)
    best_products = sorted_best[:3]
    worst_products = list(reversed(sorted_best[-3:])) if len(sorted_best) > 1 else (
        [sorted_best[0]] if sorted_best and sorted_best[0].true_profit_inr < 0 else []
    )

    alert_rows = db.execute(
        select(Listing, Product)
        .join(Product, Listing.product_id == Product.id)
        .where(Listing.is_price_alert_active == True)  # noqa: E712
        .order_by(desc(Listing.id))
    ).all()
    price_alerts = [
        PriceAlertSummary(
            listing_id=listing.id,
            product_id=prod.id,
            title=prod.title,
            listed_price_inr=round(float(listing.listed_price_inr), 2),
            supplier_cost_inr=round(float(prod.cost_price_inr), 2),
        )
        for listing, prod in alert_rows
    ]

    funnel = build_funnel_report(db, days=days)
    segments = segment_visitors(db, days=days, log_decisions=False)

    paused_ads = db.execute(
        select(func.count(AdCampaign.id)).where(AdCampaign.status == "paused")
    ).scalar_one() or 0
    pending_ads = db.execute(
        select(func.count(AdCampaign.id)).where(
            (AdCampaign.status == "pending_approval")
            | (AdCampaign.requires_approval == True)  # noqa: E712
        )
    ).scalar_one() or 0

    what_worked: list[str] = []
    what_failed: list[str] = []
    what_to_do_next: list[str] = []

    if true_profit > 0:
        what_worked.append(
            f"Generated INR {true_profit:.2f} true profit after returns and ad costs on INR {revenue:.2f} revenue."
        )
    elif total_orders > 0:
        what_failed.append(
            f"Net true profit was negative (INR {true_profit:.2f}) across {total_orders} orders."
        )

    if best_products and best_products[0].true_profit_inr > 0:
        top = best_products[0]
        what_worked.append(
            f"Top earner: '{top.title}' (INR {top.true_profit_inr:.2f} profit, {top.return_rate_pct:.1f}% return/RTO rate)."
        )

    if cpp is not None and ad_purchases > 0:
        what_worked.append(
            f"Paid ads drove {ad_purchases} purchase(s) at INR {cpp:.2f} cost per purchase."
        )

    if return_rate_pct >= 25.0:
        what_failed.append(
            f"Elevated return/RTO rate ({return_rate_pct:.1f}% across {terminal} completed/returned orders)."
        )
        what_to_do_next.append(
            "Review sizing descriptions, product photos, and COD eligibility for high-return items."
        )

    if worst_products and worst_products[0].true_profit_inr < 0:
        w = worst_products[0]
        what_failed.append(
            f"Loss-making product: '{w.title}' lost INR {abs(w.true_profit_inr):.2f} ({w.return_rate_pct:.1f}% return/RTO)."
        )
        what_to_do_next.append(
            f"Pause ads or re-price '{w.title}' before fulfilling more orders."
        )

    if paused_ads > 0:
        what_failed.append(f"{paused_ads} ad campaign(s) were paused for exceeding break-even CPA.")

    if price_alerts:
        what_failed.append(
            f"{len(price_alerts)} listed product(s) have active supplier price-change alerts."
        )
        what_to_do_next.append(
            "Review and approve/dismiss supplier price alerts in the Approvals Queue before placing new orders."
        )

    if funnel.biggest_drop_off_step and (funnel.biggest_drop_off_pct or 0) >= 40.0:
        what_failed.append(
            f"Biggest funnel leak: '{funnel.biggest_drop_off_step}' dropped {funnel.biggest_drop_off_pct:.1f}%."
        )
        what_to_do_next.append(
            f"Test an honest storefront response A/B experiment targeting drop-off before '{funnel.biggest_drop_off_step}'."
        )

    if pending_ads > 0:
        what_to_do_next.append(
            f"Review {pending_ads} pending ad campaign/budget approval(s) in the dashboard."
        )

    if not what_worked:
        what_worked.append("No profitable orders recorded in this window yet; keep importing and testing top-scored products.")
    if not what_failed:
        what_failed.append("No major failures flagged in this window.")
    if not what_to_do_next:
        what_to_do_next.append("Run the daily orchestrator, approve the weekly channel plan, and keep logging fulfillment outcomes.")

    report = WeeklyReport(
        window_days=days,
        generated_at=now_utc.isoformat(),
        revenue_inr=revenue,
        true_profit_after_returns_and_ads_inr=true_profit,
        total_orders=total_orders,
        delivered_orders=delivered,
        returned_or_rto_orders=ret_rto,
        return_rate_pct=return_rate_pct,
        total_ad_spend_inr=ad_spend,
        total_ad_purchases=ad_purchases,
        cost_per_purchase_inr=cpp,
        best_products=best_products,
        worst_products=worst_products,
        supplier_price_alerts=price_alerts,
        funnel=funnel,
        segments=segments,
        what_worked=what_worked,
        what_failed=what_failed,
        what_to_do_next=what_to_do_next,
    )

    if log_decision:
        db.add(
            AIDecisionLog(
                module="orchestrator",
                decision_type="weekly_report",
                entity_type="report",
                entity_id=None,
                model_name="weekly_report",
                summary=(
                    f"Weekly report ({days}d): revenue INR {revenue:.2f}, "
                    f"true profit INR {true_profit:.2f}, return rate {return_rate_pct:.1f}%."
                ),
                output_json=json.dumps(
                    {
                        "what_worked": what_worked,
                        "what_failed": what_failed,
                        "what_to_do_next": what_to_do_next,
                    }
                ),
            )
        )
        db.commit()

    return report
