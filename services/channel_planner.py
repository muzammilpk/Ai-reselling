"""Channel recommendation, audience segmentation, and Thompson Sampling planner.

Ranks five promotion channels per product using product category priors and
real historical outcomes (clicks, chats, orders) logged in ``channel_results``:
    - instagram_reels           (Instagram Reels)
    - whatsapp_status_broadcast (WhatsApp status and broadcast)
    - facebook_groups           (Facebook groups)
    - youtube_shorts            (YouTube Shorts)
    - meta_ads                  (Meta ads)

Safety policy:
    This module ONLY produces recommendations and approvable weekly plans.
    It does NOT auto-join Facebook groups, auto-post, send unsolicited messages,
    or launch ads automatically.
"""

from __future__ import annotations

import json
import random
import re
from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from models.channel import ChannelPlan, ChannelResult
from models.product import Product
from services.product_scoring import classify_price_band, recommend_weekly_products
from services.relevance import INDIAN_STATE_CODES, parse_states

ChannelId = Literal[
    "instagram_reels",
    "whatsapp_status_broadcast",
    "facebook_groups",
    "youtube_shorts",
    "meta_ads",
]

PlanStatus = Literal["pending_approval", "approved", "rejected"]

CHANNELS: tuple[ChannelId, ...] = (
    "instagram_reels",
    "whatsapp_status_broadcast",
    "facebook_groups",
    "youtube_shorts",
    "meta_ads",
)

CHANNEL_METADATA: dict[ChannelId, dict[str, object]] = {
    "instagram_reels": {
        "display_name": "Instagram Reels",
        "manual_only": True,
        "recommended_action": "Post a short 15-30s styling/unboxing Reel with price range & WhatsApp CTA.",
        "safety_note": "Publish manually; keep captions authentic and avoid repetitive tag spam.",
    },
    "whatsapp_status_broadcast": {
        "display_name": "WhatsApp status and broadcast",
        "manual_only": True,
        "recommended_action": "Share 2-3 clear product photos/video on Status and one opted-in broadcast update.",
        "safety_note": "Send ONLY to opted-in contacts. Do not spam or message cold numbers.",
    },
    "facebook_groups": {
        "display_name": "Facebook groups",
        "manual_only": True,
        "recommended_action": "Share a helpful product post in relevant groups you already belong to.",
        "safety_note": "Do NOT auto-join groups or spam. Post manually and follow each group's rules.",
    },
    "youtube_shorts": {
        "display_name": "YouTube Shorts",
        "manual_only": True,
        "recommended_action": "Upload a crisp vertical showcase Short with pinned comment pointing to order inquiry.",
        "safety_note": "Publish manually with accurate title/description; avoid misleading claims.",
    },
    "meta_ads": {
        "display_name": "Meta ads",
        "manual_only": False,
        "recommended_action": "Run a small Click-to-WhatsApp test ad targeting the suggested audience segment.",
        "safety_note": "Requires your manual approval before any budget is spent in Ads Manager.",
    },
}

_CHANNEL_ALIASES: dict[str, ChannelId] = {
    "instagram_reels": "instagram_reels",
    "instagram reels": "instagram_reels",
    "instagram": "instagram_reels",
    "ig_reels": "instagram_reels",
    "whatsapp_status_broadcast": "whatsapp_status_broadcast",
    "whatsapp status and broadcast": "whatsapp_status_broadcast",
    "whatsapp status": "whatsapp_status_broadcast",
    "whatsapp broadcast": "whatsapp_status_broadcast",
    "whatsapp": "whatsapp_status_broadcast",
    "facebook_groups": "facebook_groups",
    "facebook groups": "facebook_groups",
    "facebook": "facebook_groups",
    "fb_groups": "facebook_groups",
    "youtube_shorts": "youtube_shorts",
    "youtube shorts": "youtube_shorts",
    "youtube": "youtube_shorts",
    "yt_shorts": "youtube_shorts",
    "meta_ads": "meta_ads",
    "meta ads": "meta_ads",
    "meta": "meta_ads",
    "facebook ads": "meta_ads",
}

_GEO_DISPLAY_NAME: dict[str, str] = {
    "IN": "Pan-India",
    "IN-KL": "Kerala",
    "IN-TN": "Tamil Nadu",
    "IN-KA": "Karnataka",
    "IN-MH": "Maharashtra",
    "IN-DL": "Delhi",
    "IN-GJ": "Gujarat",
    "IN-RJ": "Rajasthan",
    "IN-UP": "Uttar Pradesh",
    "IN-WB": "West Bengal",
    "IN-AP": "Andhra Pradesh",
    "IN-TS": "Telangana",
    "IN-PB": "Punjab",
    "IN-HR": "Haryana",
    "IN-MP": "Madhya Pradesh",
    "IN-BR": "Bihar",
    "IN-OR": "Odisha",
    "IN-AS": "Assam",
    "IN-GA": "Goa",
}

_GEO_LANGUAGES: dict[str, list[str]] = {
    "IN": ["Hindi", "English"],
    "IN-KL": ["Malayalam", "English"],
    "IN-TN": ["Tamil", "English"],
    "IN-KA": ["Kannada", "English"],
    "IN-MH": ["Marathi", "Hindi", "English"],
    "IN-DL": ["Hindi", "English"],
    "IN-GJ": ["Gujarati", "Hindi", "English"],
    "IN-RJ": ["Hindi", "English"],
    "IN-UP": ["Hindi", "English"],
    "IN-WB": ["Bengali", "Hindi", "English"],
    "IN-AP": ["Telugu", "English"],
    "IN-TS": ["Telugu", "Hindi", "English"],
    "IN-PB": ["Punjabi", "Hindi", "English"],
    "IN-HR": ["Hindi", "English"],
    "IN-MP": ["Hindi", "English"],
    "IN-BR": ["Hindi", "English"],
    "IN-OR": ["Odia", "Hindi", "English"],
    "IN-AS": ["Assamese", "Hindi", "English"],
    "IN-GA": ["Konkani", "English", "Hindi"],
}

# Prior channel affinities (0-1) per normalized category keyword.
_DEFAULT_AFFINITIES: dict[ChannelId, float] = {
    "instagram_reels": 0.72,
    "whatsapp_status_broadcast": 0.78,
    "facebook_groups": 0.62,
    "youtube_shorts": 0.65,
    "meta_ads": 0.68,
}

_CATEGORY_AFFINITIES: dict[str, dict[ChannelId, float]] = {
    "sarees": {
        "instagram_reels": 0.85,
        "whatsapp_status_broadcast": 0.84,
        "facebook_groups": 0.68,
        "youtube_shorts": 0.72,
        "meta_ads": 0.80,
    },
    "women ethnic": {
        "instagram_reels": 0.86,
        "whatsapp_status_broadcast": 0.82,
        "facebook_groups": 0.64,
        "youtube_shorts": 0.70,
        "meta_ads": 0.78,
    },
    "kurtis": {
        "instagram_reels": 0.86,
        "whatsapp_status_broadcast": 0.82,
        "facebook_groups": 0.64,
        "youtube_shorts": 0.72,
        "meta_ads": 0.78,
    },
    "jewellery": {
        "instagram_reels": 0.88,
        "whatsapp_status_broadcast": 0.76,
        "facebook_groups": 0.58,
        "youtube_shorts": 0.74,
        "meta_ads": 0.75,
    },
    "home decor": {
        "instagram_reels": 0.80,
        "whatsapp_status_broadcast": 0.74,
        "facebook_groups": 0.72,
        "youtube_shorts": 0.78,
        "meta_ads": 0.70,
    },
    "kitchenware": {
        "instagram_reels": 0.70,
        "whatsapp_status_broadcast": 0.80,
        "facebook_groups": 0.75,
        "youtube_shorts": 0.82,
        "meta_ads": 0.66,
    },
    "stationery": {
        "instagram_reels": 0.68,
        "whatsapp_status_broadcast": 0.84,
        "facebook_groups": 0.78,
        "youtube_shorts": 0.70,
        "meta_ads": 0.58,
    },
    "kids wear": {
        "instagram_reels": 0.74,
        "whatsapp_status_broadcast": 0.84,
        "facebook_groups": 0.76,
        "youtube_shorts": 0.62,
        "meta_ads": 0.72,
    },
    "men ethnic": {
        "instagram_reels": 0.78,
        "whatsapp_status_broadcast": 0.76,
        "facebook_groups": 0.60,
        "youtube_shorts": 0.68,
        "meta_ads": 0.76,
    },
    "party wear": {
        "instagram_reels": 0.90,
        "whatsapp_status_broadcast": 0.72,
        "facebook_groups": 0.54,
        "youtube_shorts": 0.76,
        "meta_ads": 0.82,
    },
    "western wear": {
        "instagram_reels": 0.90,
        "whatsapp_status_broadcast": 0.70,
        "facebook_groups": 0.52,
        "youtube_shorts": 0.78,
        "meta_ads": 0.80,
    },
    "rainwear": {
        "instagram_reels": 0.66,
        "whatsapp_status_broadcast": 0.82,
        "facebook_groups": 0.74,
        "youtube_shorts": 0.72,
        "meta_ads": 0.76,
    },
    "beauty": {
        "instagram_reels": 0.88,
        "whatsapp_status_broadcast": 0.72,
        "facebook_groups": 0.55,
        "youtube_shorts": 0.82,
        "meta_ads": 0.76,
    },
    "electronics": {
        "instagram_reels": 0.72,
        "whatsapp_status_broadcast": 0.68,
        "facebook_groups": 0.62,
        "youtube_shorts": 0.88,
        "meta_ads": 0.74,
    },
}

# Category audience templates (age, gender, interests).
_DEFAULT_SEGMENT_TEMPLATE = (
    "20-40",
    "All",
    ["Online shopping", "Value deals", "Meesho finds", "COD shopping"],
)

_CATEGORY_SEGMENT_TEMPLATES: dict[str, tuple[str, str, list[str]]] = {
    "sarees": (
        "24-50",
        "Women",
        ["Sarees", "Ethnic wear", "Festive shopping", "Boutique fashion", "Wedding outfits"],
    ),
    "women ethnic": (
        "18-42",
        "Women",
        ["Kurtis", "Ethnic wear", "Festive fashion", "Daily wear fashion", "Budget style"],
    ),
    "kurtis": (
        "18-38",
        "Women",
        ["Kurtis", "Office wear", "College fashion", "Ethnic wear", "Meesho hauls"],
    ),
    "jewellery": (
        "18-40",
        "Women",
        ["Fashion jewellery", "Oxidised jewellery", "Bridal accessories", "Festive styling"],
    ),
    "men ethnic": (
        "21-45",
        "Men",
        ["Men's kurta", "Festive fashion", "Wedding wear", "Traditional attire"],
    ),
    "party wear": (
        "18-32",
        "Women",
        ["Party outfits", "Western dresses", "Instagram fashion", "Weekend style"],
    ),
    "western wear": (
        "18-32",
        "Women",
        ["Western wear", "Casual tops", "Street style", "Budget fashion"],
    ),
    "kids wear": (
        "24-40",
        "All",
        ["Parents", "Kids fashion", "Family shopping", "Baby & toddler care"],
    ),
    "stationery": (
        "22-45",
        "All",
        ["School supplies", "Parents", "Students", "Study organization"],
    ),
    "home decor": (
        "24-48",
        "All",
        ["Home decor", "Interior styling", "Affordable home makeover", "Housewarming gifts"],
    ),
    "kitchenware": (
        "25-55",
        "All",
        ["Kitchen organizers", "Home cooking", "Smart kitchen gadgets", "Homemakers"],
    ),
    "rainwear": (
        "18-45",
        "All",
        ["Commuters", "Monsoon essentials", "Two-wheeler riders", "Travel gear"],
    ),
    "beauty": (
        "18-36",
        "Women",
        ["Skincare", "Makeup tutorials", "Beauty deals", "Self-care"],
    ),
    "electronics": (
        "18-42",
        "All",
        ["Mobile accessories", "Tech gadgets", "Budget electronics", "Unboxings"],
    ),
}

PRIOR_STRENGTH = 6.0
GLOBAL_POOL_DISCOUNT = 0.25
LOW_CATEGORY_OBS_THRESHOLD = 5
ANTI_SPAM_NOTICE = (
    "Manual-approval plan only. Do NOT auto-join Facebook groups, auto-post, "
    "spam, or message non-opted-in WhatsApp contacts."
)


class AudienceSegment(BaseModel):
    """Suggested targeting segment for a product."""

    age_range: str
    gender: str
    interests: list[str]
    states: list[str]
    languages: list[str]
    notes: str


class ChannelScore(BaseModel):
    """Ranked promotion channel scored with Beta-Bernoulli Thompson Sampling."""

    rank: int
    channel: ChannelId
    display_name: str
    effort_share_pct: float
    posterior_mean: float
    thompson_sample: float
    alpha: float
    beta: float
    observed_posts: int
    observed_clicks: int
    observed_chats: int
    observed_orders: int
    used_global_pool: bool
    manual_only: bool
    recommended_action: str
    safety_note: str
    reason: str


class ProductChannelPlan(BaseModel):
    """Channel ranking and audience segment recommendation for one product."""

    product_id: int
    title: str
    category: str | None = None
    selling_price_inr: str
    audience_segment: AudienceSegment
    ranked_channels: list[ChannelScore]


class WeeklyChannelPlanPayload(BaseModel):
    """Full weekly channel promotion plan requiring manual approval."""

    plan_id: int | None = None
    week_start: date
    status: PlanStatus = "pending_approval"
    states: list[str]
    requires_manual_approval: bool = True
    anti_spam_notice: str = ANTI_SPAM_NOTICE
    channel_effort_summary: dict[str, float] = Field(default_factory=dict)
    products: list[ProductChannelPlan] = Field(default_factory=list)
    approval_notes: str | None = None
    approved_at: str | None = None


class ChannelResultCreate(BaseModel):
    """Input payload for logging real promotion outcomes per channel."""

    product_id: int | None = None
    category: str
    channel: str
    report_date: date | None = None
    posts_count: int = Field(default=1, ge=0)
    impressions: int = Field(default=0, ge=0)
    clicks: int = Field(default=0, ge=0)
    chats: int = Field(default=0, ge=0)
    orders: int = Field(default=0, ge=0)
    spend_inr: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"))
    revenue_inr: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"))


class ChannelResultRead(BaseModel):
    """Serialized ``channel_results`` row."""

    id: int
    product_id: int | None = None
    category: str
    channel: ChannelId
    report_date: date
    posts_count: int
    impressions: int
    clicks: int
    chats: int
    orders: int
    spend_inr: str
    revenue_inr: str


def normalize_channel(value: str) -> ChannelId:
    """Normalize a channel name or alias to one of the 5 supported channel IDs."""
    cleaned = re.sub(r"\s+", " ", value).strip().lower()
    if cleaned in _CHANNEL_ALIASES:
        return _CHANNEL_ALIASES[cleaned]
    raise ValueError(
        f"Unsupported channel: {value!r}. "
        f"Valid channels: {', '.join(CHANNELS)}."
    )


def _match_category_entry(category: str | None, table: dict) -> object | None:
    key = (category or "").strip().lower()
    if not key:
        return None
    if key in table:
        return table[key]
    best_key = ""
    best_val = None
    for candidate, val in table.items():
        if candidate in key or key in candidate:
            if len(candidate) > len(best_key):
                best_key = candidate
                best_val = val
    return best_val


def _get_prior_affinities(category: str | None) -> dict[ChannelId, float]:
    matched = _match_category_entry(category, _CATEGORY_AFFINITIES)
    if isinstance(matched, dict):
        return matched
    return _DEFAULT_AFFINITIES


def suggest_audience_segment(
    product: Product,
    *,
    states: str | Sequence[str] | None = None,
) -> AudienceSegment:
    """Suggest Indian audience targeting attributes for a product."""
    resolved_geos = parse_states(states)
    cat_lower = (product.category or "").strip().lower()
    title_lower = (product.title or "").strip().lower()

    # Add regional auto-hint for iconic regional categories when only pan-India was given.
    if resolved_geos == ["IN"]:
        if any(tok in cat_lower or tok in title_lower for tok in ("kasavu", "mundu", "onam")):
            resolved_geos = ["IN-KL", "IN"]
        elif "pongal" in cat_lower or "pongal" in title_lower:
            resolved_geos = ["IN-TN", "IN"]

    matched_template = _match_category_entry(product.category, _CATEGORY_SEGMENT_TEMPLATES)
    if isinstance(matched_template, tuple):
        age_range, gender, interests = matched_template
    else:
        age_range, gender, interests = _DEFAULT_SEGMENT_TEMPLATE

    state_names = [_GEO_DISPLAY_NAME.get(g, g) for g in resolved_geos]
    languages: list[str] = []
    for geo in resolved_geos:
        for lang in _GEO_LANGUAGES.get(geo, ["Hindi", "English"]):
            if lang not in languages:
                languages.append(lang)

    price_band = classify_price_band(float(product.selling_price_inr))
    if price_band in ("budget", "sweet_spot"):
        price_note = "Highlight value-for-money & COD availability for impulse buyers."
    elif price_band == "mid":
        price_note = "Lead with fabric/quality close-ups and customer rating social proof."
    else:
        price_note = "Focus on styling videos, reviews, and return policy to build trust."

    return AudienceSegment(
        age_range=age_range,
        gender=gender,
        interests=list(interests),
        states=state_names,
        languages=languages,
        notes=price_note,
    )


def log_channel_result(db: Session, payload: ChannelResultCreate) -> ChannelResultRead:
    """Persist observed clicks, chats, and orders for Thompson Sampling updates."""
    channel_id = normalize_channel(payload.channel)
    cleaned_category = re.sub(r"\s+", " ", payload.category).strip()
    if not cleaned_category:
        raise ValueError("category cannot be empty.")

    row = ChannelResult(
        product_id=payload.product_id,
        category=cleaned_category,
        channel=channel_id,
        report_date=payload.report_date or date.today(),
        posts_count=payload.posts_count,
        impressions=payload.impressions,
        clicks=payload.clicks,
        chats=payload.chats,
        orders=payload.orders,
        spend_inr=payload.spend_inr,
        revenue_inr=payload.revenue_inr,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return _serialize_channel_result(row)


def list_channel_results(
    db: Session,
    *,
    channel: str | None = None,
    category: str | None = None,
    limit: int = 100,
) -> list[ChannelResultRead]:
    """List logged channel results with optional channel/category filters."""
    stmt = select(ChannelResult).order_by(
        desc(ChannelResult.report_date), desc(ChannelResult.id)
    )
    if channel:
        stmt = stmt.where(ChannelResult.channel == normalize_channel(channel))
    if category:
        stmt = stmt.where(ChannelResult.category.ilike(category.strip()))
    rows = db.execute(stmt.limit(max(limit, 1))).scalars().all()
    return [_serialize_channel_result(row) for row in rows]


def _serialize_channel_result(row: ChannelResult) -> ChannelResultRead:
    return ChannelResultRead(
        id=row.id,
        product_id=row.product_id,
        category=row.category,
        channel=row.channel,  # type: ignore[arg-type]
        report_date=row.report_date,
        posts_count=row.posts_count,
        impressions=row.impressions,
        clicks=row.clicks,
        chats=row.chats,
        orders=row.orders,
        spend_inr=f"{Decimal(row.spend_inr):.2f}",
        revenue_inr=f"{Decimal(row.revenue_inr):.2f}",
    )


def _compute_weighted_evidence(
    posts: int,
    clicks: int,
    chats: int,
    orders: int,
) -> tuple[float, float]:
    """Convert clicks/chats/orders/posts into fractional Bernoulli (successes, failures)."""
    successes = orders * 1.0 + chats * 0.30 + clicks * 0.08
    trials = max(
        successes,
        clicks * 0.25 + chats * 0.50 + orders * 1.0 + posts * 2.0,
    )
    return successes, max(0.0, trials - successes)


def rank_channels_thompson_sampling(
    db: Session,
    category: str | None,
    *,
    seed: int | None = None,
) -> list[ChannelScore]:
    """Rank all 5 channels using Beta-Bernoulli Thompson Sampling."""
    rng = random.Random(seed)
    priors = _get_prior_affinities(category)
    cat_key = (category or "").strip().lower()

    all_rows = db.execute(select(ChannelResult)).scalars().all()

    cat_stats: dict[ChannelId, list[int]] = {ch: [0, 0, 0, 0] for ch in CHANNELS}
    global_stats: dict[ChannelId, list[int]] = {ch: [0, 0, 0, 0] for ch in CHANNELS}

    for row in all_rows:
        if row.channel not in cat_stats:
            continue
        ch_id: ChannelId = row.channel  # type: ignore[assignment]
        g = global_stats[ch_id]
        g[0] += row.posts_count
        g[1] += row.clicks
        g[2] += row.chats
        g[3] += row.orders
        if cat_key and row.category.strip().lower() == cat_key:
            c = cat_stats[ch_id]
            c[0] += row.posts_count
            c[1] += row.clicks
            c[2] += row.chats
            c[3] += row.orders

    raw_entries: list[dict] = []
    for ch in CHANNELS:
        prior = priors[ch]
        alpha = 1.0 + PRIOR_STRENGTH * prior
        beta = 1.0 + PRIOR_STRENGTH * (1.0 - prior)

        c_posts, c_clicks, c_chats, c_orders = cat_stats[ch]
        cat_obs = c_posts + c_clicks + c_chats + c_orders
        cat_succ, cat_fail = _compute_weighted_evidence(
            c_posts, c_clicks, c_chats, c_orders
        )
        alpha += cat_succ
        beta += cat_fail

        used_global = False
        if cat_obs < LOW_CATEGORY_OBS_THRESHOLD:
            g_posts, g_clicks, g_chats, g_orders = global_stats[ch]
            extra_posts = max(0, g_posts - c_posts)
            extra_clicks = max(0, g_clicks - c_clicks)
            extra_chats = max(0, g_chats - c_chats)
            extra_orders = max(0, g_orders - c_orders)
            if extra_posts + extra_clicks + extra_chats + extra_orders > 0:
                used_global = True
                g_succ, g_fail = _compute_weighted_evidence(
                    extra_posts, extra_clicks, extra_chats, extra_orders
                )
                alpha += g_succ * GLOBAL_POOL_DISCOUNT
                beta += g_fail * GLOBAL_POOL_DISCOUNT

        posterior_mean = alpha / (alpha + beta)
        sample = rng.betavariate(alpha, beta)
        raw_entries.append(
            {
                "channel": ch,
                "alpha": round(alpha, 3),
                "beta": round(beta, 3),
                "posterior_mean": round(posterior_mean, 4),
                "sample": round(sample, 4),
                "sharpened": max(sample, 1e-4) ** 1.5,
                "posts": c_posts,
                "clicks": c_clicks,
                "chats": c_chats,
                "orders": c_orders,
                "used_global": used_global,
            }
        )

    total_sharpened = sum(e["sharpened"] for e in raw_entries)
    raw_entries.sort(
        key=lambda e: (e["sample"], e["posterior_mean"]),
        reverse=True,
    )

    ranked: list[ChannelScore] = []
    running_pct = 0.0
    for idx, entry in enumerate(raw_entries, start=1):
        ch: ChannelId = entry["channel"]
        meta = CHANNEL_METADATA[ch]
        if idx < len(raw_entries):
            pct = round((entry["sharpened"] / total_sharpened) * 100.0, 2)
            running_pct += pct
        else:
            pct = round(max(0.0, 100.0 - running_pct), 2)

        obs_total = entry["clicks"] + entry["chats"] + entry["orders"]
        if obs_total > 0:
            reason = (
                f"Learned from {entry['orders']} orders, {entry['chats']} chats, "
                f"{entry['clicks']} clicks (posterior mean {entry['posterior_mean']:.2f})."
            )
        elif entry["used_global"]:
            reason = (
                f"Prior affinity + cross-category channel evidence "
                f"(posterior mean {entry['posterior_mean']:.2f}); exploring for this category."
            )
        else:
            reason = (
                f"Category prior affinity ({priors[ch]:.2f}) with Thompson exploration "
                f"sample ({entry['sample']:.2f})."
            )

        ranked.append(
            ChannelScore(
                rank=idx,
                channel=ch,
                display_name=str(meta["display_name"]),
                effort_share_pct=pct,
                posterior_mean=entry["posterior_mean"],
                thompson_sample=entry["sample"],
                alpha=entry["alpha"],
                beta=entry["beta"],
                observed_posts=entry["posts"],
                observed_clicks=entry["clicks"],
                observed_chats=entry["chats"],
                observed_orders=entry["orders"],
                used_global_pool=entry["used_global"],
                manual_only=bool(meta["manual_only"]),
                recommended_action=str(meta["recommended_action"]),
                safety_note=str(meta["safety_note"]),
                reason=reason,
            )
        )
    return ranked


def recommend_channels_for_product(
    db: Session,
    product_id: int,
    *,
    states: str | Sequence[str] | None = None,
    seed: int | None = None,
) -> ProductChannelPlan:
    """Return ranked channels and audience segment for a single product."""
    product = db.get(Product, product_id)
    if product is None:
        raise LookupError(f"Product {product_id} not found.")

    segment = suggest_audience_segment(product, states=states)
    ranked = rank_channels_thompson_sampling(db, product.category, seed=seed)
    return ProductChannelPlan(
        product_id=product.id,
        title=product.title,
        category=product.category,
        selling_price_inr=f"{Decimal(product.selling_price_inr):.2f}",
        audience_segment=segment,
        ranked_channels=ranked,
    )


def _current_week_monday(as_of: date | None = None) -> date:
    target = as_of or date.today()
    return target - timedelta(days=target.weekday())


def generate_weekly_channel_plan(
    db: Session,
    *,
    product_ids: Sequence[int] | None = None,
    limit: int = 5,
    states: str | Sequence[str] | None = None,
    week_start: date | None = None,
    seed: int | None = None,
    save: bool = True,
) -> WeeklyChannelPlanPayload:
    """Generate (and persist for manual approval) a weekly channel plan."""
    resolved_states = parse_states(states)
    resolved_week_start = week_start or _current_week_monday()

    target_products: list[Product] = []
    if product_ids:
        for pid in product_ids:
            prod = db.get(Product, pid)
            if prod is not None:
                target_products.append(prod)
    else:
        recs = recommend_weekly_products(
            db,
            limit=limit,
            states=resolved_states,
        )
        for item in recs.recommendations:
            prod = db.get(Product, item.product_id)
            if prod is not None:
                target_products.append(prod)

    product_plans: list[ProductChannelPlan] = []
    effort_totals: dict[str, float] = {ch: 0.0 for ch in CHANNELS}

    for idx, product in enumerate(target_products):
        per_product_seed = (seed + idx) if seed is not None else None
        segment = suggest_audience_segment(product, states=resolved_states)
        ranked = rank_channels_thompson_sampling(
            db, product.category, seed=per_product_seed
        )
        for cs in ranked:
            effort_totals[cs.channel] += cs.effort_share_pct
        product_plans.append(
            ProductChannelPlan(
                product_id=product.id,
                title=product.title,
                category=product.category,
                selling_price_inr=f"{Decimal(product.selling_price_inr):.2f}",
                audience_segment=segment,
                ranked_channels=ranked,
            )
        )

    if product_plans:
        effort_summary = {
            ch: round(val / len(product_plans), 2)
            for ch, val in effort_totals.items()
        }
    else:
        effort_summary = {}

    payload = WeeklyChannelPlanPayload(
        week_start=resolved_week_start,
        status="pending_approval",
        states=resolved_states,
        channel_effort_summary=effort_summary,
        products=product_plans,
    )

    if save:
        plan_row = ChannelPlan(
            week_start=resolved_week_start,
            status="pending_approval",
            states=",".join(resolved_states),
            plan_json=payload.model_dump_json(),
        )
        db.add(plan_row)
        db.commit()
        db.refresh(plan_row)
        payload.plan_id = plan_row.id

    return payload


def _deserialize_plan(row: ChannelPlan) -> WeeklyChannelPlanPayload:
    data = json.loads(row.plan_json)
    data["plan_id"] = row.id
    data["status"] = row.status
    data["approval_notes"] = row.approval_notes
    data["approved_at"] = row.approved_at.isoformat() if row.approved_at else None
    return WeeklyChannelPlanPayload.model_validate(data)


def list_channel_plans(
    db: Session,
    *,
    status_filter: PlanStatus | None = None,
    limit: int = 20,
) -> list[WeeklyChannelPlanPayload]:
    """List saved weekly channel plans."""
    stmt = select(ChannelPlan).order_by(desc(ChannelPlan.created_at), desc(ChannelPlan.id))
    if status_filter is not None:
        stmt = stmt.where(ChannelPlan.status == status_filter)
    rows = db.execute(stmt.limit(max(limit, 1))).scalars().all()
    return [_deserialize_plan(row) for row in rows]


def get_channel_plan(db: Session, plan_id: int) -> WeeklyChannelPlanPayload:
    """Retrieve one saved weekly channel plan by ID."""
    row = db.get(ChannelPlan, plan_id)
    if row is None:
        raise LookupError(f"Channel plan {plan_id} not found.")
    return _deserialize_plan(row)


def review_channel_plan(
    db: Session,
    plan_id: int,
    *,
    decision: Literal["approved", "rejected"],
    approval_notes: str | None = None,
) -> WeeklyChannelPlanPayload:
    """Manually approve or reject a saved weekly channel plan."""
    row = db.get(ChannelPlan, plan_id)
    if row is None:
        raise LookupError(f"Channel plan {plan_id} not found.")
    row.status = decision
    row.approval_notes = approval_notes
    row.approved_at = (
        datetime.now(timezone.utc) if decision == "approved" else None
    )
    db.commit()
    db.refresh(row)
    return _deserialize_plan(row)
