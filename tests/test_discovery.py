"""Tests for the user-initiated /discovery pipeline, Telegram alerts, exports, and learning."""

import csv
import io
import json
import py_compile
from collections.abc import Generator
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

import main
import services.relevance as rel_mod
from config import get_settings
from data.database import get_db, init_db
from discovery import (
    CandidateCreateRequest,
    TelegramBotClient,
    create_candidate,
    export_shopify_csv,
    export_woocommerce_csv,
    generate_discovery_keywords,
    get_feedback_learning_summary,
    handle_candidate_decision,
    import_candidates_from_csv,
    parse_callback_data,
    publish_draft_listing,
    score_candidate,
    send_daily_alerts,
)
from models import (
    AIDecisionLog,
    Customer,
    DiscoveryCandidate,
    DiscoveryKeyword,
    Listing,
    Order,
    Product,
)
from services.product_scoring import compute_promotion_score, get_discovery_feedback_stats
from services.relevance import TrendFetchResult


def _rising_trend(_category: str, _geo: str, _timeframe: str) -> TrendFetchResult:
    return TrendFetchResult(score=78.0, direction="rising")


def _mock_llm_for_draft(_sys: str, user_prompt: str) -> str:
    payload = {
        "variants": [
            {
                "variant_label": lbl,
                "variant_angle": angle,
                "storefront_caption": "Kasavu Saree - INR 799. Pan-India delivery with 7 day return policy.",
                "instagram_caption": "Kasavu Saree at INR 799. Clear delivery info and 7 day return policy.",
                "instagram_hashtags": ["#KasavuSaree", "#OnamStyle", "#KeralaEthnic"],
                "reel_script": {
                    "duration_seconds": 20,
                    "hook": "Closer look at this Kasavu Saree.",
                    "scenes": [
                        {"timestamp": "0-10s", "visual": "Border close-up", "narration": "Priced at INR 799."},
                        {"timestamp": "10-20s", "visual": "Care card", "narration": "Pan-India delivery, 7 day return policy."},
                    ],
                    "cta": "View full details on our storefront.",
                },
                "ad_headline": "Kasavu Saree - INR 799",
                "ad_body": "Kasavu Saree priced at INR 799. Pan-India delivery with 7 day return policy.",
            }
            for lbl, angle in [
                ("A", "value_clarity"),
                ("B", "styling_use_case"),
                ("C", "direct_practical"),
            ]
        ]
    }
    return json.dumps(payload)


def test_keyword_generator_creates_reasons_and_detects_gaps(db_session: Session) -> None:
    """Onam 18 days out should generate Kerala saree keyword with plain-language reason & gap flag."""
    # Onam 2026 starts 2026-08-17 -> 2026-07-30 is 18 days before.
    res = generate_discovery_keywords(
        db_session,
        states=["IN-KL"],
        categories=["sarees", "kurtis"],
        as_of=date(2026, 7, 30),
        trend_fetcher=_rising_trend,
    )
    assert res.total_keywords == 2
    assert res.rising_without_candidates == 2
    saree_kw = next(k for k in res.keywords if k.category == "sarees")
    assert "Onam in 18 days" in saree_kw.reason
    assert "Kerala" in saree_kw.reason
    assert saree_kw.has_matching_candidates is False

    # Adding a matching candidate marks the keyword as covered.
    create_candidate(
        db_session,
        CandidateCreateRequest(
            name="Onam Kasavu Saree",
            category="sarees",
            supplier_price=240.0,
            rating=4.5,
            review_count=120,
            sizes="Free Size",
            source="extension",
        ),
    )
    kw_row = db_session.get(DiscoveryKeyword, saree_kw.id)
    assert kw_row is not None
    assert kw_row.has_matching_candidates is True

    # Idempotent daily regeneration keeps same row count.
    res2 = generate_discovery_keywords(
        db_session,
        states=["IN-KL"],
        categories=["sarees", "kurtis"],
        as_of=date(2026, 7, 30),
        trend_fetcher=_rising_trend,
    )
    assert res2.total_keywords == 2
    all_kws = db_session.execute(select(DiscoveryKeyword)).scalars().all()
    assert len(all_kws) == 2


def test_scoring_and_auto_reject_guardrails(db_session: Session) -> None:
    """Good candidates score cleanly; low rating, low profit, and high return risk auto-reject."""
    good = create_candidate(
        db_session,
        CandidateCreateRequest(
            name="Cotton Anarkali Kurti",
            category="kurtis",
            supplier_price=220.0,
            rating=4.4,
            review_count=200,
            return_policy="7 day return policy",
            estimated_delivery_days=4,
        ),
    )
    scored_good = score_candidate(
        db_session, good.id, as_of=date(2026, 7, 30), trend_fetcher=_rising_trend
    )
    assert scored_good.status == "scored"
    assert scored_good.recommended_price_inr is not None
    assert scored_good.expected_profit_inr is not None and scored_good.expected_profit_inr >= 50.0
    assert scored_good.auto_reject_reason is None
    assert "Score" in (scored_good.score_reason or "")

    # Low rating auto-reject
    low_rat = create_candidate(
        db_session,
        CandidateCreateRequest(
            name="Low Rated Kurti",
            category="kurtis",
            supplier_price=200.0,
            rating=2.8,
            review_count=30,
        ),
    )
    scored_low = score_candidate(
        db_session, low_rat.id, as_of=date(2026, 7, 30), trend_fetcher=_rising_trend
    )
    assert scored_low.status == "rejected"
    assert "rating" in (scored_low.auto_reject_reason or "").lower()

    # High return-rate category seeded from real order outcomes -> auto-reject
    prod = Product(
        title="Returned Dress",
        category="party_shoes",
        cost_price_inr=Decimal("200.00"),
        selling_price_inr=Decimal("599.00"),
    )
    cust = Customer(name="Test Buyer", phone="9000000011")
    db_session.add_all([prod, cust])
    db_session.flush()
    for i in range(10):
        db_session.add(
            Order(
                order_number=f"ORD-RET-{i}",
                customer_id=cust.id,
                product_id=prod.id,
                quantity=1,
                unit_price_inr=Decimal("599.00"),
                cost_price_inr=Decimal("200.00"),
                total_amount_inr=Decimal("599.00"),
                margin_inr=Decimal("399.00"),
                status="returned" if i < 7 else "delivered",
            )
        )
    db_session.commit()

    risky = create_candidate(
        db_session,
        CandidateCreateRequest(
            name="Heels Risky",
            category="party_shoes",
            supplier_price=220.0,
            rating=4.3,
            review_count=50,
        ),
    )
    scored_risky = score_candidate(
        db_session, risky.id, as_of=date(2026, 7, 30), trend_fetcher=_rising_trend
    )
    assert scored_risky.status == "rejected"
    assert "return risk" in (scored_risky.auto_reject_reason or "").lower()


def test_telegram_alerts_cap_disable_flag_and_callbacks(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dry-run default, disabled-bot guard, daily alert cap, and callback parsing work properly."""
    assert parse_callback_data("disc:approve:42") == ("approve", 42)
    assert parse_callback_data("disc:reject:7") == ("reject", 7)
    assert parse_callback_data("disc:snooze:9") == ("snooze", 9)
    assert parse_callback_data("bad:data") is None

    # Disabled Telegram bot refuses live sends cleanly.
    disabled_client = TelegramBotClient(enabled=False, dry_run_default=False)
    generate_discovery_keywords(
        db_session,
        states=["IN-KL"],
        categories=["home decor", "lighting"],
        as_of=date(2026, 10, 20),
        trend_fetcher=_rising_trend,
    )
    kw = db_session.execute(select(DiscoveryKeyword)).scalars().first()
    assert kw is not None
    send_res = disabled_client.send_keyword_gap_alert(kw, dry_run=False)
    assert send_res.sent is False
    assert "disabled" in send_res.reason.lower()

    # Cap alerts to 2/day and confirm skipped_due_to_cap increments.
    monkeypatch.setenv("DISCOVERY_DAILY_ALERT_CAP", "2")
    get_settings.cache_clear()
    try:
        for i in range(3):
            c = create_candidate(
                db_session,
                CandidateCreateRequest(
                    name=f"Diwali Lamp {i}",
                    category="diwali_special",
                    supplier_price=210.0,
                    rating=4.5,
                    review_count=100,
                ),
            )
            score_candidate(db_session, c.id, as_of=date(2026, 10, 20), trend_fetcher=_rising_trend)

        dispatch = send_daily_alerts(db_session, dry_run=True, as_of=date(2026, 10, 20))
        assert dispatch.dry_run is True
        assert dispatch.candidate_alerts_sent == 2
        assert dispatch.skipped_due_to_cap >= 1
    finally:
        get_settings.cache_clear()


def test_approve_creates_draft_only_exports_csv_and_feeds_learning(
    db_session: Session,
) -> None:
    """Approve builds draft listing + content; publish flips live; exports & learning work."""
    c1 = create_candidate(
        db_session,
        CandidateCreateRequest(
            name="Kasavu Saree",
            category="sarees",
            supplier_price=250.0,
            rating=4.6,
            review_count=180,
            sizes="Free Size, 6.2m",
            image_url="https://example.com/saree.jpg",
            return_policy="7 day return policy",
            estimated_delivery_days=5,
        ),
    )
    score_candidate(db_session, c1.id, as_of=date(2026, 7, 30), trend_fetcher=_rising_trend)

    approved = handle_candidate_decision(
        db_session,
        c1.id,
        decision="approve",
        reason="Strong Onam demand",
        llm_callable=_mock_llm_for_draft,
    )
    assert approved.status == "approved"
    assert approved.listing_id is not None
    assert approved.ab_group_id is not None

    # Listing MUST stay draft until explicit publish click!
    listing = db_session.get(Listing, approved.listing_id)
    assert listing is not None
    assert listing.status == "draft"

    # Shopify & WooCommerce draft CSV exports contain the draft row marked unpublished.
    shopify_rows = list(csv.DictReader(io.StringIO(export_shopify_csv(db_session))))
    assert len(shopify_rows) == 2  # 2 sizes
    assert shopify_rows[0]["Title"] == "Kasavu Saree"
    assert shopify_rows[0]["Published"] == "false"
    assert shopify_rows[0]["Status"] == "draft"

    woo_rows = list(csv.DictReader(io.StringIO(export_woocommerce_csv(db_session))))
    assert len(woo_rows) == 1
    assert woo_rows[0]["Name"] == "Kasavu Saree"
    assert woo_rows[0]["Published"] == "0"

    # Explicit final publish flips listing live.
    published = publish_draft_listing(db_session, c1.id)
    assert published.status == "listed"
    db_session.refresh(listing)
    assert listing.status == "listed"

    # Reject another category and verify feedback learning shifts promotion_score.
    c2 = create_candidate(
        db_session,
        CandidateCreateRequest(
            name="Weak Gadget",
            category="gadgets",
            supplier_price=240.0,
            rating=4.0,
            review_count=40,
        ),
    )
    handle_candidate_decision(db_session, c2.id, decision="reject", reason="Poor quality vibe")

    fb = get_discovery_feedback_stats(db_session)
    assert "sarees" in fb and fb["sarees"][4] > 0.5
    assert "gadgets" in fb and fb["gadgets"][4] < 0.5

    boosted, _, _, _ = compute_promotion_score(
        0.65, 0.15, 45.0, feedback_approval_rate=fb["sarees"][4], feedback_decision_count=5
    )
    penalized, _, _, _ = compute_promotion_score(
        0.65, 0.15, 45.0, feedback_approval_rate=fb["gadgets"][4], feedback_decision_count=5
    )
    assert boosted > penalized

    summary = get_feedback_learning_summary(db_session)
    assert summary.total_decisions == 2
    assert summary.approved_count == 1
    assert summary.rejected_count == 1

    logs = db_session.execute(
        select(AIDecisionLog).where(AIDecisionLog.module == "discovery")
    ).scalars().all()
    assert len(logs) >= 4


def test_discovery_endpoints_and_csv_intake_end_to_end(
    test_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify all /discovery endpoints, webhook callback, CSV intake, and dashboard compile."""
    init_db(test_engine)
    TestingSession = sessionmaker(bind=test_engine, autoflush=False, autocommit=False)
    monkeypatch.setattr(rel_mod, "fetch_pytrends_score", _rising_trend)

    def _override_get_db() -> Generator[Session, None, None]:
        session = TestingSession()
        try:
            yield session
        finally:
            session.close()

    test_app = main.create_app()
    test_app.dependency_overrides[get_db] = _override_get_db

    with TestClient(test_app) as client:
        r_kw = client.post(
            "/discovery/keywords/generate",
            json={"states": ["IN-KL"], "categories": ["sarees"]},
        )
        assert r_kw.status_code == 200
        assert r_kw.json()["total_keywords"] == 1

        r_cand = client.post(
            "/discovery/candidates",
            json={
                "meesho_url": "https://www.meesho.com/example-saree/p/12345",
                "name": "Kerala Tissue Saree",
                "category": "sarees",
                "supplier_price": 260.0,
                "rating": 4.5,
                "review_count": 90,
                "sizes": "Free Size",
                "source": "extension",
            },
        )
        assert r_cand.status_code == 201
        cid = r_cand.json()["id"]

        csv_bytes = (
            "name,category,supplier_price,my_selling_price,rating,review_count,image_url,return_policy\n"
            "Festive Kurti,kurtis,210,649,4.3,65,https://example.com/k.jpg,7 day return\n"
        ).encode("utf-8")
        r_csv = client.post(
            "/discovery/candidates/import-csv",
            files={"file": ("products.csv", csv_bytes, "text/csv")},
        )
        assert r_csv.status_code == 200
        assert len(r_csv.json()["mirrored_candidate_ids"]) == 1

        r_score = client.post("/discovery/candidates/score-all")
        assert r_score.status_code == 200
        assert len(r_score.json()) == 2

        r_alert = client.post("/discovery/alerts/send", json={"dry_run": True})
        assert r_alert.status_code == 200
        assert r_alert.json()["dry_run"] is True

        # Telegram inline Approve callback webhook creates a draft listing.
        r_wh = client.post(
            "/discovery/telegram/webhook",
            json={"callback_query": {"data": f"disc:approve:{cid}"}},
        )
        assert r_wh.status_code == 200
        assert r_wh.json()["status"] == "approved"

        r_shop = client.get("/discovery/export/shopify.csv")
        assert r_shop.status_code == 200
        assert "Kerala Tissue Saree" in r_shop.text

        r_woo = client.get("/discovery/export/woocommerce.csv")
        assert r_woo.status_code == 200
        assert "Kerala Tissue Saree" in r_woo.text

        r_pub = client.post(f"/discovery/candidates/{cid}/publish")
        assert r_pub.status_code == 200
        assert r_pub.json()["status"] == "listed"

        r_learn = client.get("/discovery/learning/stats")
        assert r_learn.status_code == 200
        assert r_learn.json()["approved_count"] == 1

        r_bm = client.get("/discovery/extension/bookmarklet")
        assert r_bm.status_code == 200
        assert r_bm.json()["bookmarklet"].startswith("javascript:")

    # Confirm updated dashboard/app.py compiles cleanly.
    app_path = Path(__file__).resolve().parent.parent / "dashboard" / "app.py"
    py_compile.compile(str(app_path), doraise=True)
