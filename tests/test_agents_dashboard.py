"""Tests for the daily orchestrator, weekly report, approvals queue, and dashboard."""

import json
import py_compile
from collections.abc import Generator
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

import main
from agents import (
    get_pending_approvals,
    resolve_price_alert,
    run_daily_cycle,
    generate_weekly_report,
)
from config import get_settings
from dashboard import get_dashboard_snapshot
from data.database import get_db, init_db
from models import (
    AIDecisionLog,
    AdCampaign,
    AdResult,
    BehaviorEvent,
    ChannelPlan,
    ContentPost,
    Customer,
    Listing,
    Order,
    Product,
    ProductMetric,
    ReturnRecord,
    Supplier,
    SupplierPriceHistory,
)
from services.relevance import TrendFetchResult


def _fake_trend_fetcher(category: str, geo: str, timeframe: str) -> TrendFetchResult:
    return TrendFetchResult(
        keyword=category,
        geo=geo,
        timeframe=timeframe,
        score=70.0,
        latest_value=72.0,
        average_value=68.0,
        peak_value=80.0,
    )


def _make_mock_llm(title: str, price: int):
    def _llm(_system: str, _user: str) -> str:
        payload = {
            "variants": [
                {
                    "variant_label": lbl,
                    "variant_angle": angle,
                    "storefront_caption": f"{title} - INR {price}. Pan-India delivery with 7 day return policy.",
                    "instagram_caption": f"{title} priced at INR {price}. Clear delivery info and 7 day return policy.",
                    "instagram_hashtags": ["#EthnicWear", "#IndiaShopping", "#EverydayStyle"],
                    "reel_script": {
                        "duration_seconds": 20,
                        "hook": f"Closer look at {title}.",
                        "scenes": [
                            {
                                "timestamp": "0-10s",
                                "visual": "Product showcase",
                                "narration": f"{title} at INR {price}.",
                            },
                            {
                                "timestamp": "10-20s",
                                "visual": "Details card",
                                "narration": "Pan-India delivery and 7 day return policy.",
                            },
                        ],
                        "cta": "Tap the storefront link to view full details.",
                    },
                    "ad_headline": f"{title} - INR {price}",
                    "ad_body": f"Honest price INR {price}. Pan-India delivery and 7 day return policy.",
                }
                for lbl, angle in [
                    ("A", "value_clarity"),
                    ("B", "styling_use_case"),
                    ("C", "direct_practical"),
                ]
            ]
        }
        return json.dumps(payload)

    return _llm


def _seed_catalog(db: Session, count: int = 6) -> tuple[Supplier, list[Product], Listing]:
    supplier = Supplier(code="meesho", name="Meesho", adapter_type="csv", is_active=True)
    db.add(supplier)
    db.flush()

    products: list[Product] = []
    for i in range(1, count + 1):
        prod = Product(
            supplier_name="Meesho",
            title=f"Cotton Kurti {i}",
            category="kurtis",
            cost_price_inr=Decimal("250.00") + Decimal(i * 10),
            selling_price_inr=Decimal("699.00"),
            shipping_cost_inr=Decimal("50.00"),
            margin_inr=Decimal("399.00"),
            margin_percent=57.0,
            return_policy="7 day return policy",
            stock_status="in_stock",
            estimated_delivery_days=5,
            is_active=True,
        )
        db.add(prod)
        db.flush()
        db.add(
            ProductMetric(
                product_id=prod.id,
                rating=4.3,
                reviews_count=120 + i * 10,
                source="csv_adapter",
            )
        )
        db.add(
            SupplierPriceHistory(
                supplier_id=supplier.id,
                product_id=prod.id,
                supplier_price_inr=prod.cost_price_inr,
                stock_status="in_stock",
                estimated_delivery_days=5,
                alert_triggered=(i == 1),
            )
        )
        products.append(prod)

    # Mark product #1 as listed with an active price alert and a fixed live price.
    listed = Listing(
        product_id=products[0].id,
        supplier_id=supplier.id,
        status="listed",
        listed_price_inr=Decimal("649.00"),
        is_price_alert_active=True,
        last_price_alert_at=datetime.now(timezone.utc),
    )
    db.add(listed)
    db.commit()
    return supplier, products, listed


def test_daily_orchestrator_waits_for_approval_and_protects_live_prices(
    db_session: Session,
) -> None:
    """Orchestrator picks top 5, drafts content/ads/channel plan, never spends or reprices."""
    _supplier, products, listed = _seed_catalog(db_session, count=6)

    def _dynamic_llm(_sys: str, user_prompt: str) -> str:
        # Echo generic honest payload containing the matching product title/price token.
        for prod in products:
            if prod.title in user_prompt:
                return _make_mock_llm(prod.title, int(prod.selling_price_inr))(_sys, user_prompt)
        return _make_mock_llm("Cotton Kurti", 699)(_sys, user_prompt)

    result = run_daily_cycle(
        db_session,
        states=["IN-KL"],
        top_n=5,
        as_of=date(2026, 8, 10),
        trend_fetcher=_fake_trend_fetcher,
        llm_callable=_dynamic_llm,
    )

    assert result.status == "waiting_for_approval"
    assert result.dry_run is True
    assert result.auto_spent_money is False
    assert result.auto_changed_live_prices is False
    assert result.relevance_categories_refreshed >= 1
    assert len(result.supplier_checks) == 6
    assert len(result.price_proposals) == 6
    assert len(result.top_picks) == 5
    assert result.proposed_channel_plan_id is not None
    assert len(result.proposed_ad_campaign_ids) == 5
    assert any("price alert" in w.lower() for w in result.warnings)

    # Listed product #1 must keep its exact live price despite recalculation.
    db_session.refresh(listed)
    assert Decimal(listed.listed_price_inr) == Decimal("649.00")
    assert listed.is_price_alert_active is True

    # Listed item gets action="promote"; unlisted get action="list".
    actions_by_pid = {p.product_id: p.action for p in result.top_picks}
    if products[0].id in actions_by_pid:
        assert actions_by_pid[products[0].id] == "promote"
    assert "list" in actions_by_pid.values()

    # All 5 proposed ad drafts are held in pending_approval.
    camps = db_session.execute(
        select(AdCampaign).where(AdCampaign.id.in_(result.proposed_ad_campaign_ids))
    ).scalars().all()
    assert len(camps) == 5
    assert all(c.status == "pending_approval" and c.requires_approval is True for c in camps)

    # Channel plan is waiting for approval.
    plan = db_session.get(ChannelPlan, result.proposed_channel_plan_id)
    assert plan is not None
    assert plan.status == "pending_approval"

    # A/B content variants drafted (5 products x 3 variants = 15 draft posts).
    drafts = db_session.execute(select(ContentPost)).scalars().all()
    assert len(drafts) == 15
    assert all(p.content_status == "drafted" and p.ab_group_id for p in result.top_picks)

    # Audit log recorded the daily run.
    logs = db_session.execute(
        select(AIDecisionLog).where(AIDecisionLog.decision_type == "daily_run")
    ).scalars().all()
    assert len(logs) == 1

    # Pending approvals queue aggregates all 4 approval types.
    queue = get_pending_approvals(db_session)
    types = {item.item_type for item in queue.items}
    assert {"channel_plan", "ad_campaign", "price_alert", "content_draft"} <= types
    assert queue.total_pending == len(queue.items)


def test_daily_orchestrator_skips_content_cleanly_without_api_key(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When ANTHROPIC_API_KEY is unset, daily run completes and marks content skipped."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    get_settings.cache_clear()
    _seed_catalog(db_session, count=2)

    try:
        res = run_daily_cycle(
            db_session,
            states=["IN"],
            top_n=2,
            as_of=date(2026, 8, 10),
            trend_fetcher=_fake_trend_fetcher,
            llm_callable=None,
        )
        assert len(res.top_picks) == 2
        assert all(p.content_status == "skipped_no_api_key" for p in res.top_picks)
    finally:
        get_settings.cache_clear()


def test_resolve_price_alert_updates_live_price_only_when_approved(
    db_session: Session,
) -> None:
    """Dismissing preserves listed price; approving updates live price and clears flag."""
    _supplier, _products, listed = _seed_catalog(db_session, count=1)

    dismissed = resolve_price_alert(db_session, listed.id, approve_new_price=False)
    assert dismissed.approved_new_price is False
    assert dismissed.old_listed_price_inr == "649.00"
    assert dismissed.new_listed_price_inr == "649.00"
    assert dismissed.is_price_alert_active is False

    # Re-flag alert and explicitly approve a new price.
    listed.is_price_alert_active = True
    db_session.commit()

    approved = resolve_price_alert(
        db_session, listed.id, approve_new_price=True, new_price_inr=749.0
    )
    assert approved.approved_new_price is True
    assert approved.old_listed_price_inr == "649.00"
    assert approved.new_listed_price_inr == "749.00"
    assert approved.is_price_alert_active is False
    db_session.refresh(listed)
    assert Decimal(listed.listed_price_inr) == Decimal("749.00")

    # Missing listing raises LookupError.
    with pytest.raises(LookupError):
        resolve_price_alert(db_session, 99999, approve_new_price=False)


def test_weekly_report_and_dashboard_snapshot_compute_real_economics(
    db_session: Session,
) -> None:
    """Weekly report and snapshot compute revenue, true profit, return rate, CPP & narrative."""
    _supplier, products, _listed = _seed_catalog(db_session, count=2)
    winner_prod, loser_prod = products[0], products[1]

    cust = Customer(
        name="Asha Nair",
        phone="9876543210",
        city="Kochi",
        state="Kerala",
        pincode="682001",
    )
    db_session.add(cust)
    db_session.flush()

    # Order 1: profitable delivered order for winner_prod
    o1 = Order(
        order_number="ORD-AG-001",
        customer_id=cust.id,
        product_id=winner_prod.id,
        quantity=1,
        unit_price_inr=Decimal("799.00"),
        cost_price_inr=Decimal("260.00"),
        total_amount_inr=Decimal("799.00"),
        margin_inr=Decimal("539.00"),
        customer_payment_inr=Decimal("799.00"),
        payment_fee_inr=Decimal("15.98"),
        cod_handling_cost_inr=Decimal("0.00"),
        ad_cost_inr=Decimal("60.00"),
        status="delivered",
    )
    # Order 2: returned order for loser_prod with seller loss
    o2 = Order(
        order_number="ORD-AG-002",
        customer_id=cust.id,
        product_id=loser_prod.id,
        quantity=1,
        unit_price_inr=Decimal("599.00"),
        cost_price_inr=Decimal("270.00"),
        total_amount_inr=Decimal("599.00"),
        margin_inr=Decimal("329.00"),
        customer_payment_inr=Decimal("599.00"),
        payment_fee_inr=Decimal("11.98"),
        cod_handling_cost_inr=Decimal("30.00"),
        ad_cost_inr=Decimal("80.00"),
        status="returned",
    )
    db_session.add_all([o1, o2])
    db_session.flush()
    db_session.add(
        ReturnRecord(
            order_id=o2.id,
            return_type="rto",
            reason="size_mismatch",
            refund_amount_inr=Decimal("599.00"),
            reverse_shipping_cost_inr=Decimal("90.00"),
            loss_bearer="seller",
            seller_loss_share_pct=100.0,
        )
    )

    camp = AdCampaign(
        product_id=winner_prod.id,
        platform="meta_ads",
        name="Winner Test",
        objective="sales",
        status="paused",
        daily_budget_inr=Decimal("250.00"),
    )
    db_session.add(camp)
    db_session.flush()
    db_session.add(
        AdResult(
            campaign_id=camp.id,
            report_date=date.today(),
            impressions=1000,
            reach=800,
            clicks=60,
            conversions=2,
            spend_inr=Decimal("400.00"),
            revenue_inr=Decimal("1398.00"),
        )
    )

    db_session.add_all(
        [
            BehaviorEvent(session_id="s1", product_id=winner_prod.id, event_type="view"),
            BehaviorEvent(session_id="s1", product_id=winner_prod.id, event_type="add_to_cart"),
            BehaviorEvent(session_id="s2", product_id=loser_prod.id, event_type="view"),
        ]
    )
    db_session.commit()

    report = generate_weekly_report(db_session, days=7, log_decision=True)
    assert report.revenue_inr == pytest.approx(1398.00)
    assert report.total_orders == 2
    assert report.delivered_orders == 1
    assert report.returned_or_rto_orders == 1
    assert report.return_rate_pct == pytest.approx(50.0)
    assert report.total_ad_spend_inr == pytest.approx(400.0)
    assert report.total_ad_purchases == 2
    assert report.cost_per_purchase_inr == pytest.approx(200.0)
    assert report.best_products[0].product_id == winner_prod.id
    assert report.best_products[0].true_profit_inr > 0
    assert report.worst_products[0].product_id == loser_prod.id
    assert report.worst_products[0].true_profit_inr < 0
    assert len(report.supplier_price_alerts) == 1
    assert report.what_worked
    assert report.what_failed
    assert report.what_to_do_next

    snap = get_dashboard_snapshot(db_session, days=7, decision_module="orchestrator")
    assert snap.report.revenue_inr == report.revenue_inr
    assert snap.approvals.total_pending >= 1
    assert any(d.decision_type == "weekly_report" for d in snap.decision_log)

    # Confirm dashboard/app.py compiles cleanly with zero syntax errors.
    app_path = Path(__file__).resolve().parent.parent / "dashboard" / "app.py"
    py_compile.compile(str(app_path), doraise=True)


def test_agents_and_dashboard_endpoints_end_to_end(
    test_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify all 5 new FastAPI routes for orchestrator, approvals, report, and snapshot."""
    init_db(test_engine)
    TestingSession = sessionmaker(bind=test_engine, autoflush=False, autocommit=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    get_settings.cache_clear()

    # Patch trend fetcher inside relevance module so tests stay completely offline.
    import services.relevance as rel_mod

    monkeypatch.setattr(rel_mod, "fetch_pytrends_score", _fake_trend_fetcher)

    with TestingSession() as seed_db:
        _sup, _prods, listed = _seed_catalog(seed_db, count=2)
        listed_id = listed.id

    def _override_get_db() -> Generator[Session, None, None]:
        session = TestingSession()
        try:
            yield session
        finally:
            session.close()

    test_app = main.create_app()
    test_app.dependency_overrides[get_db] = _override_get_db

    try:
        with TestClient(test_app) as client:
            r_run = client.post(
                "/agents/daily-run",
                json={"states": ["IN-KL"], "top_n": 2, "language": "english"},
            )
            assert r_run.status_code == 200
            run_data = r_run.json()
            assert run_data["status"] == "waiting_for_approval"
            assert run_data["auto_spent_money"] is False
            assert run_data["auto_changed_live_prices"] is False
            assert len(run_data["top_picks"]) == 2

            r_approvals = client.get("/agents/approvals")
            assert r_approvals.status_code == 200
            assert r_approvals.json()["total_pending"] >= 2

            r_report = client.get("/agents/weekly-report?days=7")
            assert r_report.status_code == 200
            rep_data = r_report.json()
            assert rep_data["what_worked"]
            assert rep_data["what_failed"]
            assert rep_data["what_to_do_next"]

            r_snap = client.get("/dashboard/snapshot?days=30")
            assert r_snap.status_code == 200
            assert "approvals" in r_snap.json()
            assert "decision_log" in r_snap.json()

            r_resolve = client.post(
                f"/agents/price-alerts/{listed_id}/resolve",
                json={"approve_new_price": True, "new_price_inr": 699.0},
            )
            assert r_resolve.status_code == 200
            assert r_resolve.json()["new_listed_price_inr"] == "699.00"
            assert r_resolve.json()["is_price_alert_active"] is False

            r_missing = client.post(
                "/agents/price-alerts/99999/resolve",
                json={"approve_new_price": False},
            )
            assert r_missing.status_code == 404
    finally:
        get_settings.cache_clear()
