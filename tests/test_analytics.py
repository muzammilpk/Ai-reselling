"""Tests for /analytics visitor segmentation, honest responses, A/B tests, and funnel report."""

from collections.abc import Generator
from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

import main
from analytics import (
    AssignResponseRequest,
    ConvertABRequest,
    CreateResponseABTestRequest,
    assign_and_get_response,
    build_funnel_report,
    build_honest_response,
    classify_single_session,
    create_response_ab_test,
    evaluate_ab_test,
    record_ab_conversion,
    segment_visitors,
    validate_response_honesty,
)
from data.database import get_db, init_db
from models import (
    AIDecisionLog,
    AdCampaign,
    AdResult,
    BehaviorEvent,
    Customer,
    Order,
    Product,
    ProductMetric,
)


def _seed_product(db: Session, *, reviews_count: int = 0) -> Product:
    prod = Product(
        title="Cotton Kurta",
        category="Ethnic",
        cost_price_inr=Decimal("280.00"),
        selling_price_inr=Decimal("599.00"),
        return_policy="7 day easy return",
        estimated_delivery_days=5,
    )
    db.add(prod)
    db.flush()
    if reviews_count > 0:
        db.add(ProductMetric(product_id=prod.id, rating=4.4, reviews_count=reviews_count))
    db.commit()
    return prod


def test_honesty_validator_and_zero_review_fallback(db_session: Session) -> None:
    """Validator blocks urgency/scarcity/fake reviews; zero reviews fall back honestly."""
    passed, warnings = validate_response_honesty(
        "Hurry! Only 2 left!",
        "Order immediately! 10,000+ happy customers love this!",
        verified_review_count=0,
    )
    assert passed is False
    joined = " ".join(warnings)
    assert "fake_urgency" in joined
    assert "fake_scarcity" in joined
    assert "fake_review" in joined
    assert "pressure_tactic" in joined

    prod_no_rev = _seed_product(db_session, reviews_count=0)
    resp = build_honest_response("real_review_highlights", product=prod_no_rev, latest_metric=None)
    assert resp.fallback_used is True
    assert resp.response_key == "return_policy_block"
    assert resp.compliance_passed is True

    # With verified reviews, real_review_highlights uses actual data cleanly.
    prod_with_rev = _seed_product(db_session, reviews_count=42)
    metric = db_session.query(ProductMetric).filter_by(product_id=prod_with_rev.id).first()
    resp_ok = build_honest_response("real_review_highlights", product=prod_with_rev, latest_metric=metric)
    assert resp_ok.fallback_used is False
    assert resp_ok.response_key == "real_review_highlights"
    assert "42 verified reviews" in resp_ok.message
    assert resp_ok.compliance_passed is True


def test_segments_classify_all_five_visitor_types_without_pii(db_session: Session) -> None:
    """All 5 segments classify accurately using only anonymous session_id events."""
    p1 = _seed_product(db_session, reviews_count=18)
    p2 = _seed_product(db_session, reviews_count=0)

    db_session.add_all(
        [
            # price_sensitive: compares 2 products and drops at checkout
            BehaviorEvent(session_id="s_price", product_id=p1.id, event_type="view"),
            BehaviorEvent(session_id="s_price", product_id=p2.id, event_type="view"),
            BehaviorEvent(session_id="s_price", product_id=p1.id, event_type="checkout_started"),
            BehaviorEvent(session_id="s_price", product_id=p1.id, event_type="abandoned"),
            # quality_worried: checks reviews & return policy
            BehaviorEvent(
                session_id="s_quality",
                product_id=p1.id,
                event_type="view",
                metadata_json='{"checked_reviews": true, "checked_return_policy": true}',
            ),
            # gift_occasion_buyer: Diwali/gift campaign + delivery date check
            BehaviorEvent(
                session_id="s_gift",
                product_id=p1.id,
                event_type="view",
                utm_campaign="diwali_gift_sale",
                metadata_json='{"checked_delivery_date": true}',
            ),
            # impulse_buyer: fast add_to_cart + short dwell + purchase
            BehaviorEvent(session_id="s_impulse", product_id=p1.id, event_type="view"),
            BehaviorEvent(
                session_id="s_impulse",
                product_id=p1.id,
                event_type="time_on_page",
                metadata_json='{"duration_seconds": 18}',
            ),
            BehaviorEvent(session_id="s_impulse", product_id=p1.id, event_type="add_to_cart"),
            BehaviorEvent(session_id="s_impulse", product_id=p1.id, event_type="purchase"),
            # just_browsing: single view only
            BehaviorEvent(session_id="s_browse", product_id=p2.id, event_type="view"),
        ]
    )
    db_session.commit()

    report = segment_visitors(db_session, days=30, log_decisions=True)
    assert report.total_sessions == 5
    assert report.segment_counts == {
        "price_sensitive": 1,
        "quality_worried": 1,
        "gift_occasion_buyer": 1,
        "impulse_buyer": 1,
        "just_browsing": 1,
    }
    by_sid = {s.session_id: s for s in report.sessions}
    assert by_sid["s_price"].segment == "price_sensitive"
    assert by_sid["s_quality"].segment == "quality_worried"
    assert by_sid["s_gift"].segment == "gift_occasion_buyer"
    assert by_sid["s_impulse"].segment == "impulse_buyer"
    assert by_sid["s_browse"].segment == "just_browsing"

    # Ensure privacy note & no PII fields on session classification
    assert "no names" in report.privacy_note.lower()
    assert not hasattr(by_sid["s_price"], "customer_phone")
    assert not hasattr(by_sid["s_price"], "email")
    assert all(s.recommended_response.compliance_passed for s in report.sessions)
    assert db_session.query(AIDecisionLog).filter_by(module="analytics").count() == 1


def test_ab_test_learns_winning_response_and_feeds_segment_selection(
    db_session: Session,
) -> None:
    """Winning A/B response is statistically detected and reused automatically."""
    prod = _seed_product(db_session, reviews_count=30)
    exp = create_response_ab_test(
        db_session,
        CreateResponseABTestRequest(
            name="Quality-worried: Return Policy vs Reviews",
            segment="quality_worried",
            variant_a="return_policy_block",
            variant_b="real_review_highlights",
            min_samples_per_variant=10,
        ),
    )

    # Assign enough sessions until both arms have >= 12 users, and make B convert heavily.
    a_sessions: list[str] = []
    b_sessions: list[str] = []
    for i in range(60):
        sid = f"ab_sess_{i}"
        assigned = assign_and_get_response(
            db_session,
            exp.id,
            AssignResponseRequest(session_id=sid, product_id=prod.id),
        )
        # Re-assigning the same session is sticky.
        again = assign_and_get_response(
            db_session,
            exp.id,
            AssignResponseRequest(session_id=sid, product_id=prod.id),
        )
        assert again.variant == assigned.variant
        if assigned.variant == "A":
            a_sessions.append(sid)
        else:
            b_sessions.append(sid)

    for sid in a_sessions[:2]:
        record_ab_conversion(db_session, exp.id, ConvertABRequest(session_id=sid, order_value_inr=Decimal("599")))
    for sid in b_sessions[:12]:
        record_ab_conversion(db_session, exp.id, ConvertABRequest(session_id=sid, order_value_inr=Decimal("599")))

    eval_res = evaluate_ab_test(db_session, exp.id, log_decision=True)
    assert eval_res.status == "completed"
    assert eval_res.winner_variant == "B"
    assert eval_res.winner == "real_review_highlights"
    assert eval_res.lift_pct_b_vs_a is not None and eval_res.lift_pct_b_vs_a > 0
    assert eval_res.p_value is not None and eval_res.p_value < 0.10

    # A new quality_worried session automatically receives the learned A/B winner!
    db_session.add(
        BehaviorEvent(
            session_id="new_quality_user",
            product_id=prod.id,
            event_type="view",
            metadata_json='{"checked_reviews": true}',
        )
    )
    db_session.commit()
    classified = classify_single_session(db_session, "new_quality_user", log_decision=True)
    assert classified.segment == "quality_worried"
    assert classified.response_source == "ab_winner"
    assert classified.recommended_response.response_key == "real_review_highlights"


def test_funnel_report_with_drop_offs_and_analytics_endpoints(
    monkeypatch: pytest.MonkeyPatch,
    test_engine: Engine,
) -> None:
    """Verify funnel drop-off math and all /analytics/* FastAPI endpoints."""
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
        prod = _seed_product(db, reviews_count=12)
        camp = AdCampaign(product_id=prod.id, platform="meta", name="Funnel Test")
        cust = Customer(name="Anu", phone="+919876543299")
        db.add_all([camp, cust])
        db.flush()
        db.add(
            AdResult(
                campaign_id=camp.id,
                report_date=date.today(),
                impressions=1000,
                clicks=100,
                conversions=2,
                spend_inr=Decimal("300.00"),
                revenue_inr=Decimal("1198.00"),
            )
        )
        db.add_all(
            [
                BehaviorEvent(session_id=f"v{i}", product_id=prod.id, event_type="view")
                for i in range(10)
            ]
            + [
                BehaviorEvent(session_id=f"v{i}", product_id=prod.id, event_type="add_to_cart")
                for i in range(4)
            ]
            + [
                BehaviorEvent(session_id=f"v{i}", product_id=prod.id, event_type="checkout_started")
                for i in range(2)
            ]
            + [
                BehaviorEvent(session_id="v1", product_id=prod.id, event_type="abandoned"),
                BehaviorEvent(session_id="v0", product_id=prod.id, event_type="purchase"),
            ]
        )
        db.add(
            Order(
                order_number="ORD-FUNNEL-1",
                customer_id=cust.id,
                product_id=prod.id,
                unit_price_inr=Decimal("599.00"),
                cost_price_inr=Decimal("280.00"),
                total_amount_inr=Decimal("649.00"),
                margin_inr=Decimal("319.00"),
                status="delivered",
            )
        )
        db.commit()
        product_id = prod.id

    with TestClient(app) as client:
        funnel_resp = client.get("/analytics/funnel?days=30")
        assert funnel_resp.status_code == 200
        funnel = funnel_resp.json()
        steps = {s["step"]: s for s in funnel["steps"]}
        assert steps["ad_impressions"]["count"] == 1000
        assert steps["ad_clicks"]["count"] == 100
        assert steps["storefront_views"]["count"] == 10
        assert steps["add_to_cart"]["count"] == 4
        assert steps["add_to_cart"]["drop_off_count"] == 6
        assert steps["add_to_cart"]["drop_off_pct"] == 60.0
        assert steps["checkout_started"]["count"] == 2
        assert steps["orders_placed"]["count"] == 1
        assert steps["orders_delivered"]["count"] == 1
        assert funnel["abandoned_sessions"] == 1
        assert funnel["overall_view_to_order_pct"] == 10.0
        assert funnel["biggest_drop_off_step"] is not None

        assert client.get("/analytics/segments").status_code == 200
        assert client.get("/analytics/segments/v0").status_code == 200
        assert client.get("/analytics/segments/missing").status_code == 404

        create_ab = client.post(
            "/analytics/ab-tests",
            json={
                "name": "Price Sensitive Test",
                "segment": "price_sensitive",
                "variant_a": "prepaid_discount",
                "variant_b": "cart_reminder_email",
                "min_samples_per_variant": 5,
            },
        )
        assert create_ab.status_code == 201
        exp_id = create_ab.json()["experiment_id"]

        assert len(client.get("/analytics/ab-tests").json()) == 1
        assert client.post(
            f"/analytics/ab-tests/{exp_id}/assign",
            json={"session_id": "v1", "product_id": product_id},
        ).status_code == 200
        assert client.post(
            f"/analytics/ab-tests/{exp_id}/convert",
            json={"session_id": "v1", "order_value_inr": "599.00"},
        ).status_code == 200
        assert client.get(f"/analytics/ab-tests/{exp_id}").status_code == 200
        assert len(client.get("/analytics/decisions").json()) >= 2
