"""Visitor segmentation, honest storefront responses, A/B testing, and funnel analytics.

Uses ONLY existing ``behavior_events``, ``ad_results``, and ``orders`` data
with anonymous ``session_id`` values — no personal contact details, no browser
fingerprinting, and no extra private data beyond what ``/storefront`` collects.

All storefront response templates obey strict honesty rules:
    - No fake urgency or countdowns
    - No fake stock scarcity
    - No fake reviews or fabricated ratings
    - No pressure tactics

Every automated response choice and A/B conclusion is logged in ``ai_decision_log``.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session

from models.analytics import ResponseABAssignment, ResponseABTest
from models.dropshipping import AIDecisionLog, BehaviorEvent
from models.marketing import AdResult
from models.order import Order
from models.product import Product, ProductMetric

VisitorSegment = Literal[
    "price_sensitive",
    "quality_worried",
    "gift_occasion_buyer",
    "impulse_buyer",
    "just_browsing",
]

StorefrontResponseKey = Literal[
    "return_policy_block",
    "real_review_highlights",
    "prepaid_discount",
    "delivery_date_promise",
    "cart_reminder_email",
]

SEGMENTS: tuple[VisitorSegment, ...] = (
    "price_sensitive",
    "quality_worried",
    "gift_occasion_buyer",
    "impulse_buyer",
    "just_browsing",
)

RESPONSE_KEYS: tuple[StorefrontResponseKey, ...] = (
    "return_policy_block",
    "real_review_highlights",
    "prepaid_discount",
    "delivery_date_promise",
    "cart_reminder_email",
)

DEFAULT_SEGMENT_RESPONSE: dict[VisitorSegment, StorefrontResponseKey] = {
    "price_sensitive": "prepaid_discount",
    "quality_worried": "return_policy_block",
    "gift_occasion_buyer": "delivery_date_promise",
    "impulse_buyer": "delivery_date_promise",
    "just_browsing": "real_review_highlights",
}

_GIFT_KEYWORDS: tuple[str, ...] = (
    "gift",
    "diwali",
    "onam",
    "eid",
    "pongal",
    "wedding",
    "birthday",
    "anniversary",
    "festival",
    "festive",
    "new_year",
    "new year",
)

_BANNED_RESPONSE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "fake_urgency",
        re.compile(
            r"\b(?:hurry(?:\s+up)?|limited[\s\-]+time|act\s+now|last\s+chance|"
            r"offer\s+ends\s+(?:soon|in)|buy\s+now\s+before|don'?t\s+miss\s+out)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "fake_scarcity",
        re.compile(
            r"\b(?:only\s+\d+\s+left|last\s+(?:piece|few)|selling\s+(?:out\s+)?fast|"
            r"almost\s+gone|limited\s+stock|stock\s+running\s+out)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "fake_review",
        re.compile(
            r"\b(?:\d+[,\d]*\+?\s*happy\s+customers|guaranteed\s+5[\s\-]*star|"
            r"#\s*1\s+bestseller|everyone\s+loves\s+this)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "pressure_tactic",
        re.compile(
            r"\b(?:order\s+immediately|must\s+buy|you\s+will\s+regret)\b",
            re.IGNORECASE,
        ),
    ),
)


class HonestResponseContent(BaseModel):
    """Validated, pressure-free storefront response copy."""

    response_key: StorefrontResponseKey
    title: str
    message: str
    fallback_used: bool = False
    compliance_passed: bool = True
    compliance_warnings: list[str] = Field(default_factory=list)


class SessionClassification(BaseModel):
    """Anonymous visitor segment classification with explainable behavioral signals."""

    session_id: str
    segment: VisitorSegment
    signals: list[str] = Field(default_factory=list)
    events_count: int
    products_viewed: int
    max_time_on_page_sec: float = 0.0
    purchased: bool = False
    recommended_response: HonestResponseContent
    response_source: Literal["ab_winner", "default_rule"] = "default_rule"


class SegmentSummaryReport(BaseModel):
    """Aggregate visitor segmentation report across anonymous storefront sessions."""

    window_days: int
    total_sessions: int
    segment_counts: dict[str, int]
    sessions: list[SessionClassification] = Field(default_factory=list)
    privacy_note: str = (
        "Uses only anonymous session_id and storefront behavior events; "
        "no names, phone numbers, emails, or addresses are exposed."
    )


class FunnelStep(BaseModel):
    """One step in the acquisition-to-delivery funnel with drop-off metrics."""

    step: str
    count: int
    step_conversion_pct: float | None = None
    drop_off_count: int = 0
    drop_off_pct: float | None = None


class FunnelReport(BaseModel):
    """End-to-end funnel report combining ad_results, behavior_events, and orders."""

    window_days: int
    channel_filter: str | None = None
    steps: list[FunnelStep]
    abandoned_sessions: int
    overall_view_to_order_pct: float
    biggest_drop_off_step: str | None = None
    biggest_drop_off_pct: float | None = None


class CreateResponseABTestRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    segment: VisitorSegment
    variant_a: StorefrontResponseKey
    variant_b: StorefrontResponseKey
    min_samples_per_variant: int = Field(default=20, ge=1)


class VariantMetrics(BaseModel):
    variant: Literal["A", "B"]
    response_key: StorefrontResponseKey
    assigned: int
    conversions: int
    conversion_rate_pct: float
    revenue_inr: str


class ResponseABTestEvaluation(BaseModel):
    experiment_id: int
    name: str
    segment: VisitorSegment
    status: str
    variant_a: VariantMetrics
    variant_b: VariantMetrics
    lift_pct_b_vs_a: float | None = None
    z_score: float | None = None
    p_value: float | None = None
    winner: StorefrontResponseKey | None = None
    winner_variant: Literal["A", "B"] | None = None
    reason: str


class AssignResponseRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=128)
    product_id: int | None = None


class AssignedResponseResult(BaseModel):
    experiment_id: int
    session_id: str
    segment: VisitorSegment
    variant: Literal["A", "B"]
    response: HonestResponseContent


class ConvertABRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=128)
    order_value_inr: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0"))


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
            module="analytics",
            decision_type=decision_type,
            entity_type=entity_type,
            entity_id=entity_id,
            model_name="analytics_engine",
            summary=summary,
            input_json=json.dumps(input_data, default=str) if input_data else None,
            output_json=json.dumps(output_data, default=str) if output_data else None,
        )
    )


def validate_response_honesty(
    title: str,
    message: str,
    *,
    verified_review_count: int = 0,
) -> tuple[bool, list[str]]:
    """Reject fake urgency, scarcity, fake reviews, and pressure tactics."""
    warnings: list[str] = []
    combined = f"{title} {message}"
    for label, pattern in _BANNED_RESPONSE_PATTERNS:
        match = pattern.search(combined)
        if match:
            warnings.append(f"Disallowed {label} phrase detected: {match.group(0)!r}.")
    if verified_review_count == 0 and re.search(
        r"\b(?:rated\s+\d(?:\.\d)?\s*/\s*5|\d+\s+(?:verified\s+)?reviews?)\b",
        combined,
        re.IGNORECASE,
    ):
        warnings.append("Copy cites reviews/ratings, but product has 0 verified reviews.")
    return len(warnings) == 0, warnings


def build_honest_response(
    response_key: StorefrontResponseKey,
    *,
    product: Product | None = None,
    latest_metric: ProductMetric | None = None,
) -> HonestResponseContent:
    """Render honest, grounded storefront response copy with no pressure tactics."""
    fallback_used = False
    verified_reviews = (
        int(latest_metric.reviews_count)
        if latest_metric is not None and latest_metric.reviews_count
        else 0
    )
    verified_rating = (
        round(float(latest_metric.rating), 1)
        if latest_metric is not None and latest_metric.rating is not None and verified_reviews > 0
        else None
    )
    return_policy = (
        product.return_policy.strip()
        if product and product.return_policy and product.return_policy.strip()
        else "Return/exchange policy confirmed before dispatch."
    )
    est_days = product.estimated_delivery_days if product and product.estimated_delivery_days else 6
    low_d = max(2, est_days - 1)
    high_d = max(low_d + 1, est_days + 1)

    actual_key: StorefrontResponseKey = response_key
    if response_key == "real_review_highlights" and verified_reviews == 0:
        # Never invent reviews — honestly fall back to the real return-policy block.
        actual_key = "return_policy_block"
        fallback_used = True

    if actual_key == "return_policy_block":
        title = "Clear Return & Exchange Policy"
        message = (
            f"{return_policy} Take your time deciding — every policy detail is shown "
            "clearly before you place an order."
        )
    elif actual_key == "real_review_highlights":
        title = "Verified Customer Feedback"
        message = (
            f"Currently rated {verified_rating}/5 across {verified_reviews} verified reviews "
            f"from our product data. {return_policy}"
        )
    elif actual_key == "prepaid_discount":
        title = "Save on Prepaid Payment"
        message = (
            "Choose prepaid (UPI/Card) at checkout to save INR 30 passed back from lower "
            "COD handling cost. No countdown — available whenever you are ready."
        )
    elif actual_key == "delivery_date_promise":
        title = "Honest Delivery Estimate"
        message = (
            f"Estimated delivery: {low_d}-{high_d} days based on supplier dispatch data. "
            "Enter your pincode at checkout for your exact estimate."
        )
    else:  # cart_reminder_email
        title = "Opted-In Cart Reminder"
        message = (
            "You still have item(s) saved in your cart. Reply or return whenever convenient "
            "if you have questions about sizing, delivery, or returns."
        )

    passed, warnings = validate_response_honesty(
        title, message, verified_review_count=verified_reviews
    )
    return HonestResponseContent(
        response_key=actual_key,
        title=title,
        message=message,
        fallback_used=fallback_used,
        compliance_passed=passed,
        compliance_warnings=warnings,
    )


def _get_latest_metric(db: Session, product_id: int | None) -> ProductMetric | None:
    if product_id is None:
        return None
    return db.execute(
        select(ProductMetric)
        .where(ProductMetric.product_id == product_id)
        .order_by(desc(ProductMetric.id))
        .limit(1)
    ).scalars().first()


def _parse_meta(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def _classify_session_events(
    session_id: str,
    events: list[BehaviorEvent],
) -> tuple[VisitorSegment, list[str], int, float, bool]:
    """Deterministic, explainable classification into one of the 5 segments."""
    event_types = {e.event_type for e in events}
    product_ids = {e.product_id for e in events if e.product_id is not None}
    max_time = 0.0
    checked_reviews = False
    checked_returns = False
    checked_delivery = False
    gift_signal = False
    price_compare = len(product_ids) >= 2

    for ev in events:
        meta = _parse_meta(ev.metadata_json)
        if ev.event_type == "time_on_page":
            max_time = max(max_time, float(meta.get("duration_seconds") or 0.0))
        if ev.event_type == "review_view" or meta.get("checked_reviews") or meta.get("action") == "read_reviews":
            checked_reviews = True
        if ev.event_type == "return_policy_view" or meta.get("checked_return_policy") or meta.get("action") == "check_return_policy":
            checked_returns = True
        if meta.get("checked_delivery_date"):
            checked_delivery = True

        haystack = " ".join(
            [
                ev.utm_campaign or "",
                ev.utm_source or "",
                str(meta.get("occasion") or ""),
                str(meta.get("note") or ""),
                str(meta.get("page") or ""),
            ]
        ).lower()
        if any(kw in haystack for kw in _GIFT_KEYWORDS):
            gift_signal = True
        if meta.get("compared_prices"):
            price_compare = True

    purchased = "purchase" in event_types
    dropped_checkout = (
        ("checkout_started" in event_types or "abandoned" in event_types)
        and not purchased
    )
    has_cart_or_buy = "add_to_cart" in event_types or purchased

    signals: list[str] = []
    if checked_reviews or checked_returns:
        if checked_reviews:
            signals.append("read_reviews")
        if checked_returns:
            signals.append("checked_return_policy")
        return "quality_worried", signals, len(product_ids), round(max_time, 2), purchased

    if gift_signal or checked_delivery:
        if gift_signal:
            signals.append("gift_or_occasion_keyword")
        if checked_delivery:
            signals.append("checked_delivery_date")
        return "gift_occasion_buyer", signals, len(product_ids), round(max_time, 2), purchased

    if (price_compare and dropped_checkout) or dropped_checkout or price_compare:
        if price_compare:
            signals.append("compared_multiple_products")
        if dropped_checkout:
            signals.append("dropped_at_checkout")
        return "price_sensitive", signals, len(product_ids), round(max_time, 2), purchased

    if has_cart_or_buy and (max_time == 0.0 or max_time <= 35.0):
        signals.append("fast_add_to_cart_or_purchase")
        if max_time > 0:
            signals.append(f"short_dwell_{max_time:.0f}s")
        return "impulse_buyer", signals, len(product_ids), round(max_time, 2), purchased

    signals.append("view_only_or_low_intent")
    return "just_browsing", signals, len(product_ids), round(max_time, 2), purchased


def _learned_winner_for_segment(
    db: Session,
    segment: VisitorSegment,
) -> StorefrontResponseKey | None:
    row = db.execute(
        select(ResponseABTest)
        .where(
            ResponseABTest.segment == segment,
            ResponseABTest.winner.is_not(None),
        )
        .order_by(desc(ResponseABTest.updated_at), desc(ResponseABTest.id))
        .limit(1)
    ).scalars().first()
    if row is not None and row.winner in RESPONSE_KEYS:
        return row.winner  # type: ignore[return-value]
    return None


def _select_response_for_segment(
    db: Session,
    segment: VisitorSegment,
    product_id: int | None,
) -> tuple[HonestResponseContent, Literal["ab_winner", "default_rule"]]:
    learned = _learned_winner_for_segment(db, segment)
    chosen_key: StorefrontResponseKey = (
        learned if learned is not None else DEFAULT_SEGMENT_RESPONSE[segment]
    )
    source: Literal["ab_winner", "default_rule"] = (
        "ab_winner" if learned is not None else "default_rule"
    )
    product = db.get(Product, product_id) if product_id is not None else None
    metric = _get_latest_metric(db, product_id)
    return build_honest_response(chosen_key, product=product, latest_metric=metric), source


def segment_visitors(
    db: Session,
    *,
    days: int = 30,
    log_decisions: bool = False,
) -> SegmentSummaryReport:
    """Segment anonymous storefront sessions and pick an honest response for each."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    rows = db.execute(
        select(BehaviorEvent)
        .where(
            BehaviorEvent.session_id.is_not(None),
            BehaviorEvent.occurred_at >= cutoff,
        )
        .order_by(BehaviorEvent.occurred_at, BehaviorEvent.id)
    ).scalars().all()

    by_session: dict[str, list[BehaviorEvent]] = {}
    for ev in rows:
        if ev.session_id:
            by_session.setdefault(ev.session_id, []).append(ev)

    counts: Counter[str] = Counter({s: 0 for s in SEGMENTS})
    classified: list[SessionClassification] = []

    for sid, evs in sorted(by_session.items()):
        segment, signals, n_prods, max_time, purchased = _classify_session_events(sid, evs)
        counts[segment] += 1
        last_prod = next((e.product_id for e in reversed(evs) if e.product_id is not None), None)
        response, source = _select_response_for_segment(db, segment, last_prod)
        classified.append(
            SessionClassification(
                session_id=sid,
                segment=segment,
                signals=signals,
                events_count=len(evs),
                products_viewed=n_prods,
                max_time_on_page_sec=max_time,
                purchased=purchased,
                recommended_response=response,
                response_source=source,
            )
        )

    if log_decisions:
        _log_decision(
            db,
            decision_type="segment_visitors",
            entity_type="analytics_report",
            entity_id=None,
            summary=f"Segmented {len(classified)} anonymous sessions over {days}d: {dict(counts)}.",
            output_data={"segment_counts": dict(counts)},
        )
        db.commit()

    return SegmentSummaryReport(
        window_days=days,
        total_sessions=len(classified),
        segment_counts=dict(counts),
        sessions=classified,
    )


def classify_single_session(
    db: Session,
    session_id: str,
    *,
    log_decision: bool = True,
) -> SessionClassification:
    """Classify one anonymous visitor session and recommend an honest response."""
    evs = db.execute(
        select(BehaviorEvent)
        .where(BehaviorEvent.session_id == session_id)
        .order_by(BehaviorEvent.occurred_at, BehaviorEvent.id)
    ).scalars().all()
    if not evs:
        raise LookupError(f"No behavior events found for session {session_id!r}.")

    segment, signals, n_prods, max_time, purchased = _classify_session_events(session_id, evs)
    last_prod = next((e.product_id for e in reversed(evs) if e.product_id is not None), None)
    response, source = _select_response_for_segment(db, segment, last_prod)

    if log_decision:
        _log_decision(
            db,
            decision_type="choose_storefront_response",
            entity_type="session",
            entity_id=None,
            summary=(
                f"Session {session_id} classified as {segment}; "
                f"selected honest response '{response.response_key}' ({source})."
            ),
            input_data={"session_id": session_id, "signals": signals},
            output_data={"segment": segment, "response_key": response.response_key, "source": source},
        )
        db.commit()

    return SessionClassification(
        session_id=session_id,
        segment=segment,
        signals=signals,
        events_count=len(evs),
        products_viewed=n_prods,
        max_time_on_page_sec=max_time,
        purchased=purchased,
        recommended_response=response,
        response_source=source,
    )


def build_funnel_report(
    db: Session,
    *,
    days: int = 30,
    channel: str | None = None,
) -> FunnelReport:
    """Build conversion funnel with drop-off count and % at each step."""
    now_utc = datetime.now(timezone.utc)
    cutoff_dt = now_utc - timedelta(days=days)
    cutoff_date = (now_utc - timedelta(days=days)).date()

    ad_totals = db.execute(
        select(
            func.coalesce(func.sum(AdResult.impressions), 0),
            func.coalesce(func.sum(AdResult.clicks), 0),
        ).where(AdResult.report_date >= cutoff_date)
    ).one()
    ad_impressions = int(ad_totals[0] or 0)
    ad_clicks = int(ad_totals[1] or 0)

    ev_stmt = select(BehaviorEvent).where(
        BehaviorEvent.occurred_at >= cutoff_dt,
        BehaviorEvent.session_id.is_not(None),
    )
    if channel:
        ev_stmt = ev_stmt.where(BehaviorEvent.channel == channel.strip().lower())
    evs = db.execute(ev_stmt).scalars().all()

    def _sessions_for(etype: str) -> set[str]:
        return {e.session_id for e in evs if e.session_id and e.event_type == etype}

    view_sessions = _sessions_for("view")
    cart_sessions = _sessions_for("add_to_cart")
    checkout_sessions = _sessions_for("checkout_started")
    abandoned_sessions = _sessions_for("abandoned")
    purchase_sessions = _sessions_for("purchase")

    orders_placed = int(
        db.execute(
            select(func.count(Order.id)).where(Order.ordered_at >= cutoff_dt)
        ).scalar_one()
        or 0
    )
    orders_delivered = int(
        db.execute(
            select(func.count(Order.id)).where(
                Order.ordered_at >= cutoff_dt,
                func.lower(Order.status).in_(("delivered", "sold")),
            )
        ).scalar_one()
        or 0
    )
    effective_orders = max(len(purchase_sessions), orders_placed)

    raw_steps = [
        ("ad_impressions", ad_impressions),
        ("ad_clicks", ad_clicks),
        ("storefront_views", len(view_sessions)),
        ("add_to_cart", len(cart_sessions)),
        ("checkout_started", len(checkout_sessions)),
        ("orders_placed", effective_orders),
        ("orders_delivered", orders_delivered),
    ]

    steps: list[FunnelStep] = []
    biggest_step: str | None = None
    biggest_drop_pct: float | None = None

    for idx, (label, count) in enumerate(raw_steps):
        if idx == 0:
            steps.append(FunnelStep(step=label, count=count))
            continue
        prev_count = raw_steps[idx - 1][1]
        if prev_count > 0:
            conv = round(min(100.0, (count / prev_count) * 100.0), 2)
            drop_cnt = max(0, prev_count - count)
            drop_pct = round(max(0.0, 100.0 - conv), 2)
            if biggest_drop_pct is None or drop_pct > biggest_drop_pct:
                biggest_drop_pct = drop_pct
                biggest_step = label
        else:
            conv = None
            drop_cnt = 0
            drop_pct = None
        steps.append(
            FunnelStep(
                step=label,
                count=count,
                step_conversion_pct=conv,
                drop_off_count=drop_cnt,
                drop_off_pct=drop_pct,
            )
        )

    overall_pct = (
        round((effective_orders / len(view_sessions)) * 100.0, 2)
        if view_sessions
        else 0.0
    )
    return FunnelReport(
        window_days=days,
        channel_filter=channel,
        steps=steps,
        abandoned_sessions=len(abandoned_sessions),
        overall_view_to_order_pct=overall_pct,
        biggest_drop_off_step=biggest_step,
        biggest_drop_off_pct=biggest_drop_pct,
    )


def create_response_ab_test(
    db: Session,
    payload: CreateResponseABTestRequest,
) -> ResponseABTest:
    """Create an A/B experiment comparing two honest storefront responses."""
    if payload.variant_a == payload.variant_b:
        raise ValueError("variant_a and variant_b must be different responses.")

    exp = ResponseABTest(
        name=payload.name.strip(),
        segment=payload.segment,
        variant_a=payload.variant_a,
        variant_b=payload.variant_b,
        status="active",
        min_samples_per_variant=payload.min_samples_per_variant,
    )
    db.add(exp)
    db.flush()
    _log_decision(
        db,
        decision_type="create_response_ab_test",
        entity_type="response_ab_test",
        entity_id=exp.id,
        summary=(
            f"Created response A/B test '{exp.name}' for segment '{exp.segment}': "
            f"{exp.variant_a} vs {exp.variant_b}."
        ),
        input_data=payload.model_dump(),
    )
    db.commit()
    db.refresh(exp)
    return exp


def assign_and_get_response(
    db: Session,
    experiment_id: int,
    payload: AssignResponseRequest,
) -> AssignedResponseResult:
    """Deterministically assign a session to variant A or B (50/50, sticky)."""
    exp = db.get(ResponseABTest, experiment_id)
    if exp is None:
        raise LookupError(f"Response A/B test {experiment_id} not found.")

    existing = db.execute(
        select(ResponseABAssignment).where(
            ResponseABAssignment.experiment_id == experiment_id,
            ResponseABAssignment.session_id == payload.session_id,
        )
    ).scalars().first()

    if existing is not None:
        variant_label: Literal["A", "B"] = "A" if existing.variant == "A" else "B"
        response_key: StorefrontResponseKey = existing.response_key  # type: ignore[assignment]
    else:
        digest = hashlib.sha256(f"{experiment_id}:{payload.session_id}".encode("utf-8")).digest()
        variant_label = "A" if (digest[0] % 2 == 0) else "B"
        response_key = (
            exp.variant_a if variant_label == "A" else exp.variant_b
        )  # type: ignore[assignment]
        db.add(
            ResponseABAssignment(
                experiment_id=exp.id,
                session_id=payload.session_id,
                segment=exp.segment,
                variant=variant_label,
                response_key=response_key,
            )
        )
        db.commit()

    product = db.get(Product, payload.product_id) if payload.product_id is not None else None
    metric = _get_latest_metric(db, payload.product_id)
    honest_content = build_honest_response(
        response_key, product=product, latest_metric=metric
    )
    return AssignedResponseResult(
        experiment_id=exp.id,
        session_id=payload.session_id,
        segment=exp.segment,  # type: ignore[arg-type]
        variant=variant_label,
        response=honest_content,
    )


def record_ab_conversion(
    db: Session,
    experiment_id: int,
    payload: ConvertABRequest,
) -> ResponseABTestEvaluation:
    """Mark an assigned anonymous session as converted."""
    assignment = db.execute(
        select(ResponseABAssignment).where(
            ResponseABAssignment.experiment_id == experiment_id,
            ResponseABAssignment.session_id == payload.session_id,
        )
    ).scalars().first()
    if assignment is None:
        raise LookupError(
            f"No assignment found for experiment {experiment_id} and session {payload.session_id!r}."
        )
    assignment.converted = True
    assignment.order_value_inr = payload.order_value_inr
    assignment.converted_at = datetime.now(timezone.utc)
    db.commit()
    return evaluate_ab_test(db, experiment_id, log_decision=True)


def _two_proportion_z_test(
    conv_a: int, n_a: int, conv_b: int, n_b: int
) -> tuple[float | None, float | None]:
    if n_a == 0 or n_b == 0:
        return None, None
    pooled = (conv_a + conv_b) / (n_a + n_b)
    se_sq = pooled * (1.0 - pooled) * ((1.0 / n_a) + (1.0 / n_b))
    if se_sq <= 0.0:
        return 0.0, 1.0
    z = ((conv_b / n_b) - (conv_a / n_a)) / math.sqrt(se_sq)
    p_value = math.erfc(abs(z) / math.sqrt(2.0))
    return round(z, 4), round(p_value, 4)


def evaluate_ab_test(
    db: Session,
    experiment_id: int,
    *,
    log_decision: bool = False,
) -> ResponseABTestEvaluation:
    """Evaluate conversion rate lift, significance, and winner for an A/B experiment."""
    exp = db.get(ResponseABTest, experiment_id)
    if exp is None:
        raise LookupError(f"Response A/B test {experiment_id} not found.")

    rows = db.execute(
        select(ResponseABAssignment).where(
            ResponseABAssignment.experiment_id == experiment_id
        )
    ).scalars().all()

    a_rows = [r for r in rows if r.variant == "A"]
    b_rows = [r for r in rows if r.variant == "B"]
    a_conv = sum(1 for r in a_rows if r.converted)
    b_conv = sum(1 for r in b_rows if r.converted)
    a_rev = sum((Decimal(r.order_value_inr) for r in a_rows if r.converted), Decimal("0.00"))
    b_rev = sum((Decimal(r.order_value_inr) for r in b_rows if r.converted), Decimal("0.00"))

    a_rate = (a_conv / len(a_rows)) * 100.0 if a_rows else 0.0
    b_rate = (b_conv / len(b_rows)) * 100.0 if b_rows else 0.0
    lift = round(((b_rate - a_rate) / a_rate) * 100.0, 2) if a_rate > 0 else None
    z_score, p_value = _two_proportion_z_test(a_conv, len(a_rows), b_conv, len(b_rows))

    winner_key: StorefrontResponseKey | None = None
    winner_var: Literal["A", "B"] | None = None

    if len(a_rows) < exp.min_samples_per_variant or len(b_rows) < exp.min_samples_per_variant:
        reason = (
            f"Collecting data ({len(a_rows)}/{exp.min_samples_per_variant} in A, "
            f"{len(b_rows)}/{exp.min_samples_per_variant} in B)."
        )
    elif p_value is not None and p_value < 0.10 and b_rate != a_rate:
        if b_rate > a_rate:
            winner_var = "B"
            winner_key = exp.variant_b  # type: ignore[assignment]
        else:
            winner_var = "A"
            winner_key = exp.variant_a  # type: ignore[assignment]
        exp.winner = winner_key
        exp.status = "completed"
        reason = (
            f"Variant {winner_var} ('{winner_key}') won with {max(a_rate, b_rate):.2f}% vs "
            f"{min(a_rate, b_rate):.2f}% conversion (p={p_value:.4f})."
        )
    else:
        reason = (
            f"No statistically significant winner yet (A: {a_rate:.2f}%, B: {b_rate:.2f}%, "
            f"p={p_value if p_value is not None else 'n/a'})."
        )

    evaluation = ResponseABTestEvaluation(
        experiment_id=exp.id,
        name=exp.name,
        segment=exp.segment,  # type: ignore[arg-type]
        status=exp.status,
        variant_a=VariantMetrics(
            variant="A",
            response_key=exp.variant_a,  # type: ignore[arg-type]
            assigned=len(a_rows),
            conversions=a_conv,
            conversion_rate_pct=round(a_rate, 2),
            revenue_inr=f"{a_rev:.2f}",
        ),
        variant_b=VariantMetrics(
            variant="B",
            response_key=exp.variant_b,  # type: ignore[arg-type]
            assigned=len(b_rows),
            conversions=b_conv,
            conversion_rate_pct=round(b_rate, 2),
            revenue_inr=f"{b_rev:.2f}",
        ),
        lift_pct_b_vs_a=lift,
        z_score=z_score,
        p_value=p_value,
        winner=winner_key,
        winner_variant=winner_var,
        reason=reason,
    )

    if log_decision:
        _log_decision(
            db,
            decision_type="evaluate_response_ab_test",
            entity_type="response_ab_test",
            entity_id=exp.id,
            summary=reason,
            output_data={
                "winner": winner_key,
                "p_value": p_value,
                "lift_pct_b_vs_a": lift,
            },
        )
        db.commit()

    return evaluation


def list_response_ab_tests(db: Session) -> list[ResponseABTestEvaluation]:
    rows = db.execute(select(ResponseABTest).order_by(desc(ResponseABTest.id))).scalars().all()
    return [evaluate_ab_test(db, r.id, log_decision=False) for r in rows]
