"""Tests for /ads Meta Marketing API integration, rules, audiences, and feedback loops."""

import json
from collections.abc import Generator
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, inspect, text
from sqlalchemy.orm import Session, sessionmaker

import main
from ads import (
    CreateCampaignRequest,
    MetaMarketingClient,
    RecordAdResultRequest,
    approve_ad_campaign,
    build_lookalike_campaign,
    build_retargeting_campaign,
    create_meta_campaign,
    optimize_campaign,
    record_ad_result,
)
from config import get_settings
from data.database import _create_engine, get_db, init_db
from models import (
    AIDecisionLog,
    AdCampaign,
    AdResult,
    BehaviorEvent,
    ChannelResult,
    Customer,
    Listing,
    Order,
    Product,
)
from services.content_generator import generate_product_content_variants


def _seed_product_with_three_variants(db: Session) -> Product:
    product = Product(
        title="Cotton Anarkali Kurti",
        category="Women Ethnic",
        cost_price_inr=Decimal("280.00"),
        selling_price_inr=Decimal("699.00"),
        shipping_cost_inr=Decimal("50.00"),
        return_policy="7 day easy return",
        image_url="https://example.com/kurti.jpg",
    )
    db.add(product)
    db.flush()
    db.add(
        Listing(
            product_id=product.id,
            listed_price_inr=Decimal("699.00"),
            status="listed",
        )
    )
    db.commit()

    def fake_claude(_s: str, _u: str) -> str:
        variants = []
        for label, angle in (("A", "value_clarity"), ("B", "styling_use_case"), ("C", "direct_practical")):
            variants.append(
                {
                    "variant_label": label,
                    "variant_angle": angle,
                    "storefront_caption": f"Cotton Anarkali Kurti INR 699 delivery 7 day return ({label})",
                    "instagram_caption": f"Honest Cotton Kurti INR 699 delivery 7 day return ({label})",
                    "instagram_hashtags": ["#CottonKurti"],
                    "reel_script": {
                        "duration_seconds": 20,
                        "hook": "Simple everyday kurti",
                        "scenes": [{"timestamp": "0-20s", "visual": "Showcase", "narration": "INR 699 delivery 7 day return"}],
                        "cta": "Shop on our storefront",
                    },
                    "ad_headline": f"Headline {label} — INR 699",
                    "ad_body": f"Body {label}: INR 699, pan-India delivery, 7 day return.",
                }
            )
        return json.dumps({"variants": variants})

    generate_product_content_variants(
        db, product.id, language="english", llm_callable=fake_claude
    )
    return product


def test_create_campaign_uses_3_variants_dry_run_default_and_budget_cap(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default dry_run=True, 3 content_generator creatives, and approval gate above cap."""
    monkeypatch.setenv("ADS_DRY_RUN_DEFAULT", "true")
    monkeypatch.setenv("ADS_DAILY_BUDGET_CAP_INR", "500")
    monkeypatch.setenv("ADS_DEFAULT_START_BUDGET_INR", "250")
    get_settings.cache_clear()

    product = _seed_product_with_three_variants(db_session)

    # Default budget (₹250/day) stays inside ₹200–₹300 and dry-run is ON by default.
    camp = create_meta_campaign(
        db_session,
        CreateCampaignRequest(product_id=product.id, objective="sales"),
    )
    assert camp.dry_run is True
    assert camp.status == "draft"
    assert camp.daily_budget_inr == "250.00"
    assert camp.requires_approval is False
    assert len(camp.creatives) == 3
    assert all(c.source == "content_generator" for c in camp.creatives)
    assert all(f"/storefront/products/{product.id}" in c.destination_url for c in camp.creatives)

    # Above ₹500 cap -> pending_approval & requires_approval=True.
    high = create_meta_campaign(
        db_session,
        CreateCampaignRequest(
            product_id=product.id,
            objective="traffic",
            daily_budget_inr=800.0,
        ),
    )
    assert high.requires_approval is True
    assert high.status == "pending_approval"

    mock_client = MetaMarketingClient(
        access_token="tok_test",
        ad_account_id="act_123",
        http_post=lambda _url, _data: {"success": True},
    )
    approved = approve_ad_campaign(
        db_session, high.id, dry_run=False, meta_client=mock_client
    )
    assert approved.requires_approval is False
    assert approved.status == "active"
    assert approved.approved_at is not None

    assert db_session.query(AIDecisionLog).filter_by(module="ads").count() == 3
    get_settings.cache_clear()


def test_auto_pause_scale_up_and_thompson_sampling_feedback(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test hold -> auto-pause (losing) vs +20%/day scale-up (winner) & cap guard."""
    monkeypatch.setenv("ADS_MIN_SPEND_BEFORE_PAUSE_INR", "300")
    monkeypatch.setenv("ADS_DAILY_BUDGET_CAP_INR", "500")
    monkeypatch.setenv("ADS_MAX_DAILY_BUDGET_INCREASE_PCT", "20")
    get_settings.cache_clear()

    product = _seed_product_with_three_variants(db_session)

    # Mock live Meta HTTP client to confirm dry_run=False calls Graph API cleanly.
    calls: list[tuple[str, dict]] = []
    client = MetaMarketingClient(
        access_token="tok_test",
        ad_account_id="act_123",
        pixel_id="px_1",
        http_post=lambda url, data: (calls.append((url, data)) or {"id": "meta_live_1"}),
    )

    loser = create_meta_campaign(
        db_session,
        CreateCampaignRequest(
            product_id=product.id, objective="sales", daily_budget_inr=250.0, dry_run=False
        ),
        meta_client=client,
    )
    # Insufficient spend (< 300) -> hold
    record_ad_result(
        db_session,
        loser.id,
        RecordAdResultRequest(impressions=1000, clicks=30, conversions=0, spend_inr=Decimal("150.00")),
    )
    hold_dec = optimize_campaign(db_session, loser.id, dry_run=False, meta_client=client)
    assert hold_dec.action == "hold_insufficient_spend"

    # Spend hits ₹400 with 0 purchases -> auto-pause!
    record_ad_result(
        db_session,
        loser.id,
        RecordAdResultRequest(
            report_date=date(2026, 12, 2),
            impressions=2000,
            clicks=40,
            conversions=0,
            spend_inr=Decimal("250.00"),
        ),
    )
    pause_dec = optimize_campaign(db_session, loser.id, dry_run=False, meta_client=client)
    assert pause_dec.action == "auto_pause"
    assert pause_dec.new_status == "paused"
    assert db_session.get(AdCampaign, loser.id).status == "paused"

    # Winner campaign: spend ₹400, 4 purchases (CPP = ₹100 << profit/order ~₹260) -> +20%/day!
    winner = create_meta_campaign(
        db_session,
        CreateCampaignRequest(
            product_id=product.id, objective="sales", daily_budget_inr=250.0, dry_run=False
        ),
        meta_client=client,
    )
    res_row = record_ad_result(
        db_session,
        winner.id,
        RecordAdResultRequest(
            report_date=date(2026, 12, 3),
            impressions=5000,
            clicks=180,
            conversions=4,
            spend_inr=Decimal("400.00"),
            revenue_inr=Decimal("2796.00"),
        ),
    )
    assert res_row.cost_per_purchase_inr == "100.00"
    assert res_row.fed_to_channel_planner is True

    scale_dec = optimize_campaign(db_session, winner.id, dry_run=False, meta_client=client)
    assert scale_dec.action == "scale_up"
    assert scale_dec.old_daily_budget_inr == 250.0
    assert scale_dec.new_daily_budget_inr == 300.0  # exactly +20%

    # Winner near cap (₹450 -> ₹540 > ₹500 cap) -> requires approval!
    near_cap = create_meta_campaign(
        db_session,
        CreateCampaignRequest(
            product_id=product.id, objective="sales", daily_budget_inr=450.0, dry_run=False
        ),
        meta_client=client,
    )
    record_ad_result(
        db_session,
        near_cap.id,
        RecordAdResultRequest(
            report_date=date(2026, 12, 4),
            impressions=4000,
            clicks=150,
            conversions=5,
            spend_inr=Decimal("450.00"),
            revenue_inr=Decimal("3495.00"),
        ),
    )
    cap_dec = optimize_campaign(db_session, near_cap.id, dry_run=False, meta_client=client)
    assert cap_dec.action == "scale_requires_approval"
    assert cap_dec.requires_approval is True
    assert cap_dec.proposed_daily_budget_inr == 540.0
    assert cap_dec.new_daily_budget_inr == 450.0

    # Confirm outcomes flowed into ad_results AND channel_results (meta_ads) for Thompson Sampling!
    assert db_session.query(AdResult).count() == 4
    assert db_session.query(ChannelResult).filter_by(channel="meta_ads").count() == 4
    assert len(calls) > 0
    get_settings.cache_clear()


def test_retargeting_and_lookalike_audiences_from_behavior_events(
    db_session: Session,
) -> None:
    """Retargeting excludes buyers; lookalike seeds from Pixel purchases + orders."""
    product = _seed_product_with_three_variants(db_session)
    customer = Customer(name="Lakshmi", phone="+919876543211")
    db_session.add(customer)
    db_session.flush()
    db_session.add(
        Order(
            order_number="ORD-ADS-1",
            customer_id=customer.id,
            product_id=product.id,
            unit_price_inr=Decimal("699.00"),
            cost_price_inr=Decimal("280.00"),
            total_amount_inr=Decimal("749.00"),
            margin_inr=Decimal("419.00"),
            status="delivered",
        )
    )
    db_session.add_all(
        [
            BehaviorEvent(session_id="abandon_1", product_id=product.id, event_type="add_to_cart"),
            BehaviorEvent(session_id="abandon_2", product_id=product.id, event_type="abandoned"),
            BehaviorEvent(session_id="buyer_1", product_id=product.id, event_type="add_to_cart"),
            BehaviorEvent(session_id="buyer_1", product_id=product.id, event_type="purchase"),
        ]
    )
    db_session.commit()

    ret = build_retargeting_campaign(db_session, product.id, lookback_days=14, dry_run=True)
    assert ret.audience_type == "retargeting"
    assert ret.seed_count == 2  # abandon_1, abandon_2 (buyer_1 excluded!)
    assert "/storefront/cart" in ret.campaign.creatives[0].destination_url

    lal = build_lookalike_campaign(db_session, product.id, country="IN", ratio=0.01, dry_run=True)
    assert lal.audience_type == "lookalike"
    assert lal.seed_count == 2  # buyer_1 session + customer order


def test_ads_endpoints_and_legacy_migration(
    monkeypatch: pytest.MonkeyPatch,
    test_engine: Engine,
    tmp_path: Path,
) -> None:
    """Verify all /ads/* endpoints and legacy ad_campaigns table migration."""
    monkeypatch.setattr(main, "init_db", lambda: init_db(test_engine))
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
        product_id = _seed_product_with_three_variants(db).id

    with TestClient(app) as client:
        c_resp = client.post("/ads/campaigns", json={"product_id": product_id, "objective": "sales"})
        assert c_resp.status_code == 201
        cid = c_resp.json()["id"]
        assert c_resp.json()["dry_run"] is True
        assert len(c_resp.json()["creatives"]) == 3

        assert len(client.get("/ads/campaigns").json()) == 1
        assert client.post(f"/ads/campaigns/{cid}/approve").status_code == 200
        assert client.post(
            f"/ads/campaigns/{cid}/results",
            json={"impressions": 1000, "clicks": 40, "conversions": 2, "spend_inr": "350.00", "revenue_inr": "1398.00"},
        ).status_code == 200
        assert client.post(f"/ads/campaigns/{cid}/optimize").status_code == 200
        assert client.post("/ads/audiences/retargeting", json={"product_id": product_id}).status_code == 200
        assert client.post("/ads/audiences/lookalike", json={"product_id": product_id}).status_code == 200
        assert len(client.get("/ads/decisions").json()) >= 4

    # Verify legacy ad_campaigns migration
    db_file = tmp_path / "legacy_ads.db"
    engine = _create_engine(f"sqlite:///{db_file.as_posix()}")
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE ad_campaigns (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        platform VARCHAR(50) NOT NULL,
                        name VARCHAR(255) NOT NULL,
                        status VARCHAR(32) NOT NULL DEFAULT 'draft',
                        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
            )
        init_db(engine)
        cols = {c["name"] for c in inspect(engine).get_columns("ad_campaigns")}
        assert {"audience_type", "requires_approval", "approved_at", "creatives_json"} <= cols
    finally:
        engine.dispose()
