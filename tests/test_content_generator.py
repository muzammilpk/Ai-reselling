"""Tests for Claude API content generation, honesty checks, languages, and A/B testing."""

import json
from collections.abc import Generator
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

import main
import services.content_generator as content_service
from config import get_settings
from data.database import get_db, init_db
from models import ContentPost, Product, ProductMetric
from services.content_generator import (
    ContentGenerationError,
    GeneratedVariantContent,
    ReelScene,
    ReelScript,
    VariantMetricsUpdate,
    generate_product_content_variants,
    get_ab_test_summary,
    log_variant_metrics,
    normalize_language,
    validate_variant_honesty,
)


def _make_honest_variants_json(
    price_text: str = "INR 599",
    delivery_word: str = "delivery",
    return_word: str = "7 day return policy",
) -> str:
    payload = {
        "variants": [
            {
                "variant_label": "A",
                "variant_angle": "value_clarity",
                "storefront_caption": f"Cotton Anarkali Kurti - {price_text}. Pan-India {delivery_word}. {return_word}.",
                "instagram_caption": f"Simple, breathable Cotton Anarkali Kurti at {price_text}. {delivery_word} across India, {return_word}.",
                "instagram_hashtags": ["CottonKurti", "#EthnicWear", "#MeeshoFinds"],
                "reel_script": {
                    "duration_seconds": 20,
                    "hook": "Looking for an everyday cotton kurti?",
                    "scenes": [
                        {"timestamp": "0-8s", "visual": "Show front & fabric close-up", "narration": f"Cotton Anarkali Kurti priced at {price_text}."},
                        {"timestamp": "8-16s", "visual": "Show drape & stitching", "narration": f"Pan-India {delivery_word} with {return_word}."},
                        {"timestamp": "16-20s", "visual": "Price card", "narration": "Message us to confirm size and place your order."},
                    ],
                    "cta": "Send a message to check available sizes.",
                },
                "ad_headline": f"Cotton Anarkali Kurti - {price_text}",
                "ad_body": f"Everyday Cotton Anarkali Kurti priced honestly at {price_text}. {delivery_word} available pan-India with {return_word}.",
            },
            {
                "variant_label": "B",
                "variant_angle": "styling_use_case",
                "storefront_caption": f"Easy office or festive styling: Cotton Anarkali Kurti at {price_text}. {delivery_word} & {return_word}.",
                "instagram_caption": f"Pair with jhumkas or simple flats - Cotton Anarkali Kurti for {price_text}. {delivery_word} info shown before order, {return_word}.",
                "instagram_hashtags": ["#DailyEthnic", "#KurtiStyle", "#AffordableFashion"],
                "reel_script": {
                    "duration_seconds": 25,
                    "hook": "One kurti, two easy ways to style it.",
                    "scenes": [
                        {"timestamp": "0-12s", "visual": "Casual office styling", "narration": "Simple daily wear look."},
                        {"timestamp": "12-25s", "visual": "Festive styling + price overlay", "narration": f"Only {price_text} with pan-India {delivery_word} and {return_word}."},
                    ],
                    "cta": "DM for details before ordering.",
                },
                "ad_headline": f"Style Everyday with Cotton Kurti ({price_text})",
                "ad_body": f"Versatile Cotton Anarkali Kurti at {price_text}. Clear {delivery_word} details and {return_word}.",
            },
            {
                "variant_label": "C",
                "variant_angle": "direct_practical",
                "storefront_caption": f"Price: {price_text} | {delivery_word}: Pan-India | Returns: {return_word}. Cotton Anarkali Kurti.",
                "instagram_caption": f"Quick details: Cotton Anarkali Kurti. Price {price_text}. {delivery_word} across India. {return_word}.",
                "instagram_hashtags": ["#BudgetKurti", "#EthnicStyle", "#IndiaShopping"],
                "reel_script": {
                    "duration_seconds": 15,
                    "hook": "All the details in 15 seconds.",
                    "scenes": [
                        {"timestamp": "0-15s", "visual": "Clean detail card", "narration": f"Cotton Anarkali Kurti, {price_text}, pan-India {delivery_word}, {return_word}."},
                    ],
                    "cta": "Message us to order.",
                },
                "ad_headline": f"Clear Pricing: {price_text} Cotton Kurti",
                "ad_body": f"Cotton Anarkali Kurti. Price: {price_text}. {delivery_word} across India. {return_word}.",
            },
        ]
    }
    return json.dumps(payload, ensure_ascii=False)


def test_normalize_language_supports_all_four_languages() -> None:
    """English, Malayalam, Hindi, Tamil names and ISO codes normalize cleanly."""
    assert normalize_language("English") == "english"
    assert normalize_language("en") == "english"
    assert normalize_language("Malayalam") == "malayalam"
    assert normalize_language("ml") == "malayalam"
    assert normalize_language("Hindi") == "hindi"
    assert normalize_language("hi") == "hindi"
    assert normalize_language("Tamil") == "tamil"
    assert normalize_language("ta") == "tamil"

    with pytest.raises(ValueError, match="Unsupported language"):
        normalize_language("spanish")


def test_honesty_validator_catches_fake_claims_and_missing_disclosures() -> None:
    """Validator must flag fake discounts, stock scarcity, fake reviews, and missing fields."""
    deceptive = GeneratedVariantContent(
        variant_label="A",
        variant_angle="value_clarity",
        storefront_caption="Hurry! Only 2 left! 50% off! 10,000+ happy customers love this!",
        instagram_caption="Limited stock! Mega sale! Rated 5/5!",
        instagram_hashtags=["sale"],
        reel_script=ReelScript(
            duration_seconds=20,
            hook="Flash sale!",
            scenes=[ReelScene(timestamp="0-20s", visual="Item", narration="Buy now")],
            cta="Order now",
        ),
        ad_headline="Flash Sale 50% Off",
        ad_body="No price or policy here.",
    )
    report = validate_variant_honesty(
        deceptive, price_inr=Decimal("599.00"), verified_review_count=0
    )
    assert report.passed is False
    joined = " ".join(report.warnings)
    assert "fake_discount" in joined
    assert "fake_stock_scarcity" in joined
    assert "fake_review_claim" in joined
    assert "missing the actual price" in joined
    assert "Missing delivery" in joined
    assert "Missing return" in joined


def test_reel_script_enforces_15_to_30_second_duration() -> None:
    """ReelScript must reject scripts shorter than 15s or longer than 30s."""
    with pytest.raises(ValueError):
        ReelScript(
            duration_seconds=10,
            hook="Too short",
            scenes=[ReelScene(timestamp="0-10s", visual="x", narration="y")],
            cta="DM",
        )
    with pytest.raises(ValueError):
        ReelScript(
            duration_seconds=45,
            hook="Too long",
            scenes=[ReelScene(timestamp="0-45s", visual="x", narration="y")],
            cta="DM",
        )


def test_generate_three_variants_persists_and_tracks_ab_winner(
    db_session: Session,
) -> None:
    """Generating creates 3 compliant variants in content_posts and logs the best one."""
    product = Product(
        title="Cotton Anarkali Kurti",
        category="Women Ethnic",
        cost_price_inr=Decimal("320.00"),
        selling_price_inr=Decimal("599.00"),
        return_policy="7 day easy return",
    )
    db_session.add(product)
    db_session.commit()
    db_session.add(ProductMetric(product_id=product.id, rating=4.3, reviews_count=25))
    db_session.commit()

    captured_prompts: dict[str, str] = {}

    def fake_claude(system_prompt: str, user_prompt: str) -> str:
        captured_prompts["system"] = system_prompt
        captured_prompts["user"] = user_prompt
        return "```json\n" + _make_honest_variants_json() + "\n```"

    res = generate_product_content_variants(
        db_session,
        product.id,
        language="malayalam",
        delivery_info="4-6 day pan-India delivery",
        llm_callable=fake_claude,
    )

    assert "Malayalam" in captured_prompts["user"]
    assert "NEVER invent discounts" in captured_prompts["system"]
    assert "4-6 day pan-India delivery" in captured_prompts["user"]
    assert "7 day easy return" in captured_prompts["user"]
    assert "25 reviews" in captured_prompts["user"]

    assert res.language == "malayalam"
    assert len(res.variants) == 3
    assert [v.variant_label for v in res.variants] == ["A", "B", "C"]
    assert all(v.compliance.passed for v in res.variants)
    assert all(15 <= v.content.reel_script.duration_seconds <= 30 for v in res.variants)
    assert db_session.query(ContentPost).count() == 3

    # Log response metrics: Variant B outperforms A and C.
    var_a, var_b, var_c = res.variants
    log_variant_metrics(
        db_session,
        var_a.id,
        VariantMetricsUpdate(views=500, likes=20, clicks=10, chats=2, orders=0),
    )
    log_variant_metrics(
        db_session,
        var_c.id,
        VariantMetricsUpdate(views=300, likes=10, clicks=5, chats=1, orders=1),
    )
    summary = log_variant_metrics(
        db_session,
        var_b.id,
        VariantMetricsUpdate(views=600, likes=35, clicks=18, chats=6, orders=3),
    )

    assert summary.winner_post_id == var_b.id
    assert summary.winner_variant_label == "B"
    assert summary.variants[0].variant_label == "B"
    assert summary.variants[0].is_winner is True
    assert summary.variants[1].is_winner is False
    assert summary.variants[2].is_winner is False

    # Adding incremental orders to C flips the winner automatically (26.5 + 76.0 = 102.5 > 94.0).
    updated = log_variant_metrics(
        db_session,
        var_c.id,
        VariantMetricsUpdate(mode="add", orders=6, chats=4),
    )
    assert updated.winner_post_id == var_c.id
    assert updated.winner_variant_label == "C"
    assert get_ab_test_summary(db_session, res.ab_group_id).winner_variant_label == "C"


def test_missing_api_key_and_wrong_variant_count_handled(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing ANTHROPIC_API_KEY raises ValueError; malformed variant counts raise error."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    get_settings.cache_clear()

    product = Product(
        title="Kurti",
        category="Ethnic",
        cost_price_inr=Decimal("200.00"),
        selling_price_inr=Decimal("499.00"),
    )
    db_session.add(product)
    db_session.commit()

    with pytest.raises(ValueError, match="ANTHROPIC_API_KEY"):
        generate_product_content_variants(db_session, product.id, language="hindi")

    with pytest.raises(ContentGenerationError, match="Expected exactly 3"):
        generate_product_content_variants(
            db_session,
            product.id,
            language="tamil",
            llm_callable=lambda _s, _u: json.dumps({"variants": [{}]}),
        )

    get_settings.cache_clear()


def test_content_endpoints_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
    test_engine: Engine,
) -> None:
    """Verify /content/generate, /content/variants, metrics, and A/B summary routes."""
    monkeypatch.setattr(main, "init_db", lambda: init_db(test_engine))
    monkeypatch.setattr(
        content_service,
        "_call_claude_api",
        lambda _s, _u: _make_honest_variants_json(),
    )
    app = main.create_app()
    testing_session_local = sessionmaker(
        bind=test_engine, autocommit=False, autoflush=False, future=True
    )

    def override_get_db() -> Generator[Session, None, None]:
        db = testing_session_local()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db

    with testing_session_local() as db:
        product = Product(
            title="Cotton Anarkali Kurti",
            category="Women Ethnic",
            cost_price_inr=Decimal("320.00"),
            selling_price_inr=Decimal("599.00"),
            return_policy="7 day easy return",
        )
        db.add(product)
        db.commit()
        product_id = product.id

    with TestClient(app) as client:
        gen_resp = client.post(
            "/content/generate",
            json={"product_id": product_id, "language": "English"},
        )
        assert gen_resp.status_code == 201
        gen_data = gen_resp.json()
        ab_group_id = gen_data["ab_group_id"]
        assert len(gen_data["variants"]) == 3
        first_post_id = gen_data["variants"][0]["id"]

        list_resp = client.get(f"/content/variants?product_id={product_id}&language=en")
        assert list_resp.status_code == 200
        assert len(list_resp.json()) == 3

        metrics_resp = client.post(
            f"/content/variants/{first_post_id}/metrics",
            json={"views": 200, "likes": 15, "clicks": 8, "chats": 3, "orders": 1},
        )
        assert metrics_resp.status_code == 200
        assert metrics_resp.json()["winner_post_id"] == first_post_id

        summary_resp = client.get(f"/content/ab-tests/{ab_group_id}")
        assert summary_resp.status_code == 200
        assert summary_resp.json()["winner_variant_label"] == "A"

        assert client.get("/content/ab-tests/nonexistent").status_code == 404
