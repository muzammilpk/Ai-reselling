"""Meta Ads campaign orchestration, unit-economics guardrails, audiences, and optimization.

Integrates directly with:
    - ``services.content_generator`` (3 A/B creatives per product)
    - ``pricing.engine`` & ``orders`` (profit per order after fees & expected return loss)
    - ``models.dropshipping.BehaviorEvent`` (Pixel tracking, cart abandoners, buyer lookalikes)
    - ``services.channel_planner`` (feeds Meta Ads outcomes into Thompson Sampling)
    - ``models.dropshipping.AIDecisionLog`` (audits every single decision)

Safety defaults:
    - Dry-run mode is ON by default (``ADS_DRY_RUN_DEFAULT=true``).
    - Daily budgets above ``ADS_DAILY_BUDGET_CAP_INR`` require manual approval.
    - Winners scale up by at most ``20%`` per day.
    - Losing ads auto-pause when ``cost_per_purchase > profit_per_order`` after
      ``ADS_MIN_SPEND_BEFORE_PAUSE_INR``.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session

from ads.meta_client import MetaMarketingClient
from config import get_settings
from models.dropshipping import AIDecisionLog, BehaviorEvent, Listing
from models.marketing import AdCampaign, AdResult
from models.order import Order
from models.product import Product
from orders.service import compute_true_order_profit
from pricing.engine import calculate_expected_profit_breakdown
from services.channel_planner import ChannelResultCreate, log_channel_result
from services.content_generator import list_content_variants
from services.product_scoring import _smoothed_return_rate, get_category_return_stats

_TWO_DP = Decimal("0.01")
ObjectiveType = Literal["traffic", "sales"]
AudienceType = Literal["prospecting", "retargeting", "lookalike"]


def _q2(val: Decimal | float) -> Decimal:
    return Decimal(str(val)).quantize(_TWO_DP, rounding=ROUND_HALF_UP)


class AdCreativeSpec(BaseModel):
    content_post_id: int | None = None
    variant_label: str
    ad_headline: str
    ad_body: str
    image_url: str | None = None
    destination_url: str
    source: str = "content_generator"


class CreateCampaignRequest(BaseModel):
    product_id: int
    objective: ObjectiveType = "sales"
    daily_budget_inr: float | None = Field(default=None, gt=0.0)
    audience_type: AudienceType = "prospecting"
    name: str | None = None
    dry_run: bool | None = None
    start_date: date | None = None


class RecordAdResultRequest(BaseModel):
    report_date: date | None = None
    impressions: int = Field(default=0, ge=0)
    reach: int = Field(default=0, ge=0)
    clicks: int = Field(default=0, ge=0)
    conversions: int = Field(default=0, ge=0)
    spend_inr: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0"))
    revenue_inr: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0"))


class CampaignRead(BaseModel):
    id: int
    product_id: int | None = None
    platform: str
    external_campaign_id: str | None = None
    name: str
    objective: str | None = None
    audience_type: str | None = None
    status: str
    daily_budget_inr: str | None = None
    requires_approval: bool = False
    approved_at: str | None = None
    pixel_id: str | None = None
    dry_run: bool = True
    creatives: list[AdCreativeSpec] = Field(default_factory=list)
    decision_summary: str = ""


class AdResultRead(BaseModel):
    id: int
    campaign_id: int
    report_date: date
    impressions: int
    reach: int
    clicks: int
    conversions: int
    spend_inr: str
    revenue_inr: str
    roas: float | None = None
    ctr: float | None = None
    cpc_inr: str | None = None
    cost_per_purchase_inr: str | None = None
    fed_to_channel_planner: bool = True


class CampaignEconomics(BaseModel):
    product_id: int
    total_spend_inr: float
    total_purchases: int
    cost_per_purchase_inr: float | None = None
    profit_per_order_before_ad_inr: float
    net_profit_per_order_after_ad_inr: float | None = None
    profit_source: str


class OptimizationDecision(BaseModel):
    campaign_id: int
    action: Literal[
        "hold_insufficient_spend",
        "auto_pause",
        "scale_up",
        "scale_requires_approval",
        "hold_no_change",
    ]
    dry_run: bool
    old_status: str
    new_status: str
    old_daily_budget_inr: float
    proposed_daily_budget_inr: float
    new_daily_budget_inr: float
    requires_approval: bool = False
    economics: CampaignEconomics
    reason: str


class AudienceSegmentBuildResponse(BaseModel):
    audience_type: Literal["retargeting", "lookalike"]
    audience_id: str
    seed_count: int
    pixel_event_rule: str
    dry_run: bool
    campaign: CampaignRead


def _log_decision(
    db: Session,
    *,
    decision_type: str,
    entity_type: str,
    entity_id: int | None,
    summary: str,
    input_data: dict[str, Any] | None = None,
    output_data: dict[str, Any] | None = None,
) -> None:
    db.add(
        AIDecisionLog(
            module="ads",
            decision_type=decision_type,
            entity_type=entity_type,
            entity_id=entity_id,
            model_name="meta_ads_rules",
            summary=summary,
            input_json=json.dumps(input_data, default=str) if input_data else None,
            output_json=json.dumps(output_data, default=str) if output_data else None,
        )
    )


def _destination_url(product_id: int, campaign_tag: str, *, cart: bool = False) -> str:
    base = get_settings().storefront_base_url.rstrip("/")
    path = "/storefront/cart" if cart else f"/storefront/products/{product_id}"
    return f"{base}{path}?utm_source=meta&utm_medium=paid&utm_campaign={campaign_tag}"


def _resolve_three_creatives(
    db: Session,
    product: Product,
    campaign_tag: str,
    *,
    cart_landing: bool = False,
) -> list[AdCreativeSpec]:
    dest = _destination_url(product.id, campaign_tag, cart=cart_landing)
    variants = list_content_variants(db, product_id=product.id, limit=12)

    creatives: list[AdCreativeSpec] = []
    if variants:
        latest_group = variants[0].ab_group_id
        group_variants = [v for v in variants if v.ab_group_id == latest_group]
        group_variants.sort(key=lambda v: v.variant_label or "Z")
        for v in group_variants[:3]:
            creatives.append(
                AdCreativeSpec(
                    content_post_id=v.id,
                    variant_label=v.variant_label or "A",
                    ad_headline=v.content.ad_headline,
                    ad_body=v.content.ad_body,
                    image_url=product.image_url,
                    destination_url=dest,
                    source="content_generator",
                )
            )

    # Ensure exactly 3 creative slots using strictly grounded product facts if fewer exist.
    price = _q2(product.selling_price_inr)
    ret_policy = product.return_policy or "Return policy confirmed before dispatch"
    fallback_templates = (
        ("A", f"{product.title} — INR {price}", f"{product.title}. Price: INR {price}. {ret_policy}."),
        ("B", f"Explore {product.title}", f"View full details & delivery estimate for {product.title} (INR {price}). {ret_policy}."),
        ("C", f"INR {price} | {product.category or 'Storefront'}", f"Honest pricing: INR {price}. {ret_policy}. Order directly on our storefront."),
    )
    existing_labels = {c.variant_label for c in creatives}
    for label, headline, body in fallback_templates:
        if len(creatives) >= 3:
            break
        if label in existing_labels:
            continue
        creatives.append(
            AdCreativeSpec(
                content_post_id=None,
                variant_label=label,
                ad_headline=headline,
                ad_body=body,
                image_url=product.image_url,
                destination_url=dest,
                source="product_fact_fallback",
            )
        )
    return creatives[:3]


def _effective_dry_run(override: bool | None) -> bool:
    if override is not None:
        return override
    return get_settings().ads_dry_run_default


def _serialize_campaign(
    campaign: AdCampaign,
    *,
    dry_run: bool,
    decision_summary: str = "",
) -> CampaignRead:
    settings = get_settings()
    raw_creatives = json.loads(campaign.creatives_json) if campaign.creatives_json else []
    creatives = [AdCreativeSpec.model_validate(c) for c in raw_creatives]
    return CampaignRead(
        id=campaign.id,
        product_id=campaign.product_id,
        platform=campaign.platform,
        external_campaign_id=campaign.external_campaign_id,
        name=campaign.name,
        objective=campaign.objective,
        audience_type=campaign.audience_type,
        status=campaign.status,
        daily_budget_inr=(
            f"{_q2(campaign.daily_budget_inr):.2f}"
            if campaign.daily_budget_inr is not None
            else None
        ),
        requires_approval=campaign.requires_approval,
        approved_at=campaign.approved_at.isoformat() if campaign.approved_at else None,
        pixel_id=settings.meta_pixel_id,
        dry_run=dry_run,
        creatives=creatives,
        decision_summary=decision_summary,
    )


def create_meta_campaign(
    db: Session,
    payload: CreateCampaignRequest,
    *,
    meta_client: MetaMarketingClient | None = None,
    cart_landing: bool = False,
) -> CampaignRead:
    """Create a Meta traffic/sales campaign with 3 creatives & daily budget cap gate."""
    settings = get_settings()
    product = db.get(Product, payload.product_id)
    if product is None:
        raise LookupError(f"Product {payload.product_id} not found.")

    dry_run = _effective_dry_run(payload.dry_run)
    budget = (
        float(payload.daily_budget_inr)
        if payload.daily_budget_inr is not None
        else float(settings.ads_default_start_budget_inr)
    )
    cap = float(settings.ads_daily_budget_cap_inr)
    exceeds_cap = budget > cap

    campaign_tag = f"p{product.id}_{payload.audience_type}_{payload.objective}"
    campaign_name = payload.name or (
        f"{product.title} — {payload.audience_type.title()} ({payload.objective.title()})"
    )
    creatives = _resolve_three_creatives(db, product, campaign_tag, cart_landing=cart_landing)

    client = meta_client or MetaMarketingClient()
    meta_status = "PAUSED" if (exceeds_cap or dry_run) else "ACTIVE"
    meta_resp = client.create_campaign(
        name=campaign_name,
        objective=payload.objective,
        daily_budget_inr=budget,
        status=meta_status,
        dry_run=dry_run,
    )

    local_status = "pending_approval" if exceeds_cap else ("draft" if dry_run else "active")
    campaign = AdCampaign(
        product_id=product.id,
        platform="meta",
        external_campaign_id=str(meta_resp["id"]),
        name=campaign_name,
        objective=payload.objective,
        audience_type=payload.audience_type,
        status=local_status,
        daily_budget_inr=_q2(budget),
        requires_approval=exceeds_cap,
        creatives_json=json.dumps([c.model_dump() for c in creatives], ensure_ascii=False),
        start_date=payload.start_date or date.today(),
    )
    db.add(campaign)
    db.flush()

    if exceeds_cap:
        summary = (
            f"Campaign '{campaign_name}' budget INR {budget:.2f}/day exceeds cap "
            f"INR {cap:.2f}/day — held in pending_approval."
        )
        decision_type = "campaign_requires_approval"
    else:
        mode_note = " (dry-run)" if dry_run else ""
        summary = (
            f"Created Meta {payload.objective} campaign '{campaign_name}' at "
            f"INR {budget:.2f}/day with {len(creatives)} creatives{mode_note}."
        )
        decision_type = "create_campaign"

    _log_decision(
        db,
        decision_type=decision_type,
        entity_type="ad_campaign",
        entity_id=campaign.id,
        summary=summary,
        input_data=payload.model_dump(),
        output_data={
            "external_campaign_id": campaign.external_campaign_id,
            "status": local_status,
            "daily_budget_inr": budget,
            "cap_inr": cap,
            "dry_run": dry_run,
            "creatives_count": len(creatives),
        },
    )
    db.commit()
    db.refresh(campaign)
    return _serialize_campaign(campaign, dry_run=dry_run, decision_summary=summary)


def approve_ad_campaign(
    db: Session,
    campaign_id: int,
    *,
    dry_run: bool | None = None,
    meta_client: MetaMarketingClient | None = None,
) -> CampaignRead:
    """Manually approve a campaign (or budget increase) that exceeded the daily cap."""
    campaign = db.get(AdCampaign, campaign_id)
    if campaign is None:
        raise LookupError(f"Ad campaign {campaign_id} not found.")

    active_dry_run = _effective_dry_run(dry_run)
    campaign.requires_approval = False
    campaign.approved_at = datetime.now(timezone.utc)
    campaign.status = "draft" if active_dry_run else "active"

    if campaign.external_campaign_id:
        client = meta_client or MetaMarketingClient()
        client.update_campaign_status(
            campaign.external_campaign_id,
            status="PAUSED" if active_dry_run else "ACTIVE",
            dry_run=active_dry_run,
        )

    summary = f"Approved campaign #{campaign.id} ('{campaign.name}') at INR {campaign.daily_budget_inr}/day."
    _log_decision(
        db,
        decision_type="approve_campaign",
        entity_type="ad_campaign",
        entity_id=campaign.id,
        summary=summary,
        output_data={"status": campaign.status, "dry_run": active_dry_run},
    )
    db.commit()
    db.refresh(campaign)
    return _serialize_campaign(campaign, dry_run=active_dry_run, decision_summary=summary)


def record_ad_result(
    db: Session,
    campaign_id: int,
    payload: RecordAdResultRequest,
) -> AdResultRead:
    """Upsert daily performance in ``ad_results`` and feed Meta Ads into Thompson Sampling."""
    campaign = db.get(AdCampaign, campaign_id)
    if campaign is None:
        raise LookupError(f"Ad campaign {campaign_id} not found.")

    report_dt = payload.report_date or date.today()
    existing = db.execute(
        select(AdResult).where(
            AdResult.campaign_id == campaign_id,
            AdResult.report_date == report_dt,
        )
    ).scalars().first()

    roas = (
        round(float(payload.revenue_inr) / float(payload.spend_inr), 2)
        if payload.spend_inr > 0
        else None
    )
    ctr = (
        round(payload.clicks / payload.impressions, 4)
        if payload.impressions > 0
        else None
    )
    cpc = (
        _q2(payload.spend_inr / payload.clicks)
        if payload.clicks > 0
        else None
    )
    cpp = (
        _q2(payload.spend_inr / payload.conversions)
        if payload.conversions > 0
        else None
    )

    if existing is not None:
        existing.impressions = payload.impressions
        existing.reach = payload.reach
        existing.clicks = payload.clicks
        existing.conversions = payload.conversions
        existing.spend_inr = _q2(payload.spend_inr)
        existing.revenue_inr = _q2(payload.revenue_inr)
        existing.roas = roas
        existing.ctr = ctr
        existing.cpc_inr = cpc
        row = existing
    else:
        row = AdResult(
            campaign_id=campaign_id,
            report_date=report_dt,
            impressions=payload.impressions,
            reach=payload.reach,
            clicks=payload.clicks,
            conversions=payload.conversions,
            spend_inr=_q2(payload.spend_inr),
            revenue_inr=_q2(payload.revenue_inr),
            roas=roas,
            ctr=ctr,
            cpc_inr=cpc,
        )
        db.add(row)

    db.commit()
    db.refresh(row)

    # Feed real Meta Ads outcomes into the Thompson Sampling channel planner!
    category = "General"
    if campaign.product_id is not None:
        prod = db.get(Product, campaign.product_id)
        if prod and prod.category:
            category = prod.category

    log_channel_result(
        db,
        ChannelResultCreate(
            product_id=campaign.product_id,
            category=category,
            channel="meta_ads",
            report_date=report_dt,
            posts_count=1,
            impressions=payload.impressions,
            clicks=payload.clicks,
            chats=0,
            orders=payload.conversions,
            spend_inr=payload.spend_inr,
            revenue_inr=payload.revenue_inr,
        ),
    )

    return AdResultRead(
        id=row.id,
        campaign_id=row.campaign_id,
        report_date=row.report_date,
        impressions=row.impressions,
        reach=row.reach,
        clicks=row.clicks,
        conversions=row.conversions,
        spend_inr=f"{_q2(row.spend_inr):.2f}",
        revenue_inr=f"{_q2(row.revenue_inr):.2f}",
        roas=row.roas,
        ctr=row.ctr,
        cpc_inr=f"{_q2(row.cpc_inr):.2f}" if row.cpc_inr is not None else None,
        cost_per_purchase_inr=f"{cpp:.2f}" if cpp is not None else None,
        fed_to_channel_planner=True,
    )


def compute_campaign_economics(db: Session, campaign: AdCampaign) -> CampaignEconomics:
    """Compute cost per purchase and profit per order before/after ad cost."""
    assert campaign.product_id is not None
    product = db.get(Product, campaign.product_id)
    if product is None:
        raise LookupError(f"Product {campaign.product_id} not found.")

    totals = db.execute(
        select(
            func.coalesce(func.sum(AdResult.spend_inr), 0),
            func.coalesce(func.sum(AdResult.conversions), 0),
        ).where(AdResult.campaign_id == campaign.id)
    ).one()
    total_spend = float(totals[0] or 0)
    total_purchases = int(totals[1] or 0)

    # Also check Pixel purchase events in behavior_events as fallback if ad_results has 0 conversions.
    pixel_purchases = 0
    if total_purchases == 0:
        pixel_purchases = int(
            db.execute(
                select(func.count(BehaviorEvent.id)).where(
                    BehaviorEvent.product_id == product.id,
                    BehaviorEvent.event_type == "purchase",
                )
            ).scalar_one()
            or 0
        )
    effective_purchases = total_purchases if total_purchases > 0 else pixel_purchases
    cpp = round(total_spend / effective_purchases, 2) if effective_purchases > 0 else None

    # Use real average orders profit (before ad cost) when delivered/sold orders exist;
    # otherwise use the pricing engine's exact expected profit formula (before ad cost).
    delivered_orders = db.execute(
        select(Order).where(
            Order.product_id == product.id,
            func.lower(Order.status).in_(("delivered", "sold")),
        )
    ).scalars().all()

    if delivered_orders:
        profits_before_ad: list[float] = []
        for ord_row in delivered_orders:
            tp = compute_true_order_profit(db, ord_row.id)
            profits_before_ad.append(float(tp.true_profit_inr) + float(tp.ad_cost_inr))
        profit_before_ad = round(sum(profits_before_ad) / len(profits_before_ad), 2)
        source = "orders_true_profit"
    else:
        listing = db.execute(
            select(Listing).where(
                Listing.product_id == product.id,
                Listing.status == "listed",
            )
        ).scalars().first()
        sell_price = float(
            listing.listed_price_inr if listing else product.selling_price_inr
        )
        cat_stats = get_category_return_stats(db)
        cat_key = (product.category or "").strip().lower()
        ret_cnt, tot_cnt = cat_stats.get(cat_key, (0, 0))
        ret_rate = _smoothed_return_rate(ret_cnt, tot_cnt)
        bd = calculate_expected_profit_breakdown(
            selling_price_inr=sell_price,
            supplier_price_inr=float(product.cost_price_inr),
            shipping_cost_inr=(
                float(product.shipping_cost_inr)
                if product.shipping_cost_inr and float(product.shipping_cost_inr) > 0
                else None
            ),
            expected_return_rate=ret_rate,
            expected_ad_cost_inr=0.0,  # Profit before ad cost == break-even CPA
        )
        profit_before_ad = bd.expected_profit_inr
        source = "pricing_engine"

    net_after_ad = round(profit_before_ad - cpp, 2) if cpp is not None else None
    return CampaignEconomics(
        product_id=product.id,
        total_spend_inr=round(total_spend, 2),
        total_purchases=effective_purchases,
        cost_per_purchase_inr=cpp,
        profit_per_order_before_ad_inr=profit_before_ad,
        net_profit_per_order_after_ad_inr=net_after_ad,
        profit_source=source,
    )


def optimize_campaign(
    db: Session,
    campaign_id: int,
    *,
    dry_run: bool | None = None,
    meta_client: MetaMarketingClient | None = None,
) -> OptimizationDecision:
    """Apply auto-pause and +20%/day winner scaling rules, logging every decision."""
    settings = get_settings()
    campaign = db.get(AdCampaign, campaign_id)
    if campaign is None:
        raise LookupError(f"Ad campaign {campaign_id} not found.")

    active_dry_run = _effective_dry_run(dry_run)
    min_spend = float(settings.ads_min_spend_before_pause_inr)
    max_inc_pct = float(settings.ads_max_daily_budget_increase_pct)
    cap = float(settings.ads_daily_budget_cap_inr)

    econ = compute_campaign_economics(db, campaign)
    old_status = campaign.status
    old_budget = float(campaign.daily_budget_inr or settings.ads_default_start_budget_inr)
    client = meta_client or MetaMarketingClient()

    if econ.total_spend_inr < min_spend:
        action: OptimizationDecision.__annotations__["action"] = "hold_insufficient_spend"
        new_status = old_status
        proposed_budget = old_budget
        new_budget = old_budget
        req_approval = False
        reason = (
            f"Spend INR {econ.total_spend_inr:.2f} is below minimum pause threshold "
            f"INR {min_spend:.2f}; continuing test."
        )
    elif (
        econ.total_purchases == 0
        or (
            econ.cost_per_purchase_inr is not None
            and econ.cost_per_purchase_inr > econ.profit_per_order_before_ad_inr
        )
    ):
        action = "auto_pause"
        new_status = "paused"
        proposed_budget = old_budget
        new_budget = old_budget
        req_approval = False
        cpp_label = (
            f"INR {econ.cost_per_purchase_inr:.2f}"
            if econ.cost_per_purchase_inr is not None
            else "no purchases"
        )
        reason = (
            f"Auto-paused: cost per purchase ({cpp_label}) exceeds break-even "
            f"profit per order (INR {econ.profit_per_order_before_ad_inr:.2f}) "
            f"after INR {econ.total_spend_inr:.2f} spend."
        )
        if not active_dry_run:
            campaign.status = "paused"
        if campaign.external_campaign_id:
            client.update_campaign_status(
                campaign.external_campaign_id,
                status="PAUSED",
                dry_run=active_dry_run,
            )
    else:
        proposed_budget = round(old_budget * (1.0 + max_inc_pct / 100.0), 2)
        if proposed_budget > cap:
            action = "scale_requires_approval"
            new_status = old_status
            new_budget = old_budget
            req_approval = True
            reason = (
                f"Winner! CPP INR {econ.cost_per_purchase_inr:.2f} <= profit/order "
                f"INR {econ.profit_per_order_before_ad_inr:.2f}. Proposed +{max_inc_pct:.0f}% "
                f"budget (INR {proposed_budget:.2f}/day) exceeds cap INR {cap:.2f}/day; approval required."
            )
            if not active_dry_run:
                campaign.requires_approval = True
        else:
            action = "scale_up"
            new_status = old_status
            new_budget = proposed_budget
            req_approval = False
            reason = (
                f"Winner! CPP INR {econ.cost_per_purchase_inr:.2f} <= profit/order "
                f"INR {econ.profit_per_order_before_ad_inr:.2f}. Raising budget by "
                f"{max_inc_pct:.0f}% (INR {old_budget:.2f} -> INR {proposed_budget:.2f}/day)."
            )
            if not active_dry_run:
                campaign.daily_budget_inr = _q2(proposed_budget)
            if campaign.external_campaign_id:
                client.update_daily_budget(
                    campaign.external_campaign_id,
                    daily_budget_inr=proposed_budget,
                    dry_run=active_dry_run,
                )

    decision = OptimizationDecision(
        campaign_id=campaign.id,
        action=action,
        dry_run=active_dry_run,
        old_status=old_status,
        new_status=new_status,
        old_daily_budget_inr=round(old_budget, 2),
        proposed_daily_budget_inr=round(proposed_budget, 2),
        new_daily_budget_inr=round(new_budget, 2),
        requires_approval=req_approval,
        economics=econ,
        reason=reason,
    )
    _log_decision(
        db,
        decision_type=f"optimize_{action}",
        entity_type="ad_campaign",
        entity_id=campaign.id,
        summary=reason,
        output_data=decision.model_dump(),
    )
    db.commit()
    return decision


def build_retargeting_campaign(
    db: Session,
    product_id: int,
    *,
    lookback_days: int = 14,
    daily_budget_inr: float | None = None,
    dry_run: bool | None = None,
    meta_client: MetaMarketingClient | None = None,
) -> AudienceSegmentBuildResponse:
    """Retarget cart abandoners from ``behavior_events`` (no purchase after cart/checkout)."""
    active_dry_run = _effective_dry_run(dry_run)
    cutoff = datetime.now(timezone.utc) - timedelta(days=lookback_days)

    cart_sessions = set(
        db.execute(
            select(BehaviorEvent.session_id).where(
                BehaviorEvent.session_id.is_not(None),
                BehaviorEvent.event_type.in_(("add_to_cart", "checkout_started", "abandoned")),
                BehaviorEvent.occurred_at >= cutoff,
            )
        ).scalars().all()
    )
    bought_sessions = set(
        db.execute(
            select(BehaviorEvent.session_id).where(
                BehaviorEvent.session_id.is_not(None),
                BehaviorEvent.event_type == "purchase",
                BehaviorEvent.occurred_at >= cutoff,
            )
        ).scalars().all()
    )
    abandoner_sessions = sorted(s for s in (cart_sessions - bought_sessions) if s)

    client = meta_client or MetaMarketingClient()
    rule = {
        "inclusions": {
            "event": ["AddToCart", "InitiateCheckout"],
            "retention_seconds": lookback_days * 86400,
        },
        "exclusions": {"event": ["Purchase"]},
    }
    aud = client.create_custom_audience(
        name=f"Cart Abandoners ({lookback_days}d) — P{product_id}",
        description=f"{len(abandoner_sessions)} sessions without purchase in last {lookback_days} days.",
        rule=rule,
        dry_run=active_dry_run,
    )
    campaign = create_meta_campaign(
        db,
        CreateCampaignRequest(
            product_id=product_id,
            objective="sales",
            daily_budget_inr=daily_budget_inr,
            audience_type="retargeting",
            name=f"Retargeting Cart Abandoners — P{product_id}",
            dry_run=active_dry_run,
        ),
        meta_client=client,
        cart_landing=True,
    )
    _log_decision(
        db,
        decision_type="build_retargeting_audience",
        entity_type="ad_campaign",
        entity_id=campaign.id,
        summary=(
            f"Built cart-abandoner retargeting audience ({len(abandoner_sessions)} sessions, "
            f"{lookback_days}d window) for campaign #{campaign.id}."
        ),
        output_data={"audience_id": aud["id"], "seed_count": len(abandoner_sessions)},
    )
    db.commit()
    return AudienceSegmentBuildResponse(
        audience_type="retargeting",
        audience_id=str(aud["id"]),
        seed_count=len(abandoner_sessions),
        pixel_event_rule="AddToCart/InitiateCheckout AND NOT Purchase",
        dry_run=active_dry_run,
        campaign=campaign,
    )


def build_lookalike_campaign(
    db: Session,
    product_id: int,
    *,
    country: str = "IN",
    ratio: float = 0.01,
    daily_budget_inr: float | None = None,
    dry_run: bool | None = None,
    meta_client: MetaMarketingClient | None = None,
) -> AudienceSegmentBuildResponse:
    """Create a Meta lookalike audience seeded from storefront buyers."""
    active_dry_run = _effective_dry_run(dry_run)
    buyer_sessions = set(
        db.execute(
            select(BehaviorEvent.session_id).where(
                BehaviorEvent.session_id.is_not(None),
                BehaviorEvent.event_type == "purchase",
            )
        ).scalars().all()
    )
    order_customers = set(
        db.execute(select(Order.customer_id).distinct()).scalars().all()
    )
    seed_count = len(buyer_sessions | {f"cust_{cid}" for cid in order_customers})

    client = meta_client or MetaMarketingClient()
    origin_aud = client.create_custom_audience(
        name=f"Buyers Seed — P{product_id}",
        description=f"{seed_count} buyers from Pixel Purchase events and orders.",
        rule={"inclusions": {"event": ["Purchase"]}},
        dry_run=active_dry_run,
    )
    lal_aud = client.create_lookalike_audience(
        name=f"{int(ratio * 100)}% Lookalike Buyers ({country}) — P{product_id}",
        origin_audience_id=str(origin_aud["id"]),
        country=country,
        ratio=ratio,
        dry_run=active_dry_run,
    )
    campaign = create_meta_campaign(
        db,
        CreateCampaignRequest(
            product_id=product_id,
            objective="traffic",
            daily_budget_inr=daily_budget_inr,
            audience_type="lookalike",
            name=f"Lookalike {int(ratio * 100)}% Buyers — P{product_id}",
            dry_run=active_dry_run,
        ),
        meta_client=client,
    )
    _log_decision(
        db,
        decision_type="build_lookalike_audience",
        entity_type="ad_campaign",
        entity_id=campaign.id,
        summary=(
            f"Built {int(ratio * 100)}% {country} lookalike audience from {seed_count} buyers "
            f"for campaign #{campaign.id}."
        ),
        output_data={"audience_id": lal_aud["id"], "seed_count": seed_count},
    )
    db.commit()
    return AudienceSegmentBuildResponse(
        audience_type="lookalike",
        audience_id=str(lal_aud["id"]),
        seed_count=seed_count,
        pixel_event_rule=f"Lookalike({int(ratio * 100)}%, {country}) from Purchase seed",
        dry_run=active_dry_run,
        campaign=campaign,
    )


def list_campaigns(db: Session, *, limit: int = 50) -> list[CampaignRead]:
    rows = db.execute(
        select(AdCampaign).order_by(desc(AdCampaign.id)).limit(max(limit, 1))
    ).scalars().all()
    dry = get_settings().ads_dry_run_default
    return [_serialize_campaign(c, dry_run=dry) for c in rows]


def list_decision_logs(
    db: Session,
    *,
    module: str | None = "ads",
    limit: int = 100,
) -> list[dict[str, Any]]:
    stmt = select(AIDecisionLog).order_by(desc(AIDecisionLog.id))
    if module:
        stmt = stmt.where(AIDecisionLog.module == module)
    rows = db.execute(stmt.limit(max(limit, 1))).scalars().all()
    return [
        {
            "id": r.id,
            "module": r.module,
            "decision_type": r.decision_type,
            "entity_type": r.entity_type,
            "entity_id": r.entity_id,
            "model_name": r.model_name,
            "summary": r.summary,
            "created_at": r.created_at.isoformat() if r.created_at else "",
        }
        for r in rows
    ]
