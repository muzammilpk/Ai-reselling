"""Tests for the mobile-first /storefront, pincode/COD, Razorpay test mode, events, and checkout."""

import hashlib
import hmac
from collections.abc import Generator
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

import main
from config import get_settings
from data.database import get_db, init_db
from models import BehaviorEvent, Listing, Order, Product, ProductMetric, Supplier, SupplierOrder
from storefront import (
    BehaviorEventCreate,
    RazorpayOrderRequest,
    check_pincode_serviceability,
    create_razorpay_test_order,
    verify_razorpay_signature,
)


def _seed_listed_product(
    db: Session,
    *,
    title: str = "Kerala Kasavu Saree",
    selling_price: str = "699.00",
    cost_price: str = "350.00",
    reviews_count: int = 24,
) -> tuple[Product, Listing]:
    supplier = Supplier(code="meesho", name="Meesho", adapter_type="csv")
    product = Product(
        title=title,
        category="Sarees",
        description="Lightweight cotton kasavu saree with gold border.",
        image_url="https://example.com/kasavu.jpg",
        meesho_url="https://www.meesho.com/kasavu/p/999",
        cost_price_inr=Decimal(cost_price),
        selling_price_inr=Decimal(selling_price),
        shipping_cost_inr=Decimal("50.00"),
        return_policy="7 day easy return",
        stock_status="in_stock",
        estimated_delivery_days=5,
    )
    db.add_all([supplier, product])
    db.flush()
    if reviews_count > 0:
        db.add(ProductMetric(product_id=product.id, rating=4.5, reviews_count=reviews_count))
    listing = Listing(
        product_id=product.id,
        supplier_id=supplier.id,
        storefront_slug=f"slug-{product.id}",
        listed_price_inr=Decimal(selling_price),
        status="listed",
    )
    db.add(listing)
    db.commit()
    return product, listing


def test_pincode_serviceability_and_cod_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Validate Indian pincodes, remote prepaid-only areas, and COD limit."""
    monkeypatch.setenv("STOREFRONT_COD_LIMIT_INR", "1500")
    get_settings.cache_clear()

    ok = check_pincode_serviceability("682011", order_total_inr=749.0)
    assert ok.serviceable is True
    assert ok.cod_available is True
    assert ok.prepaid_available is True

    over_limit = check_pincode_serviceability("682011", order_total_inr=1800.0)
    assert over_limit.serviceable is True
    assert over_limit.cod_available is False
    assert over_limit.prepaid_available is True
    assert "COD is limited" in over_limit.message

    remote = check_pincode_serviceability("795001", order_total_inr=500.0)
    assert remote.serviceable is True
    assert remote.cod_available is False
    assert remote.prepaid_available is True

    invalid = check_pincode_serviceability("00123", order_total_inr=500.0)
    assert invalid.serviceable is False

    blocked = check_pincode_serviceability("999999", order_total_inr=500.0)
    assert blocked.serviceable is False

    get_settings.cache_clear()


def test_razorpay_test_mode_and_signature_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Razorpay order enforces test-mode key prefix and verifies HMAC-SHA256 signatures."""
    monkeypatch.setenv("RAZORPAY_KEY_ID", "rzp_live_blocked")
    monkeypatch.setenv("STOREFRONT_RAZORPAY_TEST_MODE", "true")
    get_settings.cache_clear()

    with pytest.raises(ValueError, match="rzp_test_"):
        create_razorpay_test_order(RazorpayOrderRequest(amount_inr=Decimal("599.00")))

    monkeypatch.setenv("RAZORPAY_KEY_ID", "rzp_test_demo123")
    get_settings.cache_clear()
    order = create_razorpay_test_order(RazorpayOrderRequest(amount_inr=Decimal("599.00")))
    assert order.test_mode is True
    assert order.amount_paise == 59900
    assert order.razorpay_order_id.startswith("order_test_")

    secret = "test_secret_xyz"
    sig = hmac.new(
        secret.encode("utf-8"),
        f"{order.razorpay_order_id}|pay_test_1".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    assert verify_razorpay_signature(
        razorpay_order_id=order.razorpay_order_id,
        razorpay_payment_id="pay_test_1",
        razorpay_signature=sig,
        key_secret=secret,
    ) is True
    assert verify_razorpay_signature(
        razorpay_order_id=order.razorpay_order_id,
        razorpay_payment_id="pay_test_1",
        razorpay_signature="bad_sig",
        key_secret=secret,
    ) is False

    get_settings.cache_clear()


def test_storefront_pages_events_and_checkout_to_orders(
    monkeypatch: pytest.MonkeyPatch,
    test_engine: Engine,
) -> None:
    """Verify mobile HTML pages, Meta Pixel hook, behavior_events, and /orders integration."""
    monkeypatch.setattr(main, "init_db", lambda: init_db(test_engine))
    monkeypatch.setenv("STOREFRONT_NAME", "Malabar Finds")
    monkeypatch.setenv("STOREFRONT_SELLER_LEGAL_NAME", "Malabar Finds LLP")
    monkeypatch.setenv("STOREFRONT_SELLER_GSTIN", "32ABCDE1234F1Z5")
    monkeypatch.setenv("META_PIXEL_ID", "1234567890")
    monkeypatch.setenv("STOREFRONT_COD_LIMIT_INR", "1000")
    monkeypatch.setenv("RAZORPAY_KEY_ID", "rzp_test_demo123")
    monkeypatch.setenv("RAZORPAY_KEY_SECRET", "rzp_secret_demo")
    get_settings.cache_clear()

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
        product, listing = _seed_listed_product(db, selling_price="699.00", reviews_count=24)
        product_id = product.id
        listing_id = listing.id

    with TestClient(app) as client:
        # Mobile-first HTML pages contain honest disclosures & Meta Pixel hook
        home = client.get("/storefront")
        assert home.status_code == 200
        assert "viewport" in home.text
        assert "Kerala Kasavu Saree" in home.text
        assert "Malabar Finds LLP" in home.text
        assert "32ABCDE1234F1Z5" in home.text
        assert "fbq('init', '1234567890')" in home.text

        pdp = client.get(f"/storefront/products/{product_id}")
        assert pdp.status_code == 200
        assert "Estimated delivery:" in pdp.text
        assert "7 day easy return" in pdp.text
        assert "24 verified reviews" in pdp.text

        assert client.get("/storefront/cart").status_code == 200
        assert client.get("/storefront/checkout").status_code == 200

        # Capture all requested behavior events
        for evt in (
            {"event_type": "view", "product_id": product_id, "listing_id": listing_id, "session_id": "s1"},
            {"event_type": "time_on_page", "product_id": product_id, "duration_seconds": 42.5, "session_id": "s1"},
            {"event_type": "add_to_cart", "product_id": product_id, "quantity": 1, "variant_size": "M", "session_id": "s1"},
            {"event_type": "checkout_started", "cart_value_inr": 749.0, "session_id": "s1"},
            {"event_type": "abandoned", "abandonment_stage": "checkout", "cart_value_inr": 749.0, "session_id": "s1"},
        ):
            r = client.post("/storefront/api/events", json=evt)
            assert r.status_code == 201

        assert len(client.get("/storefront/api/events?session_id=s1").json()) == 5

        # COD rejected when order total > ₹1,000 limit (2 * 699 + 50 = 1448)
        cod_over = client.post(
            "/storefront/api/checkout",
            json={
                "items": [{"product_id": product_id, "quantity": 2, "variant_size": "M"}],
                "payment_mode": "cod",
                "customer_name": "Deepa",
                "customer_phone": "+919876500099",
                "address_line": "1 MG Road",
                "city": "Kochi",
                "state": "Kerala",
                "pincode": "682011",
            },
        )
        assert cod_over.status_code == 400
        assert "COD is limited" in cod_over.json()["detail"]

        # Prepaid Razorpay test-mode checkout flows straight into /orders!
        rp_order = client.post(
            "/storefront/api/payments/razorpay/order",
            json={"amount_inr": 1448.0},
        ).json()
        pay_id = "pay_test_abc123"
        sig = hmac.new(
            b"rzp_secret_demo",
            f"{rp_order['razorpay_order_id']}|{pay_id}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

        checkout_ok = client.post(
            "/storefront/api/checkout",
            json={
                "items": [{"product_id": product_id, "quantity": 2, "variant_size": "L"}],
                "payment_mode": "prepaid",
                "customer_name": "Deepa",
                "customer_phone": "+919876500099",
                "address_line": "1 MG Road",
                "city": "Kochi",
                "state": "Kerala",
                "pincode": "682011",
                "session_id": "s1",
                "razorpay_order_id": rp_order["razorpay_order_id"],
                "razorpay_payment_id": pay_id,
                "razorpay_signature": sig,
            },
        )
        assert checkout_ok.status_code == 201
        resp_body = checkout_ok.json()
        assert resp_body["razorpay_test_mode"] is True
        assert resp_body["total_amount_inr"] == "1448.00"
        assert len(resp_body["orders"]) == 1
        assert resp_body["orders"][0]["copy_ready_package"]["variant_size"] == "L"
        assert resp_body["orders"][0]["supplier_order_task"]["status"] == "pending_placement"

        # Verify DB records flowed into /orders and purchase event captured in behavior_events
        with testing_session_local() as db:
            assert db.query(Order).count() == 1
            assert db.query(SupplierOrder).count() == 1
            assert db.query(BehaviorEvent).filter_by(event_type="purchase").count() == 1

    get_settings.cache_clear()
