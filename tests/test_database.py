"""Tests for SQLAlchemy database setup and the 8 core ORM tables."""

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from data.database import _create_engine, init_db
from models import (
    AdCampaign,
    AdResult,
    ContentPost,
    Conversation,
    Customer,
    Order,
    Product,
    ProductMetric,
)

EXPECTED_TABLES = {
    "products",
    "product_metrics",
    "customers",
    "conversations",
    "orders",
    "ad_campaigns",
    "ad_results",
    "content_posts",
    "trend_cache",
    "channel_results",
    "channel_plans",
}


def test_all_expected_tables_created(test_engine: Engine) -> None:
    """init_db should create all 8 required tables in SQLite."""
    inspector = inspect(test_engine)
    assert set(inspector.get_table_names()) == EXPECTED_TABLES


def test_sqlite_foreign_keys_enabled(test_engine: Engine) -> None:
    """SQLite connections must enforce foreign-key constraints."""
    with test_engine.connect() as conn:
        pragma_value = conn.execute(text("PRAGMA foreign_keys")).scalar_one()
    assert pragma_value == 1


def test_file_backed_sqlite_creates_parent_directory(tmp_path: Path) -> None:
    """_create_engine should create missing parent directories for SQLite files."""
    db_file = tmp_path / "nested" / "dir" / "test.db"
    engine = _create_engine(f"sqlite:///{db_file.as_posix()}")
    try:
        init_db(engine)
        assert db_file.exists()
        assert set(inspect(engine).get_table_names()) == EXPECTED_TABLES
    finally:
        engine.dispose()


def test_all_models_persist_and_relate(db_session: Session) -> None:
    """Records should persist and navigate relationships across all 8 tables."""
    product = Product(
        sku="SKU-KURTI-001",
        meesho_product_id="MSH-1001",
        title="Cotton Anarkali Kurti",
        category="Women Ethnic",
        cost_price_inr=Decimal("320.00"),
        selling_price_inr=Decimal("599.00"),
        shipping_cost_inr=Decimal("40.00"),
        stock_status="in_stock",
    )
    metric = ProductMetric(
        product=product,
        views=1200,
        clicks=150,
        orders_count=12,
        revenue_inr=Decimal("7188.00"),
        profit_inr=Decimal("2868.00"),
        rating=4.3,
        reviews_count=8,
        source="meesho",
    )
    customer = Customer(
        name="Priya Sharma",
        phone="+919876543210",
        channel="whatsapp",
        city="Jaipur",
        state="Rajasthan",
        pincode="302001",
    )
    conversation = Conversation(
        customer=customer,
        channel="whatsapp",
        direction="inbound",
        sender_type="customer",
        message_text="Is size M available?",
        intent="availability_inquiry",
    )
    order = Order(
        order_number="ORD-2026-0001",
        meesho_order_id="MO-9001",
        customer=customer,
        product=product,
        quantity=1,
        unit_price_inr=Decimal("599.00"),
        cost_price_inr=Decimal("320.00"),
        shipping_charge_inr=Decimal("40.00"),
        total_amount_inr=Decimal("639.00"),
        margin_inr=Decimal("279.00"),
        payment_mode="cod",
        status="pending",
    )
    campaign = AdCampaign(
        product=product,
        platform="meta",
        name="Kurti Launch Campaign",
        objective="messages",
        status="active",
        daily_budget_inr=Decimal("500.00"),
        start_date=date(2026, 12, 1),
    )
    ad_result = AdResult(
        campaign=campaign,
        report_date=date(2026, 12, 2),
        impressions=5000,
        reach=4200,
        clicks=210,
        conversions=9,
        spend_inr=Decimal("450.00"),
        revenue_inr=Decimal("5391.00"),
        roas=11.98,
        ctr=0.042,
        cpc_inr=Decimal("2.14"),
    )
    post = ContentPost(
        product=product,
        platform="instagram",
        content_type="reel",
        title="Summer Kurti Try-On",
        caption="Affordable festive wear!",
        status="published",
        views=3400,
        likes=240,
    )

    db_session.add_all(
        [product, metric, customer, conversation, order, campaign, ad_result, post]
    )
    db_session.commit()

    assert len(product.metrics) == 1
    assert len(product.orders) == 1
    assert len(product.ad_campaigns) == 1
    assert len(product.content_posts) == 1
    assert len(customer.conversations) == 1
    assert len(customer.orders) == 1
    assert len(campaign.results) == 1
    assert order.customer_id == customer.id
    assert order.product_id == product.id
    assert ad_result.campaign_id == campaign.id


def test_foreign_key_violation_raises_integrity_error(db_session: Session) -> None:
    """Inserting a child row with a non-existent foreign key must fail."""
    bad_metric = ProductMetric(product_id=9999, views=10)
    db_session.add(bad_metric)
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_ad_results_unique_campaign_date_constraint(db_session: Session) -> None:
    """Duplicate (campaign_id, report_date) rows must be rejected."""
    campaign = AdCampaign(platform="meta", name="Duplicate Test")
    db_session.add(campaign)
    db_session.commit()

    db_session.add(AdResult(campaign_id=campaign.id, report_date=date(2026, 12, 1)))
    db_session.commit()

    db_session.add(AdResult(campaign_id=campaign.id, report_date=date(2026, 12, 1)))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_delete_behaviors_cascade_set_null_and_restrict(db_session: Session) -> None:
    """Verify CASCADE, SET NULL, and RESTRICT foreign-key policies."""
    product = Product(
        title="Saree",
        cost_price_inr=Decimal("400.00"),
        selling_price_inr=Decimal("750.00"),
    )
    campaign = AdCampaign(product=product, platform="meta", name="Saree Campaign")
    post = ContentPost(product=product, platform="instagram", content_type="post")
    metric = ProductMetric(product=product, views=50)
    ad_result = AdResult(campaign=campaign, report_date=date(2026, 12, 3))
    customer = Customer(name="Asha", phone="+919000000001")
    conversation = Conversation(
        customer=customer,
        channel="whatsapp",
        direction="inbound",
        message_text="Hello",
    )
    db_session.add_all(
        [product, campaign, post, metric, ad_result, customer, conversation]
    )
    db_session.commit()

    # Deleting product cascades to metrics and sets campaign/post product_id to NULL.
    db_session.delete(product)
    db_session.commit()

    db_session.expire_all()
    assert db_session.query(ProductMetric).count() == 0
    assert db_session.get(AdCampaign, campaign.id).product_id is None
    assert db_session.get(ContentPost, post.id).product_id is None

    # Deleting campaign cascades to ad_results.
    db_session.delete(campaign)
    db_session.commit()
    assert db_session.query(AdResult).count() == 0

    # Deleting customer with an order is restricted; without orders it cascades to conversations.
    another_product = Product(
        title="Bangles",
        cost_price_inr=Decimal("100.00"),
        selling_price_inr=Decimal("250.00"),
    )
    order = Order(
        order_number="ORD-RESTRICT-1",
        customer=customer,
        product=another_product,
        unit_price_inr=Decimal("250.00"),
        cost_price_inr=Decimal("100.00"),
        total_amount_inr=Decimal("250.00"),
        margin_inr=Decimal("150.00"),
    )
    db_session.add_all([another_product, order])
    db_session.commit()

    db_session.delete(customer)
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()

    db_session.delete(order)
    db_session.commit()
    db_session.delete(customer)
    db_session.commit()
    assert db_session.query(Conversation).count() == 0


def test_init_db_migrates_legacy_products_table(tmp_path: Path) -> None:
    """init_db should safely add new CSV-importer columns to an older SQLite DB."""
    db_file = tmp_path / "legacy.db"
    engine = _create_engine(f"sqlite:///{db_file.as_posix()}")
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE products (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        title VARCHAR(255) NOT NULL,
                        cost_price_inr NUMERIC(10, 2) NOT NULL,
                        selling_price_inr NUMERIC(10, 2) NOT NULL,
                        shipping_cost_inr NUMERIC(10, 2) NOT NULL DEFAULT 0,
                        stock_status VARCHAR(32) NOT NULL DEFAULT 'unknown',
                        is_active BOOLEAN NOT NULL DEFAULT 1,
                        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
            )
        init_db(engine)
        cols = {col["name"] for col in inspect(engine).get_columns("products")}
        assert {"image_url", "return_policy", "margin_inr", "margin_percent"} <= cols
    finally:
        engine.dispose()
