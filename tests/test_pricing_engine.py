"""Tests for the /pricing engine, psychological pricing, bundles, and integrations."""

from collections.abc import Generator
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

import main
from data.database import get_db, init_db
from models import Listing, Product, Supplier
from pricing import (
    PricingInput,
    calculate_expected_profit_breakdown,
    calculate_recommended_price,
    snap_to_psychological_price,
    solve_price_for_expected_profit,
)
from services.product_scoring import compute_expected_profit
from services.suppliers import CsvAdapter


def test_psychological_price_rounding() -> None:
    """Prices snap UP to ₹x49 / ₹x99 below ₹2,000 and ₹x99 above ₹2,000."""
    assert snap_to_psychological_price(451.0) == 499.0
    assert snap_to_psychological_price(499.0) == 499.0
    assert snap_to_psychological_price(501.0) == 549.0
    assert snap_to_psychological_price(596.04) == 599.0
    assert snap_to_psychological_price(2010.0) == 2099.0
    assert snap_to_psychological_price(2099.0) == 2099.0


def test_expected_profit_formula_matches_inverse_solver() -> None:
    """Solved price for a target profit must evaluate back to that exact expected profit."""
    target = 100.0
    solved_price = solve_price_for_expected_profit(
        target_profit_inr=target,
        supplier_price_inr=300.0,
        shipping_cost_inr=50.0,
        payment_gateway_fee_pct=2.0,
        cod_handling_cost_inr=30.0,
        expected_return_rate=0.15,
        expected_ad_cost_inr=60.0,
        reverse_shipping_cost_inr=90.0,
    )
    bd = calculate_expected_profit_breakdown(
        selling_price_inr=solved_price,
        supplier_price_inr=300.0,
        shipping_cost_inr=50.0,
        payment_gateway_fee_pct=2.0,
        cod_handling_cost_inr=30.0,
        expected_return_rate=0.15,
        expected_ad_cost_inr=60.0,
        reverse_shipping_cost_inr=90.0,
    )
    assert abs(bd.expected_profit_inr - target) <= 0.05
    assert bd.cod_handling_cost_inr == 30.0
    assert bd.payment_fee_inr == round(solved_price * 0.02, 2)


def test_never_recommends_listing_below_min_profit_and_respects_competitors() -> None:
    """When competitor max forces expected profit below minimum, recommend_listing=False."""
    low_cap = calculate_recommended_price(
        PricingInput(
            supplier_price_inr=300.0,
            shipping_cost_inr=50.0,
            payment_gateway_fee_pct=2.0,
            cod_handling_cost_inr=30.0,
            expected_return_rate=0.20,
            expected_ad_cost_inr=60.0,
            reverse_shipping_cost_inr=90.0,
            competitor_min_inr=350.0,
            competitor_max_inr=450.0,
            min_expected_profit_inr=50.0,
        )
    )
    assert low_cap.recommend_listing is False
    assert low_cap.expected_profit_inr < 50.0
    assert low_cap.rejection_reason is not None
    assert low_cap.competitor_positioning == "below_min_profit_competitor_cap"

    healthy = calculate_recommended_price(
        PricingInput(
            supplier_price_inr=300.0,
            shipping_cost_inr=50.0,
            payment_gateway_fee_pct=2.0,
            cod_handling_cost_inr=30.0,
            expected_return_rate=0.15,
            expected_ad_cost_inr=60.0,
            reverse_shipping_cost_inr=90.0,
            competitor_min_inr=550.0,
            competitor_max_inr=750.0,
            min_expected_profit_inr=50.0,
        )
    )
    assert healthy.recommend_listing is True
    assert healthy.expected_profit_inr >= 50.0
    assert healthy.recommended_selling_price_inr % 50 == 49.0
    assert 550.0 <= healthy.recommended_selling_price_inr <= 750.0

    # Bundles give real savings vs buying individually and boost total profit.
    assert len(healthy.bundle_suggestions) == 2
    pack2, pack3 = healthy.bundle_suggestions
    assert pack2.quantity == 2
    assert pack2.savings_vs_individual_inr > 0
    assert pack2.expected_profit_inr > healthy.expected_profit_inr
    assert pack3.quantity == 3
    assert pack3.savings_vs_individual_inr > pack2.savings_vs_individual_inr


def test_product_scoring_uses_pricing_engine_expected_profit() -> None:
    """product_scoring.compute_expected_profit delegates to pricing.engine identically."""
    exp_profit, pay_fee, ad_cost, ret_loss = compute_expected_profit(
        selling_price_inr=599.0,
        cost_price_inr=300.0,
        forward_shipping_inr=50.0,
        prob_return=0.15,
        payment_fee_pct=2.0,
        cod_handling_cost_inr=30.0,
        ad_cost_inr=60.0,
        reverse_shipping_inr=90.0,
    )
    bd = calculate_expected_profit_breakdown(
        selling_price_inr=599.0,
        supplier_price_inr=300.0,
        shipping_cost_inr=50.0,
        payment_gateway_fee_pct=2.0,
        cod_handling_cost_inr=30.0,
        expected_return_rate=0.15,
        expected_ad_cost_inr=60.0,
        reverse_shipping_cost_inr=90.0,
    )
    assert exp_profit == bd.expected_profit_inr
    assert pay_fee == bd.payment_fee_inr
    assert ad_cost == bd.expected_ad_cost_inr
    assert ret_loss == bd.expected_return_loss_inr


def test_supplier_price_rise_flags_listing_and_recalculates_price(
    db_session: Session,
) -> None:
    """When Meesho price rises on a listed product, alert includes recalculated price."""
    header = (
        "name,category,supplier_price,my_selling_price,"
        "rating,review_count,image_url,return_policy"
    )
    adapter = CsvAdapter(price_alert_threshold_pct=1.0)
    adapter.import_products(
        db_session,
        f"{header}\nFestive Kurti,Kurtis,300,599,4.4,60,https://example.com/k.jpg,7 days\n",
    )

    product = db_session.query(Product).filter_by(title="Festive Kurti").one()
    supplier = db_session.query(Supplier).filter_by(code="meesho").one()
    listing = Listing(
        product_id=product.id,
        supplier_id=supplier.id,
        listed_price_inr=Decimal("599.00"),
        status="listed",
    )
    db_session.add(listing)
    db_session.commit()

    res = adapter.import_products(
        db_session,
        f"{header}\nFestive Kurti,Kurtis,380,599,4.4,65,https://example.com/k.jpg,7 days\n",
    )
    assert len(res.price_alerts) == 1
    alert = res.price_alerts[0]
    assert alert.recalculated_price_inr is not None
    assert alert.recalculated_price_inr > 599.0
    assert alert.recalculated_expected_profit_inr is not None
    assert alert.still_profitable is True

    db_session.refresh(listing)
    assert listing.is_price_alert_active is True


def test_pricing_endpoints(
    monkeypatch: pytest.MonkeyPatch,
    test_engine: Engine,
) -> None:
    """Verify /pricing/calculate and /pricing/products/{product_id} endpoints."""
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
        product = Product(
            title="Cotton Dupatta",
            category="Ethnic",
            cost_price_inr=Decimal("220.00"),
            selling_price_inr=Decimal("499.00"),
            shipping_cost_inr=Decimal("50.00"),
        )
        db.add(product)
        db.commit()
        product_id = product.id

    with TestClient(app) as client:
        calc_resp = client.post(
            "/pricing/calculate",
            json={
                "supplier_price_inr": 280.0,
                "shipping_cost_inr": 50.0,
                "payment_gateway_fee_pct": 2.0,
                "cod_handling_cost_inr": 30.0,
                "expected_return_rate": 0.15,
                "expected_ad_cost_inr": 60.0,
                "competitor_min_inr": 500.0,
                "competitor_max_inr": 699.0,
            },
        )
        assert calc_resp.status_code == 200
        body = calc_resp.json()
        assert body["recommend_listing"] is True
        assert body["recommended_selling_price_inr"] % 50 == 49.0
        assert len(body["bundle_suggestions"]) == 2

        prod_resp = client.get(f"/pricing/products/{product_id}?competitor_max_inr=649")
        assert prod_resp.status_code == 200
        assert prod_resp.json()["recommend_listing"] is True

        assert client.get("/pricing/products/99999").status_code == 404
