"""Daily autonomous orchestrator with strict manual-approval gates.

Pipeline (safe defaults — NEVER spends money or changes live prices automatically):
    1. Refresh category relevance scores (calendar + cached Google Trends)
    2. Check supplier price and stock changes for active products
    3. Recalculate recommended storefront prices (never overwrites live prices)
    4. Score active products with the 11-feature dropshipping scorer
    5. Pick top 5 products to list or promote
    6. Generate honest A/B content variants (when ANTHROPIC_API_KEY or mock is provided)
    7. Propose a weekly channel plan (pending_approval) & dry-run Meta ad drafts
    8. Stop and wait for owner approval; record every action in ai_decision_log
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from ads.service import CreateCampaignRequest, create_meta_campaign
from config import get_settings
from models.channel import ChannelPlan
from models.content import ContentPost
from models.dropshipping import AIDecisionLog, Listing
from models.marketing import AdCampaign
from models.product import Product
from pricing.engine import PricingInput, calculate_recommended_price
from services.channel_planner import generate_weekly_channel_plan
from services.content_generator import LLMCallable, generate_product_content_variants
from services.product_scoring import (
    _ad_cpa_by_product,
    _smoothed_return_rate,
    get_category_return_stats,
    recommend_weekly_products,
)
from services.relevance import TrendFetcher, score_categories_batch
from services.suppliers import get_supplier_adapter


class PriceProposal(BaseModel):
    product_id: int
    listing_id: int | None = None
    title: str
    current_price_inr: float
    recommended_price_inr: float
    expected_profit_inr: float
    recommend_listing: bool
    needs_price_update: bool
    rejection_reason: str | None = None


class SupplierCheckSummary(BaseModel):
    product_id: int
    title: str
    current_supplier_price_inr: str | None = None
    stock_status: str
    alert_triggered: bool = False
    estimated_delivery_days: int | None = None


class TopPickProposal(BaseModel):
    rank: int
    product_id: int
    title: str
    action: Literal["list", "promote"]
    promotion_score: float
    expected_profit_inr: float
    reason: str
    content_status: str = "pending"
    ab_group_id: str | None = None
    proposed_ad_campaign_id: int | None = None


class DailyRunResult(BaseModel):
    """Structured summary of one daily orchestrator run waiting for owner approval."""

    run_date: date
    status: Literal["waiting_for_approval"] = "waiting_for_approval"
    dry_run: bool = True
    auto_spent_money: bool = False
    auto_changed_live_prices: bool = False
    relevance_categories_refreshed: int = 0
    supplier_checks: list[SupplierCheckSummary] = Field(default_factory=list)
    price_proposals: list[PriceProposal] = Field(default_factory=list)
    top_picks: list[TopPickProposal] = Field(default_factory=list)
    proposed_channel_plan_id: int | None = None
    proposed_ad_campaign_ids: list[int] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class PendingApprovalItem(BaseModel):
    item_type: Literal["channel_plan", "ad_campaign", "price_alert", "content_draft"]
    entity_id: int
    title: str
    summary: str
    created_at: str = ""


class PendingApprovalsQueue(BaseModel):
    total_pending: int
    items: list[PendingApprovalItem] = Field(default_factory=list)


class PriceAlertResolutionResult(BaseModel):
    listing_id: int
    product_id: int
    approved_new_price: bool
    old_listed_price_inr: str
    new_listed_price_inr: str
    is_price_alert_active: bool


def _log(
    db: Session,
    *,
    decision_type: str,
    entity_type: str,
    entity_id: int | None,
    summary: str,
    output_data: dict[str, Any] | None = None,
) -> None:
    db.add(
        AIDecisionLog(
            module="orchestrator",
            decision_type=decision_type,
            entity_type=entity_type,
            entity_id=entity_id,
            model_name="daily_orchestrator",
            summary=summary,
            output_json=json.dumps(output_data, default=str) if output_data else None,
        )
    )


def run_daily_cycle(
    db: Session,
    *,
    states: Sequence[str] | None = None,
    top_n: int = 5,
    language: str = "english",
    as_of: date | None = None,
    trend_fetcher: TrendFetcher | None = None,
    llm_callable: LLMCallable | None = None,
) -> DailyRunResult:
    """Execute the daily dropshipping workflow and pause for manual approval."""
    settings = get_settings()
    run_date = as_of or date.today()
    warnings: list[str] = []

    # Step 1: Refresh relevance scores for all catalog categories.
    relevance_results = score_categories_batch(
        db,
        states=states,
        as_of=run_date,
        trend_fetcher=trend_fetcher,
    )

    products = db.execute(
        select(Product).where(Product.is_active == True).order_by(Product.id)  # noqa: E712
    ).scalars().all()
    adapter = get_supplier_adapter("meesho")
    cat_stats = get_category_return_stats(db)
    cpa_map = _ad_cpa_by_product(db)

    supplier_checks: list[SupplierCheckSummary] = []
    price_proposals: list[PriceProposal] = []
    listing_by_product: dict[int, Listing] = {}

    for prod in products:
        listing = db.execute(
            select(Listing).where(
                Listing.product_id == prod.id,
                Listing.status == "listed",
            )
        ).scalars().first()
        if listing is not None:
            listing_by_product[prod.id] = listing

        # Step 2: Check supplier price & stock from latest recorded snapshots (no scraping).
        p_check = adapter.check_price(db, prod.id)
        s_check = adapter.check_stock(db, prod.id)
        supplier_checks.append(
            SupplierCheckSummary(
                product_id=prod.id,
                title=prod.title,
                current_supplier_price_inr=p_check.current_price_inr,
                stock_status=s_check.stock_status,
                alert_triggered=p_check.alert_triggered,
                estimated_delivery_days=s_check.estimated_delivery_days,
            )
        )
        if p_check.alert_triggered:
            warnings.append(f"Supplier price alert active for '{prod.title}'.")
        if s_check.stock_status == "out_of_stock":
            warnings.append(f"Product '{prod.title}' is out of stock at supplier.")

        # Step 3: Recalculate recommended prices (NEVER overwrite live Listing.listed_price_inr).
        cat_key = (prod.category or "").strip().lower()
        ret_cnt, tot_cnt = cat_stats.get(cat_key, (0, 0))
        ret_rate = _smoothed_return_rate(ret_cnt, tot_cnt)
        latest_supplier_price = (
            float(p_check.current_price_inr)
            if p_check.current_price_inr is not None
            else float(prod.cost_price_inr)
        )
        shipping = (
            float(prod.shipping_cost_inr)
            if prod.shipping_cost_inr and float(prod.shipping_cost_inr) > 0
            else None
        )
        rec = calculate_recommended_price(
            PricingInput(
                supplier_price_inr=latest_supplier_price,
                shipping_cost_inr=shipping,
                expected_return_rate=ret_rate,
                expected_ad_cost_inr=cpa_map.get(prod.id),
            )
        )
        current_price = float(
            listing.listed_price_inr if listing else prod.selling_price_inr
        )
        price_proposals.append(
            PriceProposal(
                product_id=prod.id,
                listing_id=listing.id if listing else None,
                title=prod.title,
                current_price_inr=round(current_price, 2),
                recommended_price_inr=rec.recommended_selling_price_inr,
                expected_profit_inr=rec.expected_profit_inr,
                recommend_listing=rec.recommend_listing,
                needs_price_update=abs(rec.recommended_selling_price_inr - current_price) >= 1.0,
                rejection_reason=rec.rejection_reason,
            )
        )

    # Step 4 & 5: Score products and pick top N (default 5) to list or promote.
    scored = recommend_weekly_products(
        db,
        limit=max(len(products), top_n, 1),
        states=states,
        as_of=run_date,
        trend_fetcher=trend_fetcher,
    )
    eligible = [
        item
        for item in scored.recommendations
        if item.features.recommend_listing and item.features.rating >= 0
    ]
    chosen = (eligible if eligible else scored.recommendations)[:top_n]

    top_picks: list[TopPickProposal] = []
    proposed_ad_ids: list[int] = []
    can_generate_content = llm_callable is not None or bool(settings.anthropic_api_key)

    for rank, item in enumerate(chosen, start=1):
        is_listed = item.product_id in listing_by_product
        action: Literal["list", "promote"] = "promote" if is_listed else "list"

        # Step 6: Draft 3 honest A/B content variants when Claude API (or mock) is available.
        content_status = "skipped_no_api_key"
        ab_group_id: str | None = None
        if can_generate_content:
            try:
                gen = generate_product_content_variants(
                    db,
                    item.product_id,
                    language=language,
                    llm_callable=llm_callable,
                )
                content_status = "drafted"
                ab_group_id = gen.ab_group_id
            except Exception as exc:  # noqa: BLE001 — keep daily run resilient
                content_status = f"error: {exc}"
                warnings.append(f"Content generation skipped for '{item.title}': {exc}")

        # Step 7b: Propose dry-run Meta ad campaign requiring owner approval.
        camp = create_meta_campaign(
            db,
            CreateCampaignRequest(
                product_id=item.product_id,
                objective="sales",
                daily_budget_inr=settings.ads_default_start_budget_inr,
                audience_type="prospecting",
                dry_run=True,
                start_date=run_date,
            ),
        )
        # Always hold orchestrator-proposed campaigns for explicit manual approval.
        camp_row = db.get(AdCampaign, camp.id)
        if camp_row is not None:
            camp_row.requires_approval = True
            camp_row.status = "pending_approval"
            db.flush()
        proposed_ad_ids.append(camp.id)

        top_picks.append(
            TopPickProposal(
                rank=rank,
                product_id=item.product_id,
                title=item.title,
                action=action,
                promotion_score=item.promotion_score,
                expected_profit_inr=item.features.expected_profit_inr,
                reason=item.reason,
                content_status=content_status,
                ab_group_id=ab_group_id,
                proposed_ad_campaign_id=camp.id,
            )
        )

    # Step 7a: Propose weekly channel plan (pending_approval).
    plan_id: int | None = None
    if top_picks:
        plan = generate_weekly_channel_plan(
            db,
            product_ids=[p.product_id for p in top_picks],
            states=states,
            save=True,
        )
        plan_id = plan.plan_id

    result = DailyRunResult(
        run_date=run_date,
        status="waiting_for_approval",
        dry_run=True,
        auto_spent_money=False,
        auto_changed_live_prices=False,
        relevance_categories_refreshed=len(relevance_results),
        supplier_checks=supplier_checks,
        price_proposals=price_proposals,
        top_picks=top_picks,
        proposed_channel_plan_id=plan_id,
        proposed_ad_campaign_ids=proposed_ad_ids,
        warnings=warnings,
    )

    _log(
        db,
        decision_type="daily_run",
        entity_type="orchestrator",
        entity_id=plan_id,
        summary=(
            f"Daily run {run_date}: refreshed {len(relevance_results)} categories, "
            f"checked {len(supplier_checks)} products, picked top {len(top_picks)}, "
            f"proposed channel plan #{plan_id} and {len(proposed_ad_ids)} dry-run ad drafts. "
            "Waiting for owner approval (no money spent, no live prices changed)."
        ),
        output_data=result.model_dump(),
    )
    db.commit()
    return result


def get_pending_approvals(db: Session) -> PendingApprovalsQueue:
    """Collect every item awaiting manual owner approval across modules."""
    items: list[PendingApprovalItem] = []

    pending_plans = db.execute(
        select(ChannelPlan)
        .where(ChannelPlan.status == "pending_approval")
        .order_by(desc(ChannelPlan.id))
    ).scalars().all()
    for plan in pending_plans:
        items.append(
            PendingApprovalItem(
                item_type="channel_plan",
                entity_id=plan.id,
                title=f"Weekly Channel Plan #{plan.id}",
                summary=f"Week starting {plan.week_start} ({plan.states})",
                created_at=plan.created_at.isoformat() if plan.created_at else "",
            )
        )

    pending_ads = db.execute(
        select(AdCampaign)
        .where(
            (AdCampaign.status == "pending_approval")
            | (AdCampaign.requires_approval == True)  # noqa: E712
        )
        .order_by(desc(AdCampaign.id))
    ).scalars().all()
    for camp in pending_ads:
        items.append(
            PendingApprovalItem(
                item_type="ad_campaign",
                entity_id=camp.id,
                title=f"Ad Campaign: {camp.name}",
                summary=f"INR {camp.daily_budget_inr}/day ({camp.objective}, {camp.status})",
                created_at=camp.created_at.isoformat() if camp.created_at else "",
            )
        )

    alert_listings = db.execute(
        select(Listing, Product)
        .join(Product, Listing.product_id == Product.id)
        .where(Listing.is_price_alert_active == True)  # noqa: E712
        .order_by(desc(Listing.id))
    ).all()
    for listing, prod in alert_listings:
        items.append(
            PendingApprovalItem(
                item_type="price_alert",
                entity_id=listing.id,
                title=f"Price Alert: {prod.title}",
                summary=f"Current listed INR {listing.listed_price_inr}; supplier cost changed.",
                created_at=(
                    listing.last_price_alert_at.isoformat()
                    if listing.last_price_alert_at
                    else ""
                ),
            )
        )

    draft_posts = db.execute(
        select(ContentPost)
        .where(
            ContentPost.status == "draft",
            ContentPost.ab_group_id.is_not(None),
        )
        .order_by(desc(ContentPost.id))
    ).scalars().all()
    seen_groups: set[str] = set()
    for post in draft_posts:
        if not post.ab_group_id or post.ab_group_id in seen_groups:
            continue
        seen_groups.add(post.ab_group_id)
        items.append(
            PendingApprovalItem(
                item_type="content_draft",
                entity_id=post.id,
                title=f"Content A/B Group {post.ab_group_id}",
                summary=f"Product #{post.product_id} ({post.language}) — 3 draft variants ready.",
                created_at=post.created_at.isoformat() if post.created_at else "",
            )
        )

    return PendingApprovalsQueue(total_pending=len(items), items=items)


def resolve_price_alert(
    db: Session,
    listing_id: int,
    *,
    approve_new_price: bool,
    new_price_inr: float | None = None,
) -> PriceAlertResolutionResult:
    """Explicitly approve a new listed price or dismiss a supplier price alert."""
    listing = db.get(Listing, listing_id)
    if listing is None:
        raise LookupError(f"Listing {listing_id} not found.")

    old_price = Decimal(listing.listed_price_inr)
    final_price = old_price
    if approve_new_price:
        if new_price_inr is None:
            prod = db.get(Product, listing.product_id)
            if prod is None:
                raise LookupError(f"Product {listing.product_id} not found.")
            recalc = calculate_recommended_price(
                PricingInput(
                    supplier_price_inr=float(prod.cost_price_inr),
                    shipping_cost_inr=(
                        float(prod.shipping_cost_inr)
                        if prod.shipping_cost_inr and float(prod.shipping_cost_inr) > 0
                        else None
                    ),
                )
            )
            final_price = Decimal(str(recalc.recommended_selling_price_inr))
        else:
            final_price = Decimal(str(new_price_inr))
        listing.listed_price_inr = final_price

    listing.is_price_alert_active = False
    _log(
        db,
        decision_type="resolve_price_alert",
        entity_type="listing",
        entity_id=listing.id,
        summary=(
            f"{'Approved' if approve_new_price else 'Dismissed'} price alert on listing #{listing.id}: "
            f"INR {old_price:.2f} -> INR {final_price:.2f}."
        ),
        output_data={
            "approved_new_price": approve_new_price,
            "old_price_inr": f"{old_price:.2f}",
            "new_price_inr": f"{final_price:.2f}",
        },
    )
    db.commit()
    return PriceAlertResolutionResult(
        listing_id=listing.id,
        product_id=listing.product_id,
        approved_new_price=approve_new_price,
        old_listed_price_inr=f"{old_price:.2f}",
        new_listed_price_inr=f"{final_price:.2f}",
        is_price_alert_active=False,
    )
