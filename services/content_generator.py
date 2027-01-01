"""Claude API product content generator with honesty checks and A/B testing.

Generates 3 distinct variants (A, B, C) per product in English, Malayalam,
Hindi, or Tamil. Each variant includes:
    - Storefront caption / product blurb
    - Instagram caption and hashtags
    - Reel script (15 to 30 seconds)
    - Ad headline and body

Honesty & compliance policy:
    - Only verifiable claims grounded in actual product data.
    - No fake discounts, fake stock counts, or made-up reviews/ratings.
    - Must include actual price, delivery info, and return policy.

Generated variants are stored in ``content_posts`` linked by ``ab_group_id``
so response metrics can be logged and the winning variant automatically flagged.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from config import get_settings
from models.content import ContentPost
from models.product import Product, ProductMetric

SupportedLanguage = Literal["english", "malayalam", "hindi", "tamil"]

SUPPORTED_LANGUAGES: dict[str, SupportedLanguage] = {
    "english": "english",
    "en": "english",
    "malayalam": "malayalam",
    "ml": "malayalam",
    "hindi": "hindi",
    "hi": "hindi",
    "tamil": "tamil",
    "ta": "tamil",
}

LANGUAGE_DISPLAY_NAMES: dict[SupportedLanguage, str] = {
    "english": "English",
    "malayalam": "Malayalam",
    "hindi": "Hindi",
    "tamil": "Tamil",
}

DEFAULT_DELIVERY_INFO = "Pan-India delivery; exact ETA shown before order confirmation."
DEFAULT_RETURN_POLICY = "Return/exchange policy confirmed before placing the order."

VARIANT_ANGLES: tuple[tuple[str, str], ...] = (
    ("A", "value_clarity"),
    ("B", "styling_use_case"),
    ("C", "direct_practical"),
)

# Banned deceptive phrases (fake discounts, fake stock scarcity, fake reviews).
_BANNED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "fake_discount",
        re.compile(
            r"\b(?:\d{1,2}\s*%\s*off|flat\s+\d+\s*%|mega\s+sale|flash\s+sale|"
            r"limited[\s\-]+time\s+offer|clearance\s+sale|bumper\s+discount|"
            r"unbelievable\s+discount|mrp\s*₹?\s*\d+)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "fake_stock_scarcity",
        re.compile(
            r"\b(?:only\s+\d+\s+left|last\s+(?:piece|few\s+pieces|chance)|"
            r"selling\s+(?:out\s+)?fast|almost\s+gone|limited\s+stock|"
            r"stock\s+running\s+out|hurry\s+up|hurry!|grab\s+before\s+gone)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "fake_review_claim",
        re.compile(
            r"\b(?:\d+[,\d]*\+?\s*happy\s+customers|guaranteed\s+5[\s\-]*star|"
            r"#\s*1\s+bestseller|no\.?\s*1\s+bestseller|everyone\s+loves\s+this|"
            r"thousands\s+of\s+happy|100%\s+guaranteed\s+satisfaction)\b",
            re.IGNORECASE,
        ),
    ),
)

_DELIVERY_KEYWORDS: tuple[str, ...] = (
    "delivery",
    "deliver",
    "shipping",
    "ship",
    "dispatch",
    "cod",
    "ഡെലിവറി",
    "ഷിപ്പിംഗ്",
    "डिलीवरी",
    "शिपिंग",
    "டெலிவரி",
    "ஷிப்பிங்",
)

_RETURN_KEYWORDS: tuple[str, ...] = (
    "return",
    "exchange",
    "refund",
    "no return",
    "റിട്ടേൺ",
    "എക്സ്ചേഞ്ച്",
    "रिटर्न",
    "एक्सचेंज",
    "रिफंड",
    "ரிட்டர்ன்",
    "மாற்றம்",
)

LLMCallable = Callable[[str, str], str]


class ContentGenerationError(RuntimeError):
    """Raised when Claude API generation fails or returns unusable output."""


class ReelScene(BaseModel):
    """Timed visual/audio beat within a 15-30 second Reel script."""

    timestamp: str
    visual: str
    narration: str


class ReelScript(BaseModel):
    """Structured 15-30 second vertical video script."""

    duration_seconds: int = Field(ge=15, le=30)
    hook: str
    scenes: list[ReelScene] = Field(min_length=1)
    cta: str


class GeneratedVariantContent(BaseModel):
    """All copy assets generated for one A/B variant."""

    variant_label: Literal["A", "B", "C"]
    variant_angle: str
    storefront_caption: str
    instagram_caption: str
    instagram_hashtags: list[str]
    reel_script: ReelScript
    ad_headline: str
    ad_body: str

    @field_validator("instagram_hashtags")
    @classmethod
    def _clean_hashtags(cls, tags: list[str]) -> list[str]:
        cleaned: list[str] = []
        for tag in tags:
            stripped = tag.strip().replace(" ", "")
            if not stripped:
                continue
            if not stripped.startswith("#"):
                stripped = f"#{stripped}"
            if stripped not in cleaned:
                cleaned.append(stripped)
        return cleaned


class ComplianceReport(BaseModel):
    """Result of checking a generated variant against honesty and disclosure rules."""

    passed: bool
    warnings: list[str] = Field(default_factory=list)


class StoredVariantRead(BaseModel):
    """A persisted ``content_posts`` A/B variant with response metrics."""

    id: int
    product_id: int | None = None
    ab_group_id: str | None = None
    language: str | None = None
    variant_label: str | None = None
    variant_angle: str | None = None
    status: str
    content: GeneratedVariantContent
    compliance: ComplianceReport
    views: int = 0
    likes: int = 0
    comments: int = 0
    shares: int = 0
    clicks: int = 0
    chats: int = 0
    orders: int = 0
    response_score: float = 0.0
    is_winner: bool = False


class GenerateContentResponse(BaseModel):
    """Response payload containing 3 saved A/B variants for one product."""

    ab_group_id: str
    product_id: int
    product_title: str
    language: SupportedLanguage
    delivery_info: str
    return_policy: str
    variants: list[StoredVariantRead]


class VariantMetricsUpdate(BaseModel):
    """Observed response metrics for one generated content variant."""

    mode: Literal["replace", "add"] = "replace"
    views: int = Field(default=0, ge=0)
    likes: int = Field(default=0, ge=0)
    comments: int = Field(default=0, ge=0)
    shares: int = Field(default=0, ge=0)
    clicks: int = Field(default=0, ge=0)
    chats: int = Field(default=0, ge=0)
    orders: int = Field(default=0, ge=0)


class ABTestSummaryResponse(BaseModel):
    """Comparison of all variants in an A/B test group with winner highlighted."""

    ab_group_id: str
    product_id: int | None = None
    language: str | None = None
    winner_post_id: int | None = None
    winner_variant_label: str | None = None
    variants: list[StoredVariantRead] = Field(default_factory=list)


def normalize_language(value: str) -> SupportedLanguage:
    """Normalize a language name or ISO code to English/Malayalam/Hindi/Tamil."""
    cleaned = value.strip().lower()
    if cleaned in SUPPORTED_LANGUAGES:
        return SUPPORTED_LANGUAGES[cleaned]
    raise ValueError(
        f"Unsupported language: {value!r}. "
        "Supported languages: English, Malayalam, Hindi, Tamil."
    )


def compute_response_score(
    *,
    views: int,
    likes: int,
    comments: int,
    shares: int,
    clicks: int,
    chats: int,
    orders: int,
) -> float:
    """Compute weighted A/B response score prioritizing orders, chats, and clicks."""
    score = (
        orders * 10.0
        + chats * 4.0
        + clicks * 1.5
        + shares * 0.8
        + comments * 0.5
        + likes * 0.2
        + views * 0.01
    )
    return round(score, 2)


def validate_variant_honesty(
    variant: GeneratedVariantContent,
    *,
    price_inr: Decimal,
    verified_review_count: int = 0,
) -> ComplianceReport:
    """Check generated copy for banned deceptive phrases and required disclosures."""
    warnings: list[str] = []
    combined_copy = " ".join(
        [
            variant.storefront_caption,
            variant.instagram_caption,
            variant.ad_headline,
            variant.ad_body,
            variant.reel_script.hook,
            " ".join(scene.narration for scene in variant.reel_script.scenes),
            variant.reel_script.cta,
        ]
    )

    for label, pattern in _BANNED_PATTERNS:
        match = pattern.search(combined_copy)
        if match:
            warnings.append(f"Disallowed {label} phrase detected: {match.group(0)!r}.")

    # Flag rating/review claims when the product has no verified reviews in the DB.
    if verified_review_count == 0 and re.search(
        r"\b(?:rated\s+\d(?:\.\d)?\s*/\s*5|\d+\s+reviews?)\b",
        combined_copy,
        re.IGNORECASE,
    ):
        warnings.append("Copy cites ratings/reviews, but product has 0 verified reviews.")

    # Check actual price digits appear in key customer-facing copy.
    price_int_str = str(int(price_inr))
    price_exact_str = f"{price_inr:.2f}"
    for field_name, text in (
        ("storefront_caption", variant.storefront_caption),
        ("instagram_caption", variant.instagram_caption),
        ("ad_body", variant.ad_body),
    ):
        digits_only = text.replace(",", "")
        if price_int_str not in digits_only and price_exact_str not in digits_only:
            warnings.append(
                f"{field_name} is missing the actual price ({price_int_str})."
            )

    lowered = combined_copy.lower()
    if not any(kw in lowered for kw in _DELIVERY_KEYWORDS):
        warnings.append("Missing delivery/shipping information.")
    if not any(kw in lowered for kw in _RETURN_KEYWORDS):
        warnings.append("Missing return/exchange policy information.")

    return ComplianceReport(passed=len(warnings) == 0, warnings=warnings)


def _build_prompts(
    *,
    product: Product,
    language: SupportedLanguage,
    delivery_info: str,
    return_policy: str,
    latest_metric: ProductMetric | None,
) -> tuple[str, str]:
    lang_name = LANGUAGE_DISPLAY_NAMES[language]
    price_value = Decimal(product.selling_price_inr)
    price_display = (
        f"INR {int(price_value)}"
        if price_value == int(price_value)
        else f"INR {price_value:.2f}"
    )

    real_rating_line = "No verified rating or review count available (do NOT mention ratings/reviews)."
    if latest_metric is not None and (
        latest_metric.rating is not None or latest_metric.reviews_count > 0
    ):
        parts: list[str] = []
        if latest_metric.rating is not None:
            parts.append(f"rating {latest_metric.rating}/5")
        if latest_metric.reviews_count > 0:
            parts.append(f"{latest_metric.reviews_count} reviews")
        real_rating_line = "Verified stats (optional to mention honestly): " + ", ".join(parts)

    system_prompt = (
        "You are an honest e-commerce copywriter for a Meesho reselling business in India. "
        "Strict rules:\n"
        "1. Write ALL customer-facing copy naturally in the requested language.\n"
        "2. ONLY make honest, verifiable claims grounded strictly in the provided product facts.\n"
        "3. NEVER invent discounts (no '50% off', 'mega sale', 'flash sale', 'limited time offer', fake MRP).\n"
        "4. NEVER invent stock scarcity (no 'only 2 left', 'selling fast', 'last piece', 'hurry', 'limited stock').\n"
        "5. NEVER fabricate customer reviews, testimonials, or star ratings.\n"
        "6. EVERY variant MUST clearly include the actual price, delivery info, and return policy "
        "inside storefront_caption, instagram_caption, and ad_body.\n"
        "7. Each reel_script MUST have duration_seconds between 15 and 30.\n"
        "8. Output ONLY valid JSON matching the exact requested schema — no markdown commentary."
    )

    angles_desc = "\n".join(
        f'- Variant "{label}" (variant_angle: "{angle}")'
        for label, angle in VARIANT_ANGLES
    )
    user_prompt = (
        f"Language: {lang_name}\n"
        f"Product facts:\n"
        f"- Title: {product.title}\n"
        f"- Category: {product.category or 'General'}\n"
        f"- Selling Price: {price_display}\n"
        f"- Description: {product.description or 'Not provided'}\n"
        f"- Delivery Info: {delivery_info}\n"
        f"- Return Policy: {return_policy}\n"
        f"- {real_rating_line}\n\n"
        f"Generate exactly 3 distinct A/B testing variants:\n{angles_desc}\n\n"
        "Return strict JSON with this exact shape:\n"
        "{\n"
        '  "variants": [\n'
        "    {\n"
        '      "variant_label": "A",\n'
        '      "variant_angle": "value_clarity",\n'
        '      "storefront_caption": "...",\n'
        '      "instagram_caption": "...",\n'
        '      "instagram_hashtags": ["#tag1", "#tag2"],\n'
        '      "reel_script": {\n'
        '        "duration_seconds": 20,\n'
        '        "hook": "...",\n'
        '        "scenes": [\n'
        '          {"timestamp": "0-5s", "visual": "...", "narration": "..."}\n'
        "        ],\n"
        '        "cta": "..."\n'
        "      },\n"
        '      "ad_headline": "...",\n'
        '      "ad_body": "..."\n'
        "    }\n"
        "  ]\n"
        "}"
    )
    return system_prompt, user_prompt


def _call_claude_api(system_prompt: str, user_prompt: str) -> str:
    settings = get_settings()
    if not settings.anthropic_api_key:
        raise ValueError(
            "ANTHROPIC_API_KEY is not configured. Set it in .env or environment variables."
        )
    try:
        import anthropic
    except ImportError as exc:
        raise ContentGenerationError(
            "anthropic SDK is not installed. Run `pip install anthropic`."
        ) from exc

    try:
        client = anthropic.Anthropic(api_key=settings.anthropic_api_key)
        response = client.messages.create(
            model=settings.anthropic_model,
            max_tokens=3000,
            system=system_prompt,
            messages=[{"role": "user", "content": user_prompt}],
        )
    except Exception as exc:  # noqa: BLE001 — surface API/network failure clearly
        raise ContentGenerationError(f"Claude API request failed: {exc}") from exc

    text_chunks = [
        block.text for block in response.content if getattr(block, "type", None) == "text"
    ]
    if not text_chunks:
        raise ContentGenerationError("Claude API returned an empty response.")
    return "\n".join(text_chunks)


def _extract_json_payload(raw_text: str) -> dict:
    cleaned = raw_text.strip()
    fence_match = re.search(r"```(?:json)?\s*(.*?)\s*```", cleaned, re.DOTALL)
    if fence_match:
        cleaned = fence_match.group(1).strip()
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise ContentGenerationError(
            f"Claude API output was not valid JSON: {exc}"
        ) from exc
    if not isinstance(data, dict) or not isinstance(data.get("variants"), list):
        raise ContentGenerationError(
            "Claude API JSON must contain a 'variants' list."
        )
    return data


def _latest_metric_for_product(db: Session, product_id: int) -> ProductMetric | None:
    return db.execute(
        select(ProductMetric)
        .where(ProductMetric.product_id == product_id)
        .order_by(desc(ProductMetric.recorded_at), desc(ProductMetric.id))
        .limit(1)
    ).scalars().first()


def _serialize_post(post: ContentPost) -> StoredVariantRead:
    raw = json.loads(post.body_json or "{}")
    compliance = ComplianceReport.model_validate(
        raw.get("compliance", {"passed": True, "warnings": []})
    )
    content = GeneratedVariantContent.model_validate(raw["content"])
    return StoredVariantRead(
        id=post.id,
        product_id=post.product_id,
        ab_group_id=post.ab_group_id,
        language=post.language,
        variant_label=post.variant_label,
        variant_angle=post.variant_angle,
        status=post.status,
        content=content,
        compliance=compliance,
        views=post.views,
        likes=post.likes,
        comments=post.comments,
        shares=post.shares,
        clicks=post.clicks,
        chats=post.chats,
        orders=post.orders,
        response_score=post.response_score,
        is_winner=post.is_winner,
    )


def generate_product_content_variants(
    db: Session,
    product_id: int,
    *,
    language: str = "english",
    delivery_info: str | None = None,
    return_policy: str | None = None,
    llm_callable: LLMCallable | None = None,
) -> GenerateContentResponse:
    """Generate and persist 3 A/B content variants for a product via Claude API."""
    product = db.get(Product, product_id)
    if product is None:
        raise LookupError(f"Product {product_id} not found.")

    lang = normalize_language(language)
    resolved_delivery = (delivery_info or "").strip() or DEFAULT_DELIVERY_INFO
    resolved_return = (
        (return_policy or "").strip()
        or (product.return_policy or "").strip()
        or DEFAULT_RETURN_POLICY
    )
    latest_metric = _latest_metric_for_product(db, product.id)
    verified_reviews = latest_metric.reviews_count if latest_metric else 0

    system_prompt, user_prompt = _build_prompts(
        product=product,
        language=lang,
        delivery_info=resolved_delivery,
        return_policy=resolved_return,
        latest_metric=latest_metric,
    )

    caller = llm_callable or _call_claude_api
    raw_output = caller(system_prompt, user_prompt)
    parsed = _extract_json_payload(raw_output)

    raw_variants = parsed["variants"]
    if len(raw_variants) != 3:
        raise ContentGenerationError(
            f"Expected exactly 3 A/B variants from Claude, got {len(raw_variants)}."
        )

    ab_group_id = uuid.uuid4().hex[:16]
    price_inr = Decimal(product.selling_price_inr)
    stored_posts: list[ContentPost] = []

    for idx, raw_variant in enumerate(raw_variants):
        expected_label, expected_angle = VARIANT_ANGLES[idx]
        raw_copy = dict(raw_variant)
        raw_copy.setdefault("variant_label", expected_label)
        raw_copy.setdefault("variant_angle", expected_angle)
        variant = GeneratedVariantContent.model_validate(raw_copy)
        compliance = validate_variant_honesty(
            variant,
            price_inr=price_inr,
            verified_review_count=verified_reviews,
        )

        post = ContentPost(
            product_id=product.id,
            platform="multi_channel",
            content_type="ab_variant",
            language=lang,
            ab_group_id=ab_group_id,
            variant_label=variant.variant_label,
            variant_angle=variant.variant_angle,
            title=variant.ad_headline[:255],
            caption=variant.instagram_caption,
            hashtags=" ".join(variant.instagram_hashtags),
            body_json=json.dumps(
                {
                    "content": variant.model_dump(),
                    "compliance": compliance.model_dump(),
                },
                ensure_ascii=False,
            ),
            media_url=product.image_url,
            status="draft",
        )
        db.add(post)
        stored_posts.append(post)

    db.commit()
    for post in stored_posts:
        db.refresh(post)

    return GenerateContentResponse(
        ab_group_id=ab_group_id,
        product_id=product.id,
        product_title=product.title,
        language=lang,
        delivery_info=resolved_delivery,
        return_policy=resolved_return,
        variants=[_serialize_post(post) for post in stored_posts],
    )


def _refresh_ab_group_winner(db: Session, ab_group_id: str) -> None:
    group_posts = db.execute(
        select(ContentPost).where(ContentPost.ab_group_id == ab_group_id)
    ).scalars().all()
    if not group_posts:
        return

    for post in group_posts:
        post.is_winner = False

    best = max(
        group_posts,
        key=lambda p: (p.response_score, p.orders, p.chats, p.clicks, p.views),
    )
    if best.response_score > 0:
        best.is_winner = True


def log_variant_metrics(
    db: Session,
    post_id: int,
    payload: VariantMetricsUpdate,
) -> ABTestSummaryResponse:
    """Record engagement/conversion metrics for a variant and recompute A/B winner."""
    post = db.get(ContentPost, post_id)
    if post is None or not post.ab_group_id:
        raise LookupError(f"A/B content variant {post_id} not found.")

    if payload.mode == "add":
        post.views += payload.views
        post.likes += payload.likes
        post.comments += payload.comments
        post.shares += payload.shares
        post.clicks += payload.clicks
        post.chats += payload.chats
        post.orders += payload.orders
    else:
        post.views = payload.views
        post.likes = payload.likes
        post.comments = payload.comments
        post.shares = payload.shares
        post.clicks = payload.clicks
        post.chats = payload.chats
        post.orders = payload.orders

    post.response_score = compute_response_score(
        views=post.views,
        likes=post.likes,
        comments=post.comments,
        shares=post.shares,
        clicks=post.clicks,
        chats=post.chats,
        orders=post.orders,
    )
    _refresh_ab_group_winner(db, post.ab_group_id)
    db.commit()
    return get_ab_test_summary(db, post.ab_group_id)


def get_ab_test_summary(db: Session, ab_group_id: str) -> ABTestSummaryResponse:
    """Return all variants for an A/B group ranked by response score."""
    posts = db.execute(
        select(ContentPost)
        .where(ContentPost.ab_group_id == ab_group_id)
        .order_by(
            desc(ContentPost.response_score),
            desc(ContentPost.orders),
            desc(ContentPost.chats),
            ContentPost.variant_label,
        )
    ).scalars().all()
    if not posts:
        raise LookupError(f"A/B test group {ab_group_id!r} not found.")

    winner = next((p for p in posts if p.is_winner), None)
    return ABTestSummaryResponse(
        ab_group_id=ab_group_id,
        product_id=posts[0].product_id,
        language=posts[0].language,
        winner_post_id=winner.id if winner else None,
        winner_variant_label=winner.variant_label if winner else None,
        variants=[_serialize_post(post) for post in posts],
    )


def list_content_variants(
    db: Session,
    *,
    product_id: int | None = None,
    language: str | None = None,
    ab_group_id: str | None = None,
    limit: int = 50,
) -> list[StoredVariantRead]:
    """List persisted A/B content variants with optional filters."""
    stmt = (
        select(ContentPost)
        .where(ContentPost.body_json.is_not(None))
        .order_by(desc(ContentPost.created_at), desc(ContentPost.id))
    )
    if product_id is not None:
        stmt = stmt.where(ContentPost.product_id == product_id)
    if language is not None:
        stmt = stmt.where(ContentPost.language == normalize_language(language))
    if ab_group_id is not None:
        stmt = stmt.where(ContentPost.ab_group_id == ab_group_id)
    posts = db.execute(stmt.limit(max(limit, 1))).scalars().all()
    return [_serialize_post(post) for post in posts]
