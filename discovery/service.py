"""Core user-initiated discovery pipeline: intake, scoring, alerts, draft listing & learning."""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session

from config import get_settings
from discovery.telegram_client import TelegramBotClient
from models.discovery import DiscoveryCandidate, DiscoveryKeyword
from models.dropshipping import AIDecisionLog, Listing, Supplier, SupplierPriceHistory
from models.product import Product, ProductMetric
from pricing.engine import PricingInput, calculate_recommended_price
from services.content_generator import (
    DEFAULT_DELIVERY_INFO,
    DEFAULT_RETURN_POLICY,
    LLMCallable,
    generate_product_content_variants,
)
from services.product_scoring import (
    _smoothed_return_rate,
    build_product_features,
    compute_promotion_score,
    get_category_return_stats,
    get_discovery_feedback_stats,
    get_labeled_order_counts,
    score_rule_based,
)
from services.relevance import TrendFetcher, score_category_relevance
from services.suppliers import get_supplier_adapter

_TWO_DP = Decimal("0.01")
CandidateStatus = Literal["new", "scored", "alerted", "approved", "rejected", "listed"]
DecisionType = Literal["approve", "reject", "snooze"]


def _q2(val: Decimal | float) -> Decimal:
    return Decimal(str(val)).quantize(_TWO_DP, rounding=ROUND_HALF_UP)


def _slugify(text: str, suffix: int) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", (text or "").strip().lower()).strip("-")
    return f"{base or 'product'}-{suffix}"


class CandidateCreateRequest(BaseModel):
    """User-initiated candidate intake (manual paste or single-page Chrome extension)."""

    meesho_url: str | None = Field(default=None, max_length=500)
    name: str = Field(min_length=2, max_length=255)
    category: str = Field(min_length=1, max_length=100)
    supplier_price: float = Field(gt=0.0)
    rating: float | None = Field(default=None, ge=0.0, le=5.0)
    review_count: int = Field(default=0, ge=0)
    sizes: str | None = Field(default=None, max_length=255)
    image_url: str | None = Field(default=None, max_length=500)
    return_policy: str | None = Field(default=None, max_length=255)
    estimated_delivery_days: int | None = Field(default=None, ge=1, le=30)
    source: Literal["manual", "extension", "csv"] = "manual"


class CandidateDecisionRequest(BaseModel):
    decision: DecisionType
    reason: str | None = Field(default=None, max_length=500)
    snooze_days: int = Field(default=3, ge=1, le=30)
    language: str = "english"


class DiscoveryCandidateRead(BaseModel):
    id: int
    source: str
    meesho_url: str | None = None
    name: str
    category: str
    supplier_price_inr: float
    sizes: str | None = None
    rating: float | None = None
    review_count: int
    image_url: str | None = None
    return_policy: str | None = None
    estimated_delivery_days: int | None = None
    status: str
    snoozed_until: date | None = None
    recommended_price_inr: float | None = None
    expected_profit_inr: float | None = None
    gross_margin_pct: float | None = None
    promotion_score: float | None = None
    prob_sale: float | None = None
    prob_return: float | None = None
    season_score: float | None = None
    trend_score: float | None = None
    season_reason: str | None = None
    trend_reason: str | None = None
    return_risk_level: str | None = None
    score_reason: str | None = None
    auto_reject_reason: str | None = None
    alert_sent_at: str | None = None
    telegram_message_id: str | None = None
    decision: str | None = None
    decision_reason: str | None = None
    decided_at: str | None = None
    product_id: int | None = None
    listing_id: int | None = None
    ab_group_id: str | None = None


class DailyAlertDispatchResult(BaseModel):
    dry_run: bool
    telegram_enabled: bool
    daily_cap: int
    already_sent_today: int
    candidate_alerts_sent: int
    keyword_gap_alerts_sent: int
    skipped_due_to_cap: int
    candidate_ids: list[int] = Field(default_factory=list)
    keyword_ids: list[int] = Field(default_factory=list)
    messages: list[str] = Field(default_factory=list)


class CategoryFeedbackSummary(BaseModel):
    category: str
    approved: int
    rejected: int
    snoozed: int
    total_decisions: int
    approval_rate: float


class FeedbackLearningSummary(BaseModel):
    total_decisions: int
    approved_count: int
    rejected_count: int
    snoozed_count: int
    labeled_orders_count: int
    sale_orders_count: int
    return_orders_count: int
    by_category: list[CategoryFeedbackSummary] = Field(default_factory=list)


def _log_discovery(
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
            module="discovery",
            decision_type=decision_type,
            entity_type=entity_type,
            entity_id=entity_id,
            model_name="discovery_pipeline",
            summary=summary,
            output_json=json.dumps(output_data, default=str) if output_data else None,
        )
    )


def _serialize_candidate(row: DiscoveryCandidate) -> DiscoveryCandidateRead:
    return DiscoveryCandidateRead(
        id=row.id,
        source=row.source,
        meesho_url=row.meesho_url,
        name=row.name,
        category=row.category,
        supplier_price_inr=round(float(row.supplier_price_inr), 2),
        sizes=row.sizes,
        rating=row.rating,
        review_count=row.review_count,
        image_url=row.image_url,
        return_policy=row.return_policy,
        estimated_delivery_days=row.estimated_delivery_days,
        status=row.status,
        snoozed_until=row.snoozed_until,
        recommended_price_inr=float(row.recommended_price_inr) if row.recommended_price_inr is not None else None,
        expected_profit_inr=float(row.expected_profit_inr) if row.expected_profit_inr is not None else None,
        gross_margin_pct=row.gross_margin_pct,
        promotion_score=row.promotion_score,
        prob_sale=row.prob_sale,
        prob_return=row.prob_return,
        season_score=row.season_score,
        trend_score=row.trend_score,
        season_reason=row.season_reason,
        trend_reason=row.trend_reason,
        return_risk_level=row.return_risk_level,
        score_reason=row.score_reason,
        auto_reject_reason=row.auto_reject_reason,
        alert_sent_at=row.alert_sent_at.isoformat() if row.alert_sent_at else None,
        telegram_message_id=row.telegram_message_id,
        decision=row.decision,
        decision_reason=row.decision_reason,
        decided_at=row.decided_at.isoformat() if row.decided_at else None,
        product_id=row.product_id,
        listing_id=row.listing_id,
        ab_group_id=row.ab_group_id,
    )


def _return_risk_label(prob_return: float, threshold: float) -> str:
    if prob_return >= threshold:
        return "high"
    if prob_return >= max(0.20, threshold - 0.12):
        return "medium"
    return "low"


def create_candidate(
    db: Session,
    payload: CandidateCreateRequest,
    *,
    source_override: Literal["manual", "extension", "csv"] | None = None,
) -> DiscoveryCandidateRead:
    """Save a user-initiated candidate product (status='new') for scoring."""
    src = source_override or payload.source
    cand = DiscoveryCandidate(
        source=src,
        meesho_url=(payload.meesho_url or "").strip() or None,
        name=payload.name.strip(),
        category=payload.category.strip(),
        supplier_price_inr=_q2(payload.supplier_price),
        rating=round(payload.rating, 2) if payload.rating is not None else None,
        review_count=payload.review_count,
        sizes=(payload.sizes or "").strip() or None,
        image_url=(payload.image_url or "").strip() or None,
        return_policy=(payload.return_policy or "").strip() or None,
        estimated_delivery_days=payload.estimated_delivery_days,
        status="new",
    )
    db.add(cand)
    db.flush()

    # Mark any matching keywords for this category as having candidates.
    cat_key = cand.category.lower()
    keywords = db.execute(
        select(DiscoveryKeyword).where(
            func.lower(DiscoveryKeyword.category) == cat_key,
            DiscoveryKeyword.has_matching_candidates == False,  # noqa: E712
        )
    ).scalars().all()
    for kw in keywords:
        kw.has_matching_candidates = True

    _log_discovery(
        db,
        decision_type="intake_candidate",
        entity_type="discovery_candidate",
        entity_id=cand.id,
        summary=f"Added candidate #{cand.id} '{cand.name}' via {src} (supplier INR {cand.supplier_price_inr}).",
        output_data={"source": src, "category": cand.category, "supplier_price_inr": float(cand.supplier_price_inr)},
    )
    db.commit()
    db.refresh(cand)
    return _serialize_candidate(cand)


def import_candidates_from_csv(
    db: Session,
    content: bytes,
    *,
    supplier_code: str = "meesho",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Import CSV via the existing SupplierAdapter and mirror products into discovery_candidates."""
    adapter = get_supplier_adapter(supplier_code)
    result = adapter.import_products(db, content, dry_run=dry_run)
    mirrored_ids: list[int] = []
    if not dry_run:
        # Mirror newly imported/updated active products without duplicating existing candidate URLs/names.
        products = db.execute(select(Product).order_by(desc(Product.id)).limit(max(result.total_rows, 1))).scalars().all()
        for prod in products:
            existing = db.execute(
                select(DiscoveryCandidate).where(
                    DiscoveryCandidate.product_id == prod.id,
                    DiscoveryCandidate.source == "csv",
                )
            ).scalars().first()
            if existing is not None:
                continue
            metric = db.execute(
                select(ProductMetric)
                .where(ProductMetric.product_id == prod.id)
                .order_by(desc(ProductMetric.id))
            ).scalars().first()
            cand = DiscoveryCandidate(
                source="csv",
                meesho_url=prod.meesho_url,
                name=prod.title,
                category=prod.category or "general",
                supplier_price_inr=_q2(prod.cost_price_inr),
                rating=metric.rating if metric else None,
                review_count=metric.reviews_count if metric else 0,
                image_url=prod.image_url,
                return_policy=prod.return_policy,
                estimated_delivery_days=prod.estimated_delivery_days,
                status="new",
                product_id=prod.id,
            )
            db.add(cand)
            db.flush()
            mirrored_ids.append(cand.id)
        _log_discovery(
            db,
            decision_type="csv_intake",
            entity_type="discovery_candidate",
            entity_id=None,
            summary=f"CSV intake via '{supplier_code}' adapter mirrored {len(mirrored_ids)} candidate(s).",
            output_data={"mirrored_candidate_ids": mirrored_ids},
        )
        db.commit()
    return {
        "import_result": result.model_dump(),
        "mirrored_candidate_ids": mirrored_ids,
    }


def score_candidate(
    db: Session,
    candidate_id: int,
    *,
    as_of: date | None = None,
    trend_fetcher: TrendFetcher | None = None,
) -> DiscoveryCandidateRead:
    """Run pricing engine + product scoring + auto-reject rules on a single candidate."""
    settings = get_settings()
    cand = db.get(DiscoveryCandidate, candidate_id)
    if cand is None:
        raise LookupError(f"Discovery candidate {candidate_id} not found.")

    target_date = as_of or date.today()
    cat_stats = get_category_return_stats(db)
    feedback_stats = get_discovery_feedback_stats(db)
    cat_key = (cand.category or "").strip().lower()
    ret_cnt, tot_cnt = cat_stats.get(cat_key, (0, 0))
    cat_return_rate = _smoothed_return_rate(ret_cnt, tot_cnt)

    # Step 1: Pricing engine recommendation
    pricing = calculate_recommended_price(
        PricingInput(
            supplier_price_inr=float(cand.supplier_price_inr),
            expected_return_rate=cat_return_rate,
        )
    )

    # Step 2: Relevance engine (season + cached Google Trends)
    rel = score_category_relevance(
        db,
        cand.category,
        states=settings.discovery_default_states,
        as_of=target_date,
        trend_fetcher=trend_fetcher,
    )
    top_ev = rel.by_state[0].active_events[0] if (rel.by_state and rel.by_state[0].active_events) else None
    if top_ev is not None:
        if top_ev.phase == "active":
            season_reason = f"{top_ev.event_name} active now (season {rel.season_score:.0f}/100)."
        else:
            season_reason = f"{top_ev.event_name} in {top_ev.days_until_start} days (season {rel.season_score:.0f}/100)."
    else:
        season_reason = f"Baseline season demand ({rel.season_score:.0f}/100)."

    if rel.trend_score is not None:
        dir_text = rel.by_state[0].trend_direction if rel.by_state else "unknown"
        trend_reason = f"Google Trends {dir_text} at {rel.trend_score:.0f}/100."
    else:
        trend_reason = "Google Trends unavailable; neutral fallback used."

    # Step 3: Build transient Product/Metric objects and score with shared scoring model
    temp_prod = Product(
        title=cand.name,
        category=cand.category,
        cost_price_inr=_q2(cand.supplier_price_inr),
        selling_price_inr=_q2(pricing.recommended_selling_price_inr),
        shipping_cost_inr=Decimal(str(settings.dropship_default_shipping_inr)),
        estimated_delivery_days=cand.estimated_delivery_days,
        return_policy=cand.return_policy,
    )
    temp_metric = ProductMetric(
        rating=cand.rating,
        reviews_count=cand.review_count,
    )
    active_cats = Counter(
        (c or "").strip().lower()
        for c in db.execute(select(Product.category).where(Product.is_active == True)).scalars().all()  # noqa: E712
    )
    active_cats[cat_key] = max(active_cats.get(cat_key, 0), 1)

    feats = build_product_features(
        temp_prod,
        latest_metric=temp_metric,
        season_score=rel.season_score,
        trend_score=rel.trend_score,
        category_return_stats=cat_stats,
        category_counts=active_cats,
        estimated_delivery_days=cand.estimated_delivery_days,
        feedback_stats=feedback_stats,
    )
    _rule_score, prob_sale, prob_return, _bd = score_rule_based(feats)
    promo_score, _base, _pen, high_risk = compute_promotion_score(
        prob_sale,
        prob_return,
        pricing.margin_pct,
        expected_profit_inr=pricing.expected_profit_inr,
        supplier_price_stability=feats.supplier_price_stability,
        estimated_delivery_days=feats.estimated_delivery_days,
        feedback_approval_rate=feats.feedback_approval_rate,
        feedback_decision_count=feats.feedback_decision_count,
    )

    # Step 4: Auto-reject guardrails
    reject_reasons: list[str] = []
    if not pricing.recommend_listing or pricing.expected_profit_inr < settings.dropship_min_expected_profit_inr:
        reject_reasons.append(
            f"Expected profit INR {pricing.expected_profit_inr:.2f} is below minimum INR {settings.dropship_min_expected_profit_inr:.2f}"
        )
    if high_risk or prob_return >= settings.discovery_max_return_risk:
        reject_reasons.append(
            f"High return risk ({prob_return * 100:.1f}% >= {settings.discovery_max_return_risk * 100:.1f}%)"
        )
    if cand.rating is not None and cand.rating < settings.discovery_min_rating:
        reject_reasons.append(
            f"Rating {cand.rating:.1f}/5 is below minimum threshold {settings.discovery_min_rating:.1f}/5"
        )

    cand.recommended_price_inr = _q2(pricing.recommended_selling_price_inr)
    cand.expected_profit_inr = _q2(pricing.expected_profit_inr)
    cand.gross_margin_pct = round(pricing.margin_pct, 2)
    cand.promotion_score = promo_score
    cand.prob_sale = prob_sale
    cand.prob_return = prob_return
    cand.season_score = rel.season_score
    cand.trend_score = rel.trend_score
    cand.season_reason = season_reason
    cand.trend_reason = trend_reason
    cand.return_risk_level = _return_risk_label(prob_return, settings.discovery_max_return_risk)

    fb_note = ""
    if feats.feedback_decision_count > 0:
        fb_note = f" Past feedback: {feats.feedback_approval_rate * 100:.0f}% approval across {feats.feedback_decision_count} decision(s)."

    if reject_reasons:
        cand.status = "rejected"
        cand.auto_reject_reason = "; ".join(reject_reasons)
        cand.score_reason = f"Auto-rejected: {cand.auto_reject_reason}. {season_reason} {trend_reason}{fb_note}"
    else:
        if cand.status == "new":
            cand.status = "scored"
        cand.auto_reject_reason = None
        cand.score_reason = (
            f"Score {promo_score:.1f}/100 | Expected profit INR {pricing.expected_profit_inr:.2f} "
            f"at INR {pricing.recommended_selling_price_inr:.0f} ({pricing.margin_pct:.1f}% gross margin). "
            f"Return risk {cand.return_risk_level} ({prob_return * 100:.1f}%). "
            f"{season_reason} {trend_reason}{fb_note}"
        )

    _log_discovery(
        db,
        decision_type="score_candidate",
        entity_type="discovery_candidate",
        entity_id=cand.id,
        summary=cand.score_reason,
        output_data={
            "status": cand.status,
            "promotion_score": promo_score,
            "expected_profit_inr": pricing.expected_profit_inr,
            "prob_return": prob_return,
            "auto_reject_reason": cand.auto_reject_reason,
        },
    )
    db.commit()
    db.refresh(cand)
    return _serialize_candidate(cand)


def score_pending_candidates(
    db: Session,
    *,
    as_of: date | None = None,
    trend_fetcher: TrendFetcher | None = None,
) -> list[DiscoveryCandidateRead]:
    """Score all 'new' candidates in the queue."""
    rows = db.execute(
        select(DiscoveryCandidate)
        .where(DiscoveryCandidate.status == "new")
        .order_by(DiscoveryCandidate.id)
    ).scalars().all()
    return [
        score_candidate(db, r.id, as_of=as_of, trend_fetcher=trend_fetcher)
        for r in rows
    ]


def list_candidates(
    db: Session,
    *,
    status_filter: str | None = None,
    category: str | None = None,
    limit: int = 100,
) -> list[DiscoveryCandidateRead]:
    stmt = select(DiscoveryCandidate)
    if status_filter:
        stmt = stmt.where(DiscoveryCandidate.status == status_filter)
    if category:
        stmt = stmt.where(func.lower(DiscoveryCandidate.category) == category.strip().lower())
    stmt = stmt.order_by(
        desc(DiscoveryCandidate.promotion_score),
        desc(DiscoveryCandidate.id),
    ).limit(limit)
    rows = db.execute(stmt).scalars().all()
    return [_serialize_candidate(r) for r in rows]


def get_candidate(db: Session, candidate_id: int) -> DiscoveryCandidateRead:
    cand = db.get(DiscoveryCandidate, candidate_id)
    if cand is None:
        raise LookupError(f"Discovery candidate {candidate_id} not found.")
    return _serialize_candidate(cand)


def send_daily_alerts(
    db: Session,
    *,
    dry_run: bool | None = None,
    telegram_client: TelegramBotClient | None = None,
    as_of: date | None = None,
) -> DailyAlertDispatchResult:
    """Send top scored candidates (up to 5) & rising keyword-gap alerts within daily cap."""
    settings = get_settings()
    today = as_of or date.today()
    active_dry = settings.discovery_dry_run_default if dry_run is None else dry_run
    client = telegram_client or TelegramBotClient(dry_run_default=active_dry)

    day_start = datetime(today.year, today.month, today.day, tzinfo=timezone.utc)
    cand_sent_today = db.execute(
        select(func.count(DiscoveryCandidate.id)).where(
            DiscoveryCandidate.alert_sent_at >= day_start
        )
    ).scalar_one() or 0
    kw_sent_today = db.execute(
        select(func.count(DiscoveryKeyword.id)).where(
            DiscoveryKeyword.alerted_at >= day_start
        )
    ).scalar_one() or 0
    already_sent = int(cand_sent_today + kw_sent_today)
    remaining = max(0, settings.discovery_daily_alert_cap - already_sent)

    top_candidates = db.execute(
        select(DiscoveryCandidate)
        .where(
            DiscoveryCandidate.status == "scored",
            (DiscoveryCandidate.snoozed_until.is_(None))
            | (DiscoveryCandidate.snoozed_until <= today),
        )
        .order_by(desc(DiscoveryCandidate.promotion_score), DiscoveryCandidate.id)
        .limit(settings.discovery_top_candidates_limit)
    ).scalars().all()

    gap_keywords = db.execute(
        select(DiscoveryKeyword)
        .where(
            DiscoveryKeyword.generated_for_date == today,
            DiscoveryKeyword.has_matching_candidates == False,  # noqa: E712
            DiscoveryKeyword.alert_sent == False,  # noqa: E712
        )
        .order_by(desc(DiscoveryKeyword.demand_score))
    ).scalars().all()
    rising_gaps = [
        kw
        for kw in gap_keywords
        if (kw.trend_score or 0.0) >= settings.discovery_rising_trend_threshold
        or kw.trend_direction == "rising"
        or kw.season_score >= 70.0
    ]

    sent_cand_ids: list[int] = []
    sent_kw_ids: list[int] = []
    messages: list[str] = []
    skipped = 0
    now_utc = datetime.now(timezone.utc)

    for cand in top_candidates:
        if remaining <= 0:
            skipped += 1
            continue
        res = client.send_candidate_alert(cand, dry_run=active_dry)
        messages.append(f"Candidate #{cand.id}: {res.reason}")
        if res.sent:
            cand.status = "alerted"
            cand.alert_sent_at = now_utc
            cand.telegram_message_id = res.message_id
            sent_cand_ids.append(cand.id)
            remaining -= 1
            _log_discovery(
                db,
                decision_type="send_candidate_alert",
                entity_type="discovery_candidate",
                entity_id=cand.id,
                summary=f"Sent Telegram alert for candidate #{cand.id} '{cand.name}' (dry_run={active_dry}).",
                output_data={"dry_run": active_dry, "message_id": res.message_id},
            )

    for kw in rising_gaps:
        if remaining <= 0:
            skipped += 1
            continue
        res = client.send_keyword_gap_alert(kw, dry_run=active_dry)
        messages.append(f"Keyword #{kw.id}: {res.reason}")
        if res.sent:
            kw.alert_sent = True
            kw.alerted_at = now_utc
            sent_kw_ids.append(kw.id)
            remaining -= 1
            _log_discovery(
                db,
                decision_type="send_keyword_gap_alert",
                entity_type="discovery_keyword",
                entity_id=kw.id,
                summary=f"Sent rising trend gap alert for '{kw.keyword}' ({kw.state}, dry_run={active_dry}).",
                output_data={"dry_run": active_dry, "message_id": res.message_id},
            )

    db.commit()
    return DailyAlertDispatchResult(
        dry_run=active_dry,
        telegram_enabled=client.enabled,
        daily_cap=settings.discovery_daily_alert_cap,
        already_sent_today=already_sent,
        candidate_alerts_sent=len(sent_cand_ids),
        keyword_gap_alerts_sent=len(sent_kw_ids),
        skipped_due_to_cap=skipped,
        candidate_ids=sent_cand_ids,
        keyword_ids=sent_kw_ids,
        messages=messages,
    )


def _get_or_create_meesho_supplier(db: Session) -> Supplier:
    sup = db.execute(select(Supplier).where(Supplier.code == "meesho")).scalars().first()
    if sup is None:
        sup = Supplier(code="meesho", name="Meesho", adapter_type="csv", is_active=True)
        db.add(sup)
        db.flush()
    return sup


def _build_honest_draft_description(cand: DiscoveryCandidate, price: float) -> str:
    delivery = (
        f"Estimated delivery: {cand.estimated_delivery_days} days."
        if cand.estimated_delivery_days
        else DEFAULT_DELIVERY_INFO
    )
    ret_pol = cand.return_policy or DEFAULT_RETURN_POLICY
    sizes = f" Available sizes: {cand.sizes}." if cand.sizes else ""
    return f"{cand.name} ({cand.category}).{sizes} Price: INR {price:.2f}. {delivery} Return policy: {ret_pol}"


def handle_candidate_decision(
    db: Session,
    candidate_id: int,
    *,
    decision: DecisionType,
    reason: str | None = None,
    snooze_days: int = 3,
    language: str = "english",
    llm_callable: LLMCallable | None = None,
) -> DiscoveryCandidateRead:
    """Record Approve / Reject / Snooze decision; Approve creates a DRAFT listing only."""
    settings = get_settings()
    cand = db.get(DiscoveryCandidate, candidate_id)
    if cand is None:
        raise LookupError(f"Discovery candidate {candidate_id} not found.")

    now_utc = datetime.now(timezone.utc)
    cand.decision = decision
    cand.decision_reason = (reason or "").strip() or None
    cand.decided_at = now_utc
    cand.decision_count = (cand.decision_count or 0) + 1

    if decision == "reject":
        cand.status = "rejected"
        summary = f"Rejected candidate #{cand.id} '{cand.name}' (reason: {cand.decision_reason or 'manual reject'})."
    elif decision == "snooze":
        cand.snoozed_until = date.today() + timedelta(days=snooze_days)
        if cand.status == "new":
            cand.status = "scored"
        summary = (
            f"Snoozed candidate #{cand.id} '{cand.name}' until {cand.snoozed_until} "
            f"(reason: {cand.decision_reason or 'review later'})."
        )
    else:
        # Approve -> ensure Product + DRAFT Listing (NEVER live without explicit publish click).
        if cand.recommended_price_inr is None:
            score_candidate(db, cand.id)
            db.refresh(cand)
        price_val = float(cand.recommended_price_inr or cand.supplier_price_inr)
        cost_val = float(cand.supplier_price_inr)
        margin_inr = _q2(price_val - cost_val)
        margin_pct = round(((price_val - cost_val) / price_val) * 100.0, 2) if price_val > 0 else 0.0
        supplier = _get_or_create_meesho_supplier(db)

        prod = db.get(Product, cand.product_id) if cand.product_id else None
        if prod is None:
            prod = Product(
                sku=f"DISC-{cand.id}",
                meesho_url=cand.meesho_url,
                title=cand.name,
                description=_build_honest_draft_description(cand, price_val),
                category=cand.category,
                supplier_name="Meesho",
                image_url=cand.image_url,
                return_policy=cand.return_policy or DEFAULT_RETURN_POLICY,
                cost_price_inr=_q2(cost_val),
                selling_price_inr=_q2(price_val),
                margin_inr=margin_inr,
                margin_percent=margin_pct,
                shipping_cost_inr=_q2(settings.dropship_default_shipping_inr),
                stock_status="in_stock",
                estimated_delivery_days=cand.estimated_delivery_days,
                is_active=True,
            )
            db.add(prod)
            db.flush()
            if cand.rating is not None or cand.review_count > 0:
                db.add(
                    ProductMetric(
                        product_id=prod.id,
                        rating=cand.rating,
                        reviews_count=cand.review_count,
                        source=f"discovery_{cand.source}",
                    )
                )
            db.add(
                SupplierPriceHistory(
                    supplier_id=supplier.id,
                    product_id=prod.id,
                    supplier_price_inr=_q2(cost_val),
                    stock_status="in_stock",
                    estimated_delivery_days=cand.estimated_delivery_days,
                    source=f"discovery_{cand.source}",
                )
            )
            cand.product_id = prod.id

        # Generate honest title & description via content generator when available.
        if llm_callable is not None or settings.anthropic_api_key:
            try:
                gen = generate_product_content_variants(
                    db,
                    prod.id,
                    language=language,
                    delivery_info=(
                        f"Estimated delivery: {cand.estimated_delivery_days} days."
                        if cand.estimated_delivery_days
                        else DEFAULT_DELIVERY_INFO
                    ),
                    return_policy=cand.return_policy or DEFAULT_RETURN_POLICY,
                    llm_callable=llm_callable,
                )
                cand.ab_group_id = gen.ab_group_id
                if gen.variants:
                    first_v = gen.variants[0].content
                    prod.description = first_v.storefront_caption
            except Exception:  # noqa: BLE001 — keep draft creation resilient with honest fallback
                pass

        listing = db.get(Listing, cand.listing_id) if cand.listing_id else None
        if listing is None:
            listing = Listing(
                product_id=prod.id,
                supplier_id=supplier.id,
                storefront_slug=_slugify(prod.title, cand.id),
                listed_price_inr=_q2(price_val),
                status="draft",  # STRICT safety: draft only until owner clicks Publish!
            )
            db.add(listing)
            db.flush()
            cand.listing_id = listing.id

        cand.status = "approved"
        summary = (
            f"Approved candidate #{cand.id} '{cand.name}' -> created DRAFT listing #{listing.id} "
            f"at INR {price_val:.2f} (not live until explicit publish)."
        )

    _log_discovery(
        db,
        decision_type=f"decision_{decision}",
        entity_type="discovery_candidate",
        entity_id=cand.id,
        summary=summary,
        output_data={
            "decision": decision,
            "reason": cand.decision_reason,
            "status": cand.status,
            "listing_id": cand.listing_id,
        },
    )
    db.commit()
    db.refresh(cand)
    return _serialize_candidate(cand)


def publish_draft_listing(db: Session, candidate_id: int) -> DiscoveryCandidateRead:
    """Explicit final publish click: flips draft Listing to live ('listed')."""
    cand = db.get(DiscoveryCandidate, candidate_id)
    if cand is None:
        raise LookupError(f"Discovery candidate {candidate_id} not found.")
    if cand.listing_id is None:
        raise ValueError("Candidate must be approved (draft listing created) before publishing.")
    listing = db.get(Listing, cand.listing_id)
    if listing is None:
        raise LookupError(f"Draft listing {cand.listing_id} not found.")

    listing.status = "listed"
    cand.status = "listed"
    _log_discovery(
        db,
        decision_type="publish_listing",
        entity_type="listing",
        entity_id=listing.id,
        summary=f"Owner published listing #{listing.id} for candidate #{cand.id} '{cand.name}' at INR {listing.listed_price_inr}.",
        output_data={"listing_id": listing.id, "candidate_id": cand.id, "listed_price_inr": float(listing.listed_price_inr)},
    )
    db.commit()
    db.refresh(cand)
    return _serialize_candidate(cand)


def get_feedback_learning_summary(db: Session) -> FeedbackLearningSummary:
    """Aggregate approve/reject/snooze decisions + real labeled sales/return outcomes."""
    stats = get_discovery_feedback_stats(db)
    total_dec = sum(v[3] for v in stats.values())
    approved = sum(v[0] for v in stats.values())
    rejected = sum(v[1] for v in stats.values())
    snoozed = sum(v[2] for v in stats.values())
    labeled_orders, sale_orders, ret_orders = get_labeled_order_counts(db)

    by_cat = [
        CategoryFeedbackSummary(
            category=cat,
            approved=vals[0],
            rejected=vals[1],
            snoozed=vals[2],
            total_decisions=vals[3],
            approval_rate=vals[4],
        )
        for cat, vals in sorted(stats.items(), key=lambda kv: (-kv[1][3], kv[0]))
    ]
    return FeedbackLearningSummary(
        total_decisions=total_dec,
        approved_count=approved,
        rejected_count=rejected,
        snoozed_count=snoozed,
        labeled_orders_count=labeled_orders,
        sale_orders_count=sale_orders,
        return_orders_count=ret_orders,
        by_category=by_cat,
    )
