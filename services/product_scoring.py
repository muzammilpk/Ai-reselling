"""Product scoring and weekly promotion ranking (rule-based + XGBoost).

Uses 11 dropshipping features per product:
    1. margin_percent           — gross profit margin % of selling price
    2. rating                   — latest product rating (0-5)
    3. review_count             — latest review count
    4. season_score             — Indian festival/season score (0-100)
    5. trend_score              — cached Google Trends score (0-100)
    6. price_band               — budget / sweet_spot / mid / premium
    7. category_return_rate     — Bayesian-smoothed return+RTO rate from own orders
    8. competition_proxy        — 0-1 proxy from catalog density & review saturation
    9. expected_profit_inr      — expected net profit after fees, ad cost, and return loss
   10. supplier_price_stability — 0-1 stability score from supplier_price_history
   11. estimated_delivery_days  — estimated shipping days (lower improves conversion/RTO)

Starts with an explainable weighted rule-based score and switches to an
XGBoost model (trained on real order outcomes: delivered/sold vs returned/RTO)
once at least ``min_training_orders`` (default: 200) labeled orders exist.

No scraping is performed.
"""

from __future__ import annotations

import json
import math
from collections import Counter
from collections.abc import Sequence
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import numpy as np
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from config import get_settings
from models.discovery import DiscoveryCandidate
from models.dropshipping import SupplierPriceHistory
from models.marketing import AdCampaign, AdResult
from models.order import Order
from models.product import Product, ProductMetric
from pricing.engine import calculate_expected_profit_breakdown
from services.relevance import (
    IndianCalendar,
    TrendFetcher,
    load_calendar,
    score_category_relevance,
)

# Order status groupings for ML training labels (sold/delivered vs returned/RTO).
SALE_STATUSES: frozenset[str] = frozenset({"delivered", "sold"})
RETURN_STATUSES: frozenset[str] = frozenset({"returned", "rto"})
LABELED_STATUSES: frozenset[str] = SALE_STATUSES | RETURN_STATUSES

# Feature vector order fed to XGBoost (category_return_rate stays at index 6).
FEATURE_NAMES: tuple[str, ...] = (
    "margin_percent",
    "rating",
    "log_review_count",
    "season_score",
    "trend_score",
    "price_band_code",
    "category_return_rate",
    "competition_proxy",
    "expected_profit_inr",
    "supplier_price_stability",
    "estimated_delivery_days",
    "feedback_approval_rate",
)

# Weighted rule-based model weights (positive drivers vs penalties).
RULE_WEIGHTS: dict[str, float] = {
    "margin_percent": 0.14,
    "expected_profit_inr": 0.16,
    "rating": 0.12,
    "review_count": 0.08,
    "season_score": 0.15,
    "trend_score": 0.11,
    "price_band": 0.06,
    "supplier_price_stability": 0.10,
    "estimated_delivery_days": 0.08,
    "competition_proxy": -0.12,
    "category_return_rate": -0.30,
}

DEFAULT_DELIVERY_DAYS: int = 6
DEFAULT_PRICE_STABILITY: float = 0.85

# Bayesian smoothing prior for category return rate when order counts are low.
DEFAULT_RETURN_PRIOR_RATE: float = 0.15
DEFAULT_RETURN_PRIOR_WEIGHT: float = 5.0

# High return-risk threshold used for extra penalty and flagging.
HIGH_RETURN_RISK_THRESHOLD: float = 0.35

PriceBandName = Literal["budget", "sweet_spot", "mid", "premium"]

_PRICE_BAND_CODE: dict[PriceBandName, float] = {
    "budget": 0.0,
    "sweet_spot": 1.0,
    "mid": 2.0,
    "premium": 3.0,
}

_PRICE_BAND_DESIRABILITY: dict[PriceBandName, float] = {
    "budget": 0.80,
    "sweet_spot": 1.00,
    "mid": 0.70,
    "premium": 0.45,
}

_PRICE_BAND_RETURN_ADJ: dict[PriceBandName, float] = {
    "budget": -0.02,
    "sweet_spot": 0.00,
    "mid": 0.05,
    "premium": 0.12,
}

_SALE_MODEL_FILENAME = "sale_model.json"
_RETURN_MODEL_FILENAME = "return_model.json"
_METADATA_FILENAME = "metadata.json"


class ProductFeatures(BaseModel):
    """Engineered feature vector for a single product."""

    margin_percent: float
    rating: float
    rating_imputed: bool = False
    review_count: int
    season_score: float
    trend_score: float
    trend_imputed: bool = False
    price_inr: float
    price_band: PriceBandName
    price_band_code: float
    category_return_rate: float
    raw_category_return_rate: float | None = None
    category_order_count: int = 0
    competition_proxy: float
    expected_profit_inr: float = 0.0
    payment_fee_inr: float = 0.0
    cod_handling_cost_inr: float = 30.0
    ad_cost_inr: float = 60.0
    expected_return_loss_inr: float = 0.0
    recommend_listing: bool = True
    supplier_price_stability: float = DEFAULT_PRICE_STABILITY
    price_stability_imputed: bool = True
    estimated_delivery_days: int = DEFAULT_DELIVERY_DAYS
    delivery_imputed: bool = True
    feedback_approval_rate: float = 0.5
    feedback_decision_count: int = 0


class FeatureContribution(BaseModel):
    """One feature's contribution to the weighted rule-based score."""

    feature: str
    raw_value: str | float | int
    normalized: float
    weight: float
    points: float
    note: str


class ScoreBreakdown(BaseModel):
    """Transparent explanation of how a product's scores were computed."""

    rule_score: float
    base_score: float
    return_penalty: float
    contributions: list[FeatureContribution] = Field(default_factory=list)


class ScoredProduct(BaseModel):
    """Ranked promotion recommendation with probabilities and explanation."""

    rank: int = 0
    product_id: int
    title: str
    category: str | None = None
    selling_price_inr: str
    margin_inr: str
    margin_percent: float
    model_mode: Literal["rule_based", "xgboost"]
    promotion_score: float = Field(ge=0.0, le=100.0)
    rule_score: float = Field(ge=0.0, le=100.0)
    prob_sale: float = Field(ge=0.0, le=1.0)
    prob_return: float = Field(ge=0.0, le=1.0)
    high_return_risk: bool
    reason: str
    features: ProductFeatures
    score_breakdown: ScoreBreakdown


class WeeklyRecommendationsResponse(BaseModel):
    """Response payload for weekly promotion recommendations."""

    as_of: date
    states: list[str]
    model_mode: Literal["rule_based", "xgboost"]
    labeled_order_count: int
    min_training_orders: int
    total_candidates: int
    recommendations: list[ScoredProduct] = Field(default_factory=list)


class TrainingResult(BaseModel):
    """Outcome of attempting to train the XGBoost product scoring models."""

    trained: bool
    model_mode: Literal["rule_based", "xgboost"]
    labeled_order_count: int
    min_training_orders: int
    orders_needed: int
    sale_count: int = 0
    return_count: int = 0
    message: str
    metrics: dict[str, float] = Field(default_factory=dict)
    trained_at: str | None = None
    model_dir: str | None = None


class ScoringStatusResponse(BaseModel):
    """Current readiness and metadata for the product scoring subsystem."""

    active_mode: Literal["rule_based", "xgboost"]
    labeled_order_count: int
    sale_count: int
    return_count: int
    min_training_orders: int
    orders_needed: int
    xgb_model_ready: bool
    rule_weights: dict[str, float]
    trained_at: str | None = None
    training_metrics: dict[str, float] = Field(default_factory=dict)


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _resolve_model_dir(model_dir: str | Path | None = None) -> Path:
    if model_dir is not None:
        return Path(model_dir)
    configured = Path(get_settings().scoring_model_dir)
    if not configured.is_absolute():
        configured = Path(__file__).resolve().parent.parent / configured
    return configured


def classify_price_band(price_inr: float) -> PriceBandName:
    """Bucket an INR selling price into Meesho reselling price bands."""
    if price_inr < 300.0:
        return "budget"
    if price_inr < 700.0:
        return "sweet_spot"
    if price_inr < 1300.0:
        return "mid"
    return "premium"


def _compute_margin_values(product: Product) -> tuple[Decimal, float]:
    selling = Decimal(product.selling_price_inr)
    cost = Decimal(product.cost_price_inr)
    margin_inr = (
        Decimal(product.margin_inr)
        if product.margin_inr is not None
        else (selling - cost)
    )
    if product.margin_percent is not None:
        margin_pct = float(product.margin_percent)
    elif selling > 0:
        margin_pct = float((margin_inr / selling) * Decimal("100"))
    else:
        margin_pct = 0.0
    return margin_inr.quantize(Decimal("0.01")), round(margin_pct, 2)


def compute_competition_proxy(
    category_product_count: int,
    review_count: int,
) -> float:
    """Compute a 0-1 proxy for competition from catalog density and review saturation.

    - ``density_proxy`` rises as more active products share the same category
      in the user's catalog (saturates at 11+ products).
    - ``review_saturation`` rises logarithmically with review count
      (0 reviews -> 0.0, 100 -> 0.5, 10,000+ -> 1.0).
    """
    density_proxy = _clamp((max(category_product_count, 1) - 1) / 10.0, 0.0, 1.0)
    review_saturation = _clamp(math.log10(max(review_count, 0) + 1) / 4.0, 0.0, 1.0)
    return round(0.60 * density_proxy + 0.40 * review_saturation, 4)


def _smoothed_return_rate(
    returns: int,
    total: int,
    *,
    prior_rate: float = DEFAULT_RETURN_PRIOR_RATE,
    prior_weight: float = DEFAULT_RETURN_PRIOR_WEIGHT,
) -> float:
    rate = (returns + prior_rate * prior_weight) / (total + prior_weight)
    return round(_clamp(rate, 0.0, 1.0), 4)


def get_category_return_stats(db: Session) -> dict[str, tuple[int, int]]:
    """Return ``{normalized_category: (return_and_rto_count, total_labeled_count)}``."""
    rows = db.execute(
        select(Product.category, Order.status)
        .join(Product, Order.product_id == Product.id)
        .where(func.lower(Order.status).in_(LABELED_STATUSES))
    ).all()

    counts: dict[str, list[int]] = {}
    for category, status in rows:
        key = (category or "").strip().lower()
        bucket = counts.setdefault(key, [0, 0])
        bucket[1] += 1
        if (status or "").strip().lower() in RETURN_STATUSES:
            bucket[0] += 1
    return {key: (val[0], val[1]) for key, val in counts.items()}


def get_discovery_feedback_stats(db: Session) -> dict[str, tuple[int, int, int, int, float]]:
    """Return ``{normalized_category: (approved, rejected, snoozed, total, approval_rate)}``."""
    rows = db.execute(
        select(DiscoveryCandidate.category, DiscoveryCandidate.decision).where(
            DiscoveryCandidate.decision.is_not(None)
        )
    ).all()
    buckets: dict[str, list[int]] = {}
    for category, decision in rows:
        key = (category or "").strip().lower()
        b = buckets.setdefault(key, [0, 0, 0])  # approved, rejected, snoozed
        dec = (decision or "").strip().lower()
        if dec == "approve":
            b[0] += 1
        elif dec == "reject":
            b[1] += 1
        elif dec == "snooze":
            b[2] += 1
    out: dict[str, tuple[int, int, int, int, float]] = {}
    for key, (app, rej, snz) in buckets.items():
        tot = app + rej + snz
        # Laplace smoothing with neutral 0.5 prior (weight=2) so single click stays gentle.
        rate = round(_clamp((app + 0.5 * snz + 1.0) / (tot + 2.0), 0.0, 1.0), 4)
        out[key] = (app, rej, snz, tot, rate)
    return out


def get_labeled_order_counts(db: Session) -> tuple[int, int, int]:
    """Return ``(total_labeled, sale_count, return_and_rto_count)`` from ``orders``."""
    statuses = db.execute(
        select(func.lower(Order.status)).where(
            func.lower(Order.status).in_(LABELED_STATUSES)
        )
    ).scalars().all()
    sale_count = sum(1 for s in statuses if s in SALE_STATUSES)
    return_count = sum(1 for s in statuses if s in RETURN_STATUSES)
    return sale_count + return_count, sale_count, return_count


def compute_expected_profit(
    *,
    selling_price_inr: float,
    cost_price_inr: float,
    forward_shipping_inr: float | None = None,
    prob_return: float,
    payment_fee_pct: float | None = None,
    cod_handling_cost_inr: float | None = None,
    ad_cost_inr: float | None = None,
    reverse_shipping_inr: float | None = None,
) -> tuple[float, float, float, float]:
    """Compute expected net profit per order via ``pricing.engine``.

    Returns ``(expected_profit_inr, payment_fee_inr, ad_cost_inr, expected_return_loss_inr)``.
    """
    bd = calculate_expected_profit_breakdown(
        selling_price_inr=selling_price_inr,
        supplier_price_inr=cost_price_inr,
        shipping_cost_inr=forward_shipping_inr,
        payment_gateway_fee_pct=payment_fee_pct,
        cod_handling_cost_inr=cod_handling_cost_inr,
        expected_return_rate=prob_return,
        expected_ad_cost_inr=ad_cost_inr,
        reverse_shipping_cost_inr=reverse_shipping_inr,
    )
    return (
        bd.expected_profit_inr,
        bd.payment_fee_inr,
        bd.expected_ad_cost_inr,
        bd.expected_return_loss_inr,
    )


def compute_price_stability(prices: Sequence[float]) -> tuple[float, bool]:
    """Compute 0-1 supplier price stability from historical prices (1.0 = rock steady)."""
    valid = [float(p) for p in prices if p is not None and float(p) > 0]
    if len(valid) <= 1:
        return DEFAULT_PRICE_STABILITY, True
    mean_price = sum(valid) / len(valid)
    if mean_price <= 0:
        return DEFAULT_PRICE_STABILITY, True
    variance = sum((p - mean_price) ** 2 for p in valid) / len(valid)
    cv = math.sqrt(variance) / mean_price
    stability = round(_clamp(1.0 - (2.5 * cv), 0.0, 1.0), 4)
    return stability, False


def _delivery_desirability(days: int) -> float:
    if days <= 3:
        return 1.00
    if days <= 5:
        return 0.85
    if days <= 7:
        return 0.65
    if days <= 10:
        return 0.40
    return 0.20


def _price_history_by_product(
    db: Session,
) -> tuple[dict[int, list[float]], dict[int, int]]:
    rows = db.execute(
        select(
            SupplierPriceHistory.product_id,
            SupplierPriceHistory.supplier_price_inr,
            SupplierPriceHistory.estimated_delivery_days,
        ).order_by(SupplierPriceHistory.recorded_at, SupplierPriceHistory.id)
    ).all()
    prices_map: dict[int, list[float]] = {}
    delivery_map: dict[int, int] = {}
    for product_id, price, est_days in rows:
        prices_map.setdefault(product_id, []).append(float(price))
        if est_days is not None:
            delivery_map[product_id] = int(est_days)
    return prices_map, delivery_map


def _ad_cpa_by_product(db: Session) -> dict[int, float]:
    rows = db.execute(
        select(
            AdCampaign.product_id,
            func.sum(AdResult.spend_inr),
            func.sum(AdResult.conversions),
        )
        .join(AdResult, AdResult.campaign_id == AdCampaign.id)
        .where(AdCampaign.product_id.is_not(None))
        .group_by(AdCampaign.product_id)
    ).all()
    cpa_map: dict[int, float] = {}
    for product_id, total_spend, total_conversions in rows:
        if product_id is not None and total_conversions and total_conversions > 0:
            cpa_map[int(product_id)] = round(
                float(total_spend or 0) / float(total_conversions), 2
            )
    return cpa_map


def _latest_metrics_by_product(db: Session) -> dict[int, ProductMetric]:
    rows = db.execute(
        select(ProductMetric).order_by(
            ProductMetric.product_id,
            ProductMetric.recorded_at.desc(),
            ProductMetric.id.desc(),
        )
    ).scalars().all()
    latest: dict[int, ProductMetric] = {}
    for metric in rows:
        if metric.product_id not in latest:
            latest[metric.product_id] = metric
    return latest


def _features_to_array(features: ProductFeatures) -> np.ndarray:
    return np.array(
        [
            features.margin_percent,
            features.rating,
            math.log1p(max(features.review_count, 0)),
            features.season_score,
            features.trend_score,
            features.price_band_code,
            features.category_return_rate,
            features.competition_proxy,
            features.expected_profit_inr,
            features.supplier_price_stability,
            float(features.estimated_delivery_days),
            features.feedback_approval_rate,
        ],
        dtype=np.float32,
    )


def build_product_features(
    product: Product,
    *,
    latest_metric: ProductMetric | None,
    season_score: float,
    trend_score: float | None,
    category_return_stats: dict[str, tuple[int, int]],
    category_counts: Counter[str],
    supplier_price_history_prices: Sequence[float] | None = None,
    estimated_delivery_days: int | None = None,
    ad_cost_inr: float | None = None,
    feedback_stats: dict[str, tuple[int, int, int, int, float]] | None = None,
) -> ProductFeatures:
    """Build the 11-feature dropshipping vector for a product."""
    _, margin_pct = _compute_margin_values(product)
    price_inr = float(product.selling_price_inr)
    cost_inr = float(product.cost_price_inr)
    forward_ship = float(product.shipping_cost_inr or 0)
    band = classify_price_band(price_inr)

    if latest_metric is not None and latest_metric.rating is not None:
        rating = round(_clamp(float(latest_metric.rating), 0.0, 5.0), 2)
        rating_imputed = False
    else:
        rating = 3.5
        rating_imputed = True

    review_count = (
        int(latest_metric.reviews_count)
        if latest_metric is not None and latest_metric.reviews_count is not None
        else 0
    )

    if trend_score is not None:
        resolved_trend = round(_clamp(float(trend_score), 0.0, 100.0), 2)
        trend_imputed = False
    else:
        resolved_trend = 50.0
        trend_imputed = True

    cat_key = (product.category or "").strip().lower()
    returns_cnt, total_cnt = category_return_stats.get(cat_key, (0, 0))
    raw_return_rate = round(returns_cnt / total_cnt, 4) if total_cnt > 0 else None
    smoothed_return = _smoothed_return_rate(returns_cnt, total_cnt)

    cat_product_count = category_counts.get(cat_key, 1)
    competition = compute_competition_proxy(cat_product_count, review_count)

    stability, stability_imputed = compute_price_stability(
        supplier_price_history_prices or ()
    )
    if estimated_delivery_days is not None:
        delivery_days = int(estimated_delivery_days)
        delivery_imputed = False
    elif product.estimated_delivery_days is not None:
        delivery_days = int(product.estimated_delivery_days)
        delivery_imputed = False
    else:
        delivery_days = DEFAULT_DELIVERY_DAYS
        delivery_imputed = True

    fb_app_rate = 0.5
    fb_dec_count = 0
    if feedback_stats and cat_key in feedback_stats:
        _, _, _, fb_dec_count, fb_app_rate = feedback_stats[cat_key]

    # Expected profit uses the exact pricing engine breakdown (shipping, ~2% fee, COD, ads, returns).
    low_rating_risk = _clamp((3.8 - rating) / 3.8, 0.0, 0.25)
    est_return_prob = _clamp(
        smoothed_return + _PRICE_BAND_RETURN_ADJ[band] + low_rating_risk,
        0.02,
        0.95,
    )
    breakdown_econ = calculate_expected_profit_breakdown(
        selling_price_inr=price_inr,
        supplier_price_inr=cost_inr,
        shipping_cost_inr=forward_ship if forward_ship > 0 else None,
        expected_return_rate=est_return_prob,
        expected_ad_cost_inr=ad_cost_inr,
    )
    min_profit_req = get_settings().dropship_min_expected_profit_inr

    return ProductFeatures(
        margin_percent=margin_pct,
        rating=rating,
        rating_imputed=rating_imputed,
        review_count=review_count,
        season_score=round(_clamp(season_score, 0.0, 100.0), 2),
        trend_score=resolved_trend,
        trend_imputed=trend_imputed,
        price_inr=round(price_inr, 2),
        price_band=band,
        price_band_code=_PRICE_BAND_CODE[band],
        category_return_rate=smoothed_return,
        raw_category_return_rate=raw_return_rate,
        category_order_count=total_cnt,
        competition_proxy=competition,
        expected_profit_inr=breakdown_econ.expected_profit_inr,
        payment_fee_inr=breakdown_econ.payment_fee_inr,
        cod_handling_cost_inr=breakdown_econ.cod_handling_cost_inr,
        ad_cost_inr=breakdown_econ.expected_ad_cost_inr,
        expected_return_loss_inr=breakdown_econ.expected_return_loss_inr,
        recommend_listing=breakdown_econ.expected_profit_inr >= min_profit_req,
        supplier_price_stability=stability,
        price_stability_imputed=stability_imputed,
        estimated_delivery_days=delivery_days,
        delivery_imputed=delivery_imputed,
        feedback_approval_rate=fb_app_rate,
        feedback_decision_count=fb_dec_count,
    )


def score_rule_based(
    features: ProductFeatures,
) -> tuple[float, float, float, ScoreBreakdown]:
    """Compute weighted rule-based score plus heuristic ``prob_sale`` and ``prob_return``.

    Returns ``(rule_score, prob_sale, prob_return, breakdown)``.
    """
    margin_norm = _clamp(features.margin_percent / 60.0, 0.0, 1.0)
    profit_norm = _clamp(features.expected_profit_inr / 250.0, 0.0, 1.0)
    rating_norm = _clamp(features.rating / 5.0, 0.0, 1.0)
    review_norm = _clamp(math.log10(features.review_count + 1) / 3.5, 0.0, 1.0)
    season_norm = _clamp(features.season_score / 100.0, 0.0, 1.0)
    trend_norm = _clamp(features.trend_score / 100.0, 0.0, 1.0)
    band_norm = _PRICE_BAND_DESIRABILITY[features.price_band]
    stability_norm = _clamp(features.supplier_price_stability, 0.0, 1.0)
    delivery_norm = _delivery_desirability(features.estimated_delivery_days)
    comp_norm = _clamp(features.competition_proxy, 0.0, 1.0)
    return_norm = _clamp(features.category_return_rate, 0.0, 1.0)

    raw_contributions = [
        (
            "margin_percent",
            features.margin_percent,
            margin_norm,
            RULE_WEIGHTS["margin_percent"],
            f"{features.margin_percent:.1f}% gross margin (scaled to 60% target)",
        ),
        (
            "expected_profit_inr",
            features.expected_profit_inr,
            profit_norm,
            RULE_WEIGHTS["expected_profit_inr"],
            (
                f"INR {features.expected_profit_inr:.2f} expected profit after "
                f"fees (INR {features.payment_fee_inr:.2f}), ad cost "
                f"(INR {features.ad_cost_inr:.2f}), and return loss "
                f"(INR {features.expected_return_loss_inr:.2f})"
            ),
        ),
        (
            "rating",
            features.rating,
            rating_norm,
            RULE_WEIGHTS["rating"],
            f"{features.rating:.1f}/5 rating"
            + (" (neutral default)" if features.rating_imputed else ""),
        ),
        (
            "review_count",
            features.review_count,
            review_norm,
            RULE_WEIGHTS["review_count"],
            f"{features.review_count} reviews (log-scaled social proof)",
        ),
        (
            "season_score",
            features.season_score,
            season_norm,
            RULE_WEIGHTS["season_score"],
            f"{features.season_score:.1f}/100 Indian calendar relevance",
        ),
        (
            "trend_score",
            features.trend_score,
            trend_norm,
            RULE_WEIGHTS["trend_score"],
            f"{features.trend_score:.1f}/100 Google Trends demand"
            + (" (neutral fallback)" if features.trend_imputed else ""),
        ),
        (
            "price_band",
            features.price_band,
            band_norm,
            RULE_WEIGHTS["price_band"],
            f"INR {features.price_inr:.0f} ({features.price_band} band)",
        ),
        (
            "supplier_price_stability",
            features.supplier_price_stability,
            stability_norm,
            RULE_WEIGHTS["supplier_price_stability"],
            f"{features.supplier_price_stability:.2f} supplier price stability"
            + (" (neutral default)" if features.price_stability_imputed else ""),
        ),
        (
            "estimated_delivery_days",
            features.estimated_delivery_days,
            delivery_norm,
            RULE_WEIGHTS["estimated_delivery_days"],
            f"{features.estimated_delivery_days} days estimated delivery"
            + (" (default)" if features.delivery_imputed else ""),
        ),
        (
            "competition_proxy",
            features.competition_proxy,
            comp_norm,
            RULE_WEIGHTS["competition_proxy"],
            f"{features.competition_proxy:.2f} competition proxy (penalty)",
        ),
        (
            "category_return_rate",
            features.category_return_rate,
            return_norm,
            RULE_WEIGHTS["category_return_rate"],
            (
                f"{features.category_return_rate * 100:.1f}% smoothed return/RTO rate "
                f"({features.category_order_count} category orders)"
            ),
        ),
    ]

    contributions: list[FeatureContribution] = []
    positive_sum = 0.0
    penalty_sum = 0.0
    positive_weight_total = sum(w for w in RULE_WEIGHTS.values() if w > 0)

    for feat, raw_val, norm, weight, note in raw_contributions:
        pts = round(norm * weight * 100.0, 2)
        if weight > 0:
            positive_sum += norm * weight
        else:
            penalty_sum += norm * abs(weight)
        contributions.append(
            FeatureContribution(
                feature=feat,
                raw_value=raw_val,
                normalized=round(norm, 4),
                weight=weight,
                points=pts,
                note=note,
            )
        )

    # Normalize positive drivers to [0, 100] and subtract weighted penalties.
    raw_base = (positive_sum / positive_weight_total) * 100.0
    raw_penalty = penalty_sum * 100.0
    rule_score = round(_clamp(raw_base - raw_penalty, 0.0, 100.0), 2)

    # Heuristic probability of sale (0-1) driven by demand, rating, price band, and competition.
    demand_signal = (
        0.26 * season_norm
        + 0.22 * trend_norm
        + 0.18 * rating_norm
        + 0.12 * review_norm
        + 0.12 * band_norm
        + 0.10 * (1.0 - comp_norm)
    )
    prob_sale = round(_clamp(0.10 + 0.80 * demand_signal, 0.02, 0.98), 4)

    # Heuristic probability of return/RTO (0-1) driven by category return rate, price band, and low rating.
    low_rating_risk = _clamp((3.8 - features.rating) / 3.8, 0.0, 0.25)
    band_risk = _PRICE_BAND_RETURN_ADJ[features.price_band]
    prob_return = round(
        _clamp(features.category_return_rate + band_risk + low_rating_risk, 0.02, 0.95),
        4,
    )

    breakdown = ScoreBreakdown(
        rule_score=rule_score,
        base_score=round(raw_base, 2),
        return_penalty=round(raw_penalty, 2),
        contributions=contributions,
    )
    return rule_score, prob_sale, prob_return, breakdown


def compute_promotion_score(
    prob_sale: float,
    prob_return: float,
    margin_percent: float,
    *,
    expected_profit_inr: float | None = None,
    supplier_price_stability: float | None = None,
    estimated_delivery_days: int | None = None,
    feedback_approval_rate: float | None = None,
    feedback_decision_count: int = 0,
) -> tuple[float, float, float, bool]:
    """Combine sale probability, margin/profit, stability, delivery, and return penalty.

    Returns ``(promotion_score, base_score, return_penalty, high_return_risk)``.
    """
    margin_norm = _clamp(margin_percent / 60.0, 0.0, 1.0)
    if expected_profit_inr is not None:
        profit_norm = _clamp(expected_profit_inr / 250.0, 0.0, 1.0)
        economics_norm = 0.45 * margin_norm + 0.55 * profit_norm
    else:
        economics_norm = margin_norm

    reliability_bonus = 0.0
    if supplier_price_stability is not None:
        reliability_bonus += 6.0 * (_clamp(supplier_price_stability, 0.0, 1.0) - 0.5)
    if estimated_delivery_days is not None:
        reliability_bonus += 5.0 * (_delivery_desirability(estimated_delivery_days) - 0.5)
    if feedback_approval_rate is not None and feedback_decision_count > 0:
        confidence = min(1.0, feedback_decision_count / 10.0)
        # Bounded feedback shift: up to +8 for consistently approved, -10 for rejected categories.
        delta = (feedback_approval_rate - 0.5) * 2.0
        reliability_bonus += (delta * (8.0 if delta >= 0 else 10.0)) * confidence

    base_score = 100.0 * (0.55 * _clamp(prob_sale, 0.0, 1.0) + 0.45 * economics_norm)
    base_score += reliability_bonus
    return_penalty = 100.0 * (0.55 * _clamp(prob_return, 0.0, 1.0))

    high_return_risk = prob_return >= HIGH_RETURN_RISK_THRESHOLD
    if high_return_risk:
        extra = 15.0 * (
            (prob_return - HIGH_RETURN_RISK_THRESHOLD)
            / (1.0 - HIGH_RETURN_RISK_THRESHOLD)
        )
        return_penalty += extra

    promotion_score = round(_clamp(base_score - return_penalty, 0.0, 100.0), 2)
    return promotion_score, round(base_score, 2), round(return_penalty, 2), high_return_risk


def build_recommendation_reason(
    features: ProductFeatures,
    *,
    prob_sale: float,
    prob_return: float,
    high_return_risk: bool,
    model_mode: Literal["rule_based", "xgboost"],
) -> str:
    """Create a concise, human-readable explanation for a product's ranking."""
    strengths: list[str] = []
    if features.expected_profit_inr >= 120.0:
        strengths.append(f"strong net profit (INR {features.expected_profit_inr:.0f})")
    if features.margin_percent >= 35.0:
        strengths.append(f"strong margin ({features.margin_percent:.1f}%)")
    elif features.margin_percent >= 20.0:
        strengths.append(f"healthy margin ({features.margin_percent:.1f}%)")
    if features.season_score >= 60.0:
        strengths.append(f"high seasonal relevance ({features.season_score:.0f}/100)")
    if not features.trend_imputed and features.trend_score >= 60.0:
        strengths.append(f"strong search trend ({features.trend_score:.0f}/100)")
    if not features.rating_imputed and features.rating >= 4.2:
        strengths.append(f"high rating ({features.rating:.1f}/5)")
    if not features.delivery_imputed and features.estimated_delivery_days <= 5:
        strengths.append(f"fast delivery ({features.estimated_delivery_days}d)")
    if not features.price_stability_imputed and features.supplier_price_stability >= 0.85:
        strengths.append("stable supplier price")
    if features.price_band == "sweet_spot":
        strengths.append(f"sweet-spot price (INR {features.price_inr:.0f})")
    if features.competition_proxy <= 0.35:
        strengths.append("low competition")

    cautions: list[str] = []
    if high_return_risk:
        cautions.append(
            f"penalized for high return/RTO risk ({prob_return * 100:.0f}%)"
        )
    elif prob_return >= 0.25:
        cautions.append(f"moderate return risk ({prob_return * 100:.0f}%)")
    if features.expected_profit_inr < 0:
        cautions.append(f"negative expected profit (INR {features.expected_profit_inr:.0f})")
    if not features.price_stability_imputed and features.supplier_price_stability < 0.60:
        cautions.append("volatile supplier price")
    if not features.delivery_imputed and features.estimated_delivery_days >= 8:
        cautions.append(f"slow delivery ({features.estimated_delivery_days}d)")
    if features.competition_proxy >= 0.70:
        cautions.append("high competition")
    if features.margin_percent < 15.0:
        cautions.append(f"thin margin ({features.margin_percent:.1f}%)")

    lead = f"P(sale) {prob_sale * 100:.0f}%, P(return) {prob_return * 100:.0f}% [{model_mode}]"
    parts = [lead]
    if strengths:
        parts.append("Strengths: " + ", ".join(strengths[:4]))
    if cautions:
        parts.append("Cautions: " + ", ".join(cautions))
    if not strengths and not cautions:
        parts.append("Balanced mid-tier signals across margin, demand, and risk")
    return ". ".join(parts) + "."


def _binary_logloss(y_true: np.ndarray, y_prob: np.ndarray) -> float:
    eps = 1e-7
    p = np.clip(y_prob, eps, 1.0 - eps)
    return float(-np.mean(y_true * np.log(p) + (1.0 - y_true) * np.log(1.0 - p)))


def _roc_auc(y_true: np.ndarray, y_prob: np.ndarray) -> float | None:
    pos = y_prob[y_true == 1]
    neg = y_prob[y_true == 0]
    if len(pos) == 0 or len(neg) == 0:
        return None
    # Pairwise concordance (equivalent to Mann-Whitney U / exact AUC with half-credit for ties).
    diff = pos[:, None] - neg[None, :]
    wins = float(np.sum(diff > 0))
    ties = float(np.sum(diff == 0))
    return round((wins + 0.5 * ties) / (len(pos) * len(neg)), 4)


def _stratified_split_indices(
    y: np.ndarray,
    val_ratio: float = 0.2,
    seed: int = 42,
) -> tuple[np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    train_idx: list[int] = []
    val_idx: list[int] = []
    for cls in (0, 1):
        cls_indices = np.where(y == cls)[0].copy()
        rng.shuffle(cls_indices)
        if len(cls_indices) < 2:
            train_idx.extend(cls_indices.tolist())
            continue
        n_val = max(1, int(round(len(cls_indices) * val_ratio)))
        n_val = min(n_val, len(cls_indices) - 1)
        val_idx.extend(cls_indices[:n_val].tolist())
        train_idx.extend(cls_indices[n_val:].tolist())
    return np.array(train_idx, dtype=int), np.array(val_idx, dtype=int)


def _build_training_dataset(
    db: Session,
    *,
    states: Sequence[str] | None = None,
    as_of: date | None = None,
    calendar: IndianCalendar | None = None,
    trend_fetcher: TrendFetcher | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Assemble ``(X, y_sale, y_return)`` from labeled order outcomes without return-rate leakage."""
    rows = db.execute(
        select(Order, Product)
        .join(Product, Order.product_id == Product.id)
        .where(func.lower(Order.status).in_(LABELED_STATUSES))
        .order_by(Order.ordered_at, Order.id)
    ).all()

    if not rows:
        return (
            np.empty((0, len(FEATURE_NAMES)), dtype=np.float32),
            np.empty((0,), dtype=np.float32),
            np.empty((0,), dtype=np.float32),
        )

    latest_metrics = _latest_metrics_by_product(db)
    category_return_stats = get_category_return_stats(db)
    feedback_stats = get_discovery_feedback_stats(db)
    price_history_map, delivery_map = _price_history_by_product(db)
    cpa_map = _ad_cpa_by_product(db)
    active_products = db.execute(select(Product)).scalars().all()
    category_counts: Counter[str] = Counter(
        (p.category or "").strip().lower() for p in active_products
    )

    active_calendar = calendar or load_calendar()
    target_date = as_of or date.today()
    relevance_cache: dict[str, tuple[float, float | None]] = {}

    X_rows: list[np.ndarray] = []
    y_sale_list: list[float] = []
    y_return_list: list[float] = []

    for order, product in rows:
        cat_label = (product.category or "").strip()
        cat_key = cat_label.lower()

        if cat_key not in relevance_cache:
            if cat_label:
                rel = score_category_relevance(
                    db,
                    cat_label,
                    states=states,
                    as_of=target_date,
                    calendar=active_calendar,
                    trend_fetcher=trend_fetcher,
                )
                relevance_cache[cat_key] = (rel.season_score, rel.trend_score)
            else:
                relevance_cache[cat_key] = (0.0, None)

        season_score, trend_score = relevance_cache[cat_key]
        status_lower = (order.status or "").strip().lower()
        is_sale = 1.0 if status_lower in SALE_STATUSES else 0.0
        is_return = 1.0 if status_lower in RETURN_STATUSES else 0.0

        # Leave-one-out category return stats to prevent target leakage during training.
        cat_returns, cat_total = category_return_stats.get(cat_key, (0, 0))
        loo_stats = dict(category_return_stats)
        loo_stats[cat_key] = (
            max(0, cat_returns - int(is_return)),
            max(0, cat_total - 1),
        )

        feats = build_product_features(
            product,
            latest_metric=latest_metrics.get(product.id),
            season_score=season_score,
            trend_score=trend_score,
            category_return_stats=loo_stats,
            category_counts=category_counts,
            supplier_price_history_prices=price_history_map.get(product.id),
            estimated_delivery_days=delivery_map.get(product.id),
            ad_cost_inr=cpa_map.get(product.id),
            feedback_stats=feedback_stats,
        )
        X_rows.append(_features_to_array(feats))
        y_sale_list.append(is_sale)
        y_return_list.append(is_return)

    return (
        np.vstack(X_rows),
        np.array(y_sale_list, dtype=np.float32),
        np.array(y_return_list, dtype=np.float32),
    )


def _train_binary_booster(
    X: np.ndarray,
    y: np.ndarray,
    *,
    seed: int = 42,
) -> tuple[Any, dict[str, float]]:
    import xgboost as xgb

    train_idx, val_idx = _stratified_split_indices(y, val_ratio=0.2, seed=seed)
    dtrain = xgb.DMatrix(X[train_idx], label=y[train_idx], feature_names=list(FEATURE_NAMES))
    dval = xgb.DMatrix(X[val_idx], label=y[val_idx], feature_names=list(FEATURE_NAMES))

    params: dict[str, Any] = {
        "objective": "binary:logistic",
        "eval_metric": "logloss",
        "max_depth": 3,
        "eta": 0.08,
        "subsample": 0.8,
        "colsample_bytree": 0.8,
        "min_child_weight": 2,
        "seed": seed,
        "nthread": 1,
    }
    booster = xgb.train(params, dtrain, num_boost_round=60)
    val_preds = booster.predict(dval)

    metrics: dict[str, float] = {
        "val_logloss": round(_binary_logloss(y[val_idx], val_preds), 4),
        "val_accuracy": round(
            float(np.mean((val_preds >= 0.5) == (y[val_idx] >= 0.5))), 4
        ),
    }
    auc = _roc_auc(y[val_idx], val_preds)
    if auc is not None:
        metrics["val_auc"] = auc
    return booster, metrics


def _load_xgb_bundle(
    model_dir: Path,
) -> tuple[Any, Any, dict[str, Any]] | None:
    sale_path = model_dir / _SALE_MODEL_FILENAME
    return_path = model_dir / _RETURN_MODEL_FILENAME
    meta_path = model_dir / _METADATA_FILENAME
    if not (sale_path.is_file() and return_path.is_file() and meta_path.is_file()):
        return None
    try:
        import xgboost as xgb

        sale_booster = xgb.Booster()
        sale_booster.load_model(str(sale_path))
        return_booster = xgb.Booster()
        return_booster.load_model(str(return_path))
        metadata = json.loads(meta_path.read_text(encoding="utf-8"))
        return sale_booster, return_booster, metadata
    except Exception:  # noqa: BLE001 — fall back cleanly to rule-based scoring
        return None


def train_xgboost_models(
    db: Session,
    *,
    min_training_orders: int | None = None,
    model_dir: str | Path | None = None,
    states: Sequence[str] | None = None,
    as_of: date | None = None,
    calendar: IndianCalendar | None = None,
    trend_fetcher: TrendFetcher | None = None,
) -> TrainingResult:
    """Train and persist XGBoost sale & return probability models once >= 200 orders exist."""
    settings = get_settings()
    threshold = (
        settings.scoring_min_training_orders
        if min_training_orders is None
        else min_training_orders
    )
    total_labeled, sale_count, return_count = get_labeled_order_counts(db)
    orders_needed = max(0, threshold - total_labeled)

    if total_labeled < threshold:
        return TrainingResult(
            trained=False,
            model_mode="rule_based",
            labeled_order_count=total_labeled,
            min_training_orders=threshold,
            orders_needed=orders_needed,
            sale_count=sale_count,
            return_count=return_count,
            message=(
                f"Need at least {threshold} labeled orders (delivered/sold/returned/rto) "
                f"to train XGBoost; currently have {total_labeled} ({orders_needed} more needed). "
                "Using rule-based scoring."
            ),
        )

    if sale_count == 0 or return_count == 0:
        return TrainingResult(
            trained=False,
            model_mode="rule_based",
            labeled_order_count=total_labeled,
            min_training_orders=threshold,
            orders_needed=0,
            sale_count=sale_count,
            return_count=return_count,
            message=(
                "XGBoost requires both sale (delivered/sold) and return/RTO outcomes "
                "to train binary classifiers. Using rule-based scoring."
            ),
        )

    try:
        import xgboost  # noqa: F401
    except Exception as exc:  # noqa: BLE001 — handles ImportError & blocked DLL (e.g. WinError 4551)
        return TrainingResult(
            trained=False,
            model_mode="rule_based",
            labeled_order_count=total_labeled,
            min_training_orders=threshold,
            orders_needed=0,
            sale_count=sale_count,
            return_count=return_count,
            message=f"xgboost is unavailable ({exc}). Using rule-based scoring.",
        )

    X, y_sale, y_return = _build_training_dataset(
        db,
        states=states,
        as_of=as_of,
        calendar=calendar,
        trend_fetcher=trend_fetcher,
    )

    sale_booster, sale_metrics = _train_binary_booster(X, y_sale, seed=42)
    return_booster, return_metrics = _train_binary_booster(X, y_return, seed=43)

    target_dir = _resolve_model_dir(model_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    sale_booster.save_model(str(target_dir / _SALE_MODEL_FILENAME))
    return_booster.save_model(str(target_dir / _RETURN_MODEL_FILENAME))

    combined_metrics: dict[str, float] = {}
    for k, v in sale_metrics.items():
        combined_metrics[f"sale_{k}"] = v
    for k, v in return_metrics.items():
        combined_metrics[f"return_{k}"] = v

    trained_at = datetime.now(timezone.utc).isoformat()
    metadata = {
        "trained_at": trained_at,
        "labeled_order_count": total_labeled,
        "sale_count": sale_count,
        "return_count": return_count,
        "feature_names": list(FEATURE_NAMES),
        "metrics": combined_metrics,
    }
    (target_dir / _METADATA_FILENAME).write_text(
        json.dumps(metadata, indent=2), encoding="utf-8"
    )

    return TrainingResult(
        trained=True,
        model_mode="xgboost",
        labeled_order_count=total_labeled,
        min_training_orders=threshold,
        orders_needed=0,
        sale_count=sale_count,
        return_count=return_count,
        message=f"XGBoost models trained on {total_labeled} labeled orders.",
        metrics=combined_metrics,
        trained_at=trained_at,
        model_dir=str(target_dir),
    )


def get_scoring_status(
    db: Session,
    *,
    min_training_orders: int | None = None,
    model_dir: str | Path | None = None,
) -> ScoringStatusResponse:
    """Return active scoring mode, order readiness, and saved model metadata."""
    settings = get_settings()
    threshold = (
        settings.scoring_min_training_orders
        if min_training_orders is None
        else min_training_orders
    )
    total_labeled, sale_count, return_count = get_labeled_order_counts(db)
    bundle = _load_xgb_bundle(_resolve_model_dir(model_dir))
    xgb_ready = bundle is not None and total_labeled >= threshold
    metadata = bundle[2] if bundle is not None else {}

    return ScoringStatusResponse(
        active_mode="xgboost" if xgb_ready else "rule_based",
        labeled_order_count=total_labeled,
        sale_count=sale_count,
        return_count=return_count,
        min_training_orders=threshold,
        orders_needed=max(0, threshold - total_labeled),
        xgb_model_ready=bundle is not None,
        rule_weights=dict(RULE_WEIGHTS),
        trained_at=metadata.get("trained_at"),
        training_metrics=metadata.get("metrics", {}),
    )


def recommend_weekly_products(
    db: Session,
    *,
    limit: int = 10,
    states: str | Sequence[str] | None = None,
    mode: Literal["auto", "rule_based", "xgboost"] = "auto",
    min_score: float = 0.0,
    as_of: date | None = None,
    calendar: IndianCalendar | None = None,
    min_training_orders: int | None = None,
    model_dir: str | Path | None = None,
    trend_fetcher: TrendFetcher | None = None,
) -> WeeklyRecommendationsResponse:
    """Score active products and return a ranked list to promote this week."""
    settings = get_settings()
    threshold = (
        settings.scoring_min_training_orders
        if min_training_orders is None
        else min_training_orders
    )
    target_date = as_of or date.today()
    active_calendar = calendar or load_calendar()
    total_labeled, _, _ = get_labeled_order_counts(db)

    xgb_bundle = None
    if mode in ("auto", "xgboost"):
        candidate = _load_xgb_bundle(_resolve_model_dir(model_dir))
        if candidate is not None and (mode == "xgboost" or total_labeled >= threshold):
            xgb_bundle = candidate

    if mode == "xgboost" and xgb_bundle is None:
        raise ValueError(
            "XGBoost model is not trained yet. Train it via POST /scoring/train "
            f"once at least {threshold} labeled orders exist."
        )

    active_mode: Literal["rule_based", "xgboost"] = (
        "xgboost" if xgb_bundle is not None else "rule_based"
    )

    products = db.execute(
        select(Product).where(Product.is_active == True).order_by(Product.id)  # noqa: E712
    ).scalars().all()

    from services.relevance import parse_states

    resolved_states = parse_states(states)

    if not products:
        return WeeklyRecommendationsResponse(
            as_of=target_date,
            states=resolved_states,
            model_mode=active_mode,
            labeled_order_count=total_labeled,
            min_training_orders=threshold,
            total_candidates=0,
            recommendations=[],
        )

    latest_metrics = _latest_metrics_by_product(db)
    category_return_stats = get_category_return_stats(db)
    feedback_stats = get_discovery_feedback_stats(db)
    price_history_map, delivery_map = _price_history_by_product(db)
    cpa_map = _ad_cpa_by_product(db)
    category_counts: Counter[str] = Counter(
        (p.category or "").strip().lower() for p in products
    )

    relevance_by_cat: dict[str, tuple[float, float | None]] = {}
    for product in products:
        cat_label = (product.category or "").strip()
        cat_key = cat_label.lower()
        if cat_key in relevance_by_cat:
            continue
        if cat_label:
            rel = score_category_relevance(
                db,
                cat_label,
                states=resolved_states,
                as_of=target_date,
                calendar=active_calendar,
                trend_fetcher=trend_fetcher,
            )
            relevance_by_cat[cat_key] = (rel.season_score, rel.trend_score)
        else:
            relevance_by_cat[cat_key] = (0.0, None)

    scored_items: list[ScoredProduct] = []
    feature_rows: list[np.ndarray] = []
    pending_records: list[tuple[Product, ProductFeatures, float, float, float, ScoreBreakdown]] = []

    for product in products:
        cat_key = (product.category or "").strip().lower()
        season_score, trend_score = relevance_by_cat[cat_key]
        feats = build_product_features(
            product,
            latest_metric=latest_metrics.get(product.id),
            season_score=season_score,
            trend_score=trend_score,
            category_return_stats=category_return_stats,
            category_counts=category_counts,
            supplier_price_history_prices=price_history_map.get(product.id),
            estimated_delivery_days=delivery_map.get(product.id),
            ad_cost_inr=cpa_map.get(product.id),
            feedback_stats=feedback_stats,
        )
        rule_score, rule_prob_sale, rule_prob_return, breakdown = score_rule_based(feats)
        feature_rows.append(_features_to_array(feats))
        pending_records.append(
            (product, feats, rule_score, rule_prob_sale, rule_prob_return, breakdown)
        )

    if active_mode == "xgboost" and xgb_bundle is not None:
        import xgboost as xgb

        sale_booster, return_booster, _ = xgb_bundle
        dmat = xgb.DMatrix(
            np.vstack(feature_rows),
            feature_names=list(FEATURE_NAMES),
        )
        xgb_sale_probs = sale_booster.predict(dmat)
        xgb_return_probs = return_booster.predict(dmat)
    else:
        xgb_sale_probs = None
        xgb_return_probs = None

    for idx, (product, feats, rule_score, rule_p_sale, rule_p_ret, breakdown) in enumerate(
        pending_records
    ):
        margin_inr, margin_pct = _compute_margin_values(product)
        if xgb_sale_probs is not None and xgb_return_probs is not None:
            prob_sale = round(_clamp(float(xgb_sale_probs[idx]), 0.0, 1.0), 4)
            prob_return = round(_clamp(float(xgb_return_probs[idx]), 0.0, 1.0), 4)
        else:
            prob_sale = rule_p_sale
            prob_return = rule_p_ret

        promo_score, base_score, return_penalty, high_risk = compute_promotion_score(
            prob_sale,
            prob_return,
            margin_pct,
            expected_profit_inr=feats.expected_profit_inr,
            supplier_price_stability=feats.supplier_price_stability,
            estimated_delivery_days=feats.estimated_delivery_days,
            feedback_approval_rate=feats.feedback_approval_rate,
            feedback_decision_count=feats.feedback_decision_count,
        )
        if promo_score < min_score:
            continue

        updated_breakdown = breakdown.model_copy(
            update={
                "base_score": base_score,
                "return_penalty": return_penalty,
            }
        )
        reason = build_recommendation_reason(
            feats,
            prob_sale=prob_sale,
            prob_return=prob_return,
            high_return_risk=high_risk,
            model_mode=active_mode,
        )
        scored_items.append(
            ScoredProduct(
                product_id=product.id,
                title=product.title,
                category=product.category,
                selling_price_inr=f"{Decimal(product.selling_price_inr):.2f}",
                margin_inr=f"{margin_inr:.2f}",
                margin_percent=margin_pct,
                model_mode=active_mode,
                promotion_score=promo_score,
                rule_score=rule_score,
                prob_sale=prob_sale,
                prob_return=prob_return,
                high_return_risk=high_risk,
                reason=reason,
                features=feats,
                score_breakdown=updated_breakdown,
            )
        )

    scored_items.sort(
        key=lambda item: (item.promotion_score, item.prob_sale, -item.prob_return),
        reverse=True,
    )
    ranked = scored_items[: max(limit, 0)]
    for rank, item in enumerate(ranked, start=1):
        item.rank = rank

    return WeeklyRecommendationsResponse(
        as_of=target_date,
        states=resolved_states,
        model_mode=active_mode,
        labeled_order_count=total_labeled,
        min_training_orders=threshold,
        total_candidates=len(products),
        recommendations=ranked,
    )
