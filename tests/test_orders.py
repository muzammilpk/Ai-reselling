"""Tests for /orders manual supplier fulfillment, pre-checks, shipments, returns, and true profit."""

from collections.abc import Generator
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, inspect, text
from sqlalchemy.orm import Session, sessionmaker

import main
from data.database import _create_engine, get_db, init_db
from models import AIDecisionLog, Order, OrderItem, Product, ReturnRecord, Shipment, Supplier, SupplierOrder, SupplierPriceHistory
from orders import (
    CreateCustomerOrderRequest,
    MarkSupplierOrderPlacedRequest,
    RecordReturnRequest,
    ShipmentUpdateRequest,
    compute_true_order_profit,
    create_customer_order,
    mark_supplier_order_placed,
    pre_placement_check,
    record_order_return,
    update_shipment_status,
)
from services.suppliers import CsvAdapter


def _seed_product_via_csv(
    db: Session,
    *,
    title: str = "Cotton Anarkali Kurti",
    supplier_price: str = "300",
    selling_price: str = "599",
    stock_status: str = "in_stock",
    meesho_url: str = "https://www.meesho.com/example-kurti/p/12345",
) -> Product:
    header = (
        "name,category,supplier_price,my_selling_price,"
        "rating,review_count,image_url,return_policy,stock_status"
    )
    adapter = CsvAdapter()
    adapter.import_products(
        db,
        f"{header}\n{title},Women Ethnic,{supplier_price},{selling_price},4.4,50,https://example.com/k.jpg,7 days,{stock_status}\n",
    )
    product = db.query(Product).filter_by(title=title).one()
    product.meesho_url = meesho_url
    db.commit()
    return product


def test_create_order_builds_supplier_task_and_copy_package(db_session: Session) -> None:
    """Creating a storefront order generates a manual supplier task and copy-ready block."""
    product = _seed_product_via_csv(db_session)

    res = create_customer_order(
        db_session,
        CreateCustomerOrderRequest(
            product_id=product.id,
            quantity=2,
            variant_size="L",
            unit_price_inr=Decimal("599.00"),
            shipping_charge_inr=Decimal("50.00"),
            payment_mode="cod",
            ad_cost_inr=Decimal("60.00"),
            customer_name="Anjali Nair",
            customer_phone="+919876543210",
            address_line="12 MG Road, Ernakulam",
            city="Kochi",
            state="Kerala",
            pincode="682011",
        ),
    )

    assert res.supplier_order_task is not None
    assert res.supplier_order_task.status == "pending_placement"
    assert res.supplier_order_task.manual_placement_only is True

    pkg = res.copy_ready_package
    assert pkg.manual_placement_only is True
    assert pkg.product_link == "https://www.meesho.com/example-kurti/p/12345"
    assert pkg.variant_size == "L"
    assert pkg.quantity == 2
    assert pkg.customer_name == "Anjali Nair"
    assert pkg.customer_phone == "+919876543210"
    assert "682011" in pkg.full_address
    assert pkg.pincode == "682011"
    assert "Variant/Size: L" in pkg.copy_text
    assert "MANUAL ONLY" in pkg.copy_text

    assert db_session.query(Order).count() == 1
    assert db_session.query(OrderItem).count() == 1
    assert db_session.query(SupplierOrder).count() == 1
    assert db_session.query(Shipment).count() == 1


def test_pre_placement_check_warns_on_margin_drop_negative_margin_and_oos(
    db_session: Session,
) -> None:
    """Pre-check detects supplier price hikes, negative margins, and out-of-stock."""
    product = _seed_product_via_csv(db_session, supplier_price="300", selling_price="599")
    supplier = db_session.query(Supplier).filter_by(code="meesho").one()

    order_res = create_customer_order(
        db_session,
        CreateCustomerOrderRequest(
            product_id=product.id,
            quantity=1,
            unit_price_inr=Decimal("599.00"),
            shipping_charge_inr=Decimal("50.00"),
            payment_mode="cod",
            ad_cost_inr=Decimal("60.00"),
            customer_phone="+919876500001",
            customer_name="Riya",
            address_line="10 Park St",
            city="Kolkata",
            state="West Bengal",
            pincode="700016",
        ),
    )
    assert order_res.pre_placement_check.safe_to_place is True
    assert order_res.pre_placement_check.margin_dropped is False

    # Case 1: moderate price rise -> margin dropped, still positive.
    db_session.add(
        SupplierPriceHistory(
            supplier_id=supplier.id,
            product_id=product.id,
            supplier_price_inr=Decimal("360.00"),
            previous_price_inr=Decimal("300.00"),
            price_change_pct=20.0,
            stock_status="low_stock",
        )
    )
    db_session.commit()

    check_drop = pre_placement_check(db_session, order_res.id, log_warning=True)
    assert check_drop.margin_dropped is True
    assert check_drop.negative_margin is False
    assert check_drop.safe_to_place is True
    assert any("LOW STOCK" in w for w in check_drop.warnings)
    assert any("dropped" in w.lower() for w in check_drop.warnings)

    # Case 2: huge price spike + out of stock -> negative margin & unsafe to place.
    db_session.add(
        SupplierPriceHistory(
            supplier_id=supplier.id,
            product_id=product.id,
            supplier_price_inr=Decimal("600.00"),
            previous_price_inr=Decimal("360.00"),
            price_change_pct=66.67,
            stock_status="out_of_stock",
        )
    )
    db_session.commit()

    check_bad = pre_placement_check(db_session, order_res.id, log_warning=True)
    assert check_bad.margin_dropped is True
    assert check_bad.negative_margin is True
    assert check_bad.safe_to_place is False
    assert any("NEGATIVE" in w for w in check_bad.warnings)
    assert any("OUT OF STOCK" in w for w in check_bad.warnings)
    assert db_session.query(AIDecisionLog).filter_by(decision_type="pre_placement_warning").count() >= 2


def test_manual_placement_shipment_tracking_returns_and_true_profit(
    db_session: Session,
) -> None:
    """Full lifecycle: manual placement -> shipment -> delivered -> return loss bearer & true profit."""
    product = _seed_product_via_csv(db_session, supplier_price="300", selling_price="599")
    order_res = create_customer_order(
        db_session,
        CreateCustomerOrderRequest(
            product_id=product.id,
            quantity=1,
            variant_size="M",
            unit_price_inr=Decimal("599.00"),
            shipping_charge_inr=Decimal("50.00"),
            payment_mode="cod",
            payment_fee_pct=2.0,
            cod_handling_cost_inr=Decimal("30.00"),
            ad_cost_inr=Decimal("60.00"),
            customer_name="Meera",
            customer_phone="+919800001111",
            address_line="24 Anna Salai",
            city="Chennai",
            state="Tamil Nadu",
            pincode="600002",
        ),
    )

    # Customer payment = 599 + 50 = 649.00
    # Payment fee (2%) = 12.98, COD = 30.00, Ad = 60.00, Supplier+ship = 350.00
    # True profit before return = 649 - 350 - 12.98 - 30 - 60 = 196.02
    assert order_res.true_profit.true_profit_inr == "196.02"

    placed = mark_supplier_order_placed(
        db_session,
        order_res.id,
        MarkSupplierOrderPlacedRequest(
            supplier_order_id="MSH-ORD-778899",
            tracking_number="DLV998877",
            carrier="Delhivery",
            estimated_delivery_date=date(2026, 12, 28),
        ),
    )
    assert placed.status == "placed_on_meesho"
    assert placed.supplier_order_task is not None
    assert placed.supplier_order_task.external_order_id == "MSH-ORD-778899"
    assert placed.shipment is not None
    assert placed.shipment.tracking_number == "DLV998877"

    shipped = update_shipment_status(
        db_session,
        order_res.id,
        ShipmentUpdateRequest(status="in_transit"),
    )
    assert shipped.status == "shipped"
    assert shipped.shipment is not None and shipped.shipment.shipped_at is not None

    delivered = update_shipment_status(
        db_session,
        order_res.id,
        ShipmentUpdateRequest(status="delivered"),
    )
    assert delivered.status == "delivered"
    assert delivered.shipment is not None and delivered.shipment.delivered_at is not None

    # Supplier bears 100% of defective return -> seller return loss = 0.00!
    sup_ret = record_order_return(
        db_session,
        order_res.id,
        RecordReturnRequest(
            return_type="damaged",
            reason="Torn sleeve on arrival",
            status="refunded",
            refund_amount_inr=Decimal("300.00"),
            reverse_shipping_cost_inr=Decimal("90.00"),
            loss_bearer="supplier",
        ),
    )
    assert sup_ret.status == "returned"
    assert sup_ret.true_profit.gross_return_amount_inr == "390.00"
    assert sup_ret.true_profit.return_loss_borne_by_seller_inr == "0.00"
    assert sup_ret.true_profit.true_profit_inr == "196.02"

    # Shared return (50%) adds seller loss of 50% * (100 + 80) = 90.00!
    shared_ret = record_order_return(
        db_session,
        order_res.id,
        RecordReturnRequest(
            return_type="customer_return",
            reason="Color mismatch",
            status="approved",
            refund_amount_inr=Decimal("100.00"),
            reverse_shipping_cost_inr=Decimal("80.00"),
            loss_bearer="shared",
        ),
    )
    assert shared_ret.true_profit.return_loss_borne_by_seller_inr == "90.00"
    assert shared_ret.true_profit.true_profit_inr == "106.02"
    assert db_session.query(ReturnRecord).count() == 2


def test_orders_endpoints_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
    test_engine: Engine,
) -> None:
    """Verify all /orders/* endpoints end-to-end."""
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
        product_id = _seed_product_via_csv(db).id

    with TestClient(app) as client:
        create_resp = client.post(
            "/orders",
            json={
                "product_id": product_id,
                "quantity": 1,
                "variant_size": "XL",
                "payment_mode": "prepaid",
                "customer_name": "Divya",
                "customer_phone": "+919811112222",
                "address_line": "5 Brigade Rd",
                "city": "Bengaluru",
                "state": "Karnataka",
                "pincode": "560001",
            },
        )
        assert create_resp.status_code == 201
        order_id = create_resp.json()["id"]
        assert create_resp.json()["copy_ready_package"]["variant_size"] == "XL"
        assert create_resp.json()["true_profit"]["cod_handling_cost_inr"] == "0.00"

        assert len(client.get("/orders").json()) == 1
        assert client.get(f"/orders/{order_id}").status_code == 200
        assert client.get(f"/orders/{order_id}/pre-check").status_code == 200

        place_resp = client.post(
            f"/orders/{order_id}/place-supplier-order",
            json={"supplier_order_id": "MSH-555", "tracking_number": "TRK-555"},
        )
        assert place_resp.status_code == 200
        assert place_resp.json()["status"] == "placed_on_meesho"

        ship_resp = client.patch(
            f"/orders/{order_id}/shipment",
            json={"status": "delivered"},
        )
        assert ship_resp.status_code == 200
        assert ship_resp.json()["status"] == "delivered"

        ret_resp = client.post(
            f"/orders/{order_id}/returns",
            json={
                "return_type": "rto",
                "reason": "Buyer did not answer",
                "status": "received",
                "reverse_shipping_cost_inr": "90.00",
                "loss_bearer": "seller",
            },
        )
        assert ret_resp.status_code == 200
        assert ret_resp.json()["true_profit"]["return_loss_borne_by_seller_inr"] == "90.00"

        prof_resp = client.get(f"/orders/{order_id}/profit")
        assert prof_resp.status_code == 200
        assert prof_resp.json()["return_loss_borne_by_seller_inr"] == "90.00"


def test_init_db_migrates_legacy_orders_and_returns_tables(tmp_path: Path) -> None:
    """init_db should safely add new fulfillment/profit columns to older tables."""
    db_file = tmp_path / "legacy_orders.db"
    engine = _create_engine(f"sqlite:///{db_file.as_posix()}")
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE orders (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        order_number VARCHAR(64) NOT NULL UNIQUE,
                        customer_id INTEGER NOT NULL,
                        product_id INTEGER NOT NULL,
                        quantity INTEGER NOT NULL DEFAULT 1,
                        unit_price_inr NUMERIC(10, 2) NOT NULL,
                        cost_price_inr NUMERIC(10, 2) NOT NULL,
                        shipping_charge_inr NUMERIC(10, 2) NOT NULL DEFAULT 0,
                        total_amount_inr NUMERIC(12, 2) NOT NULL,
                        margin_inr NUMERIC(12, 2) NOT NULL,
                        payment_mode VARCHAR(20) NOT NULL DEFAULT 'cod',
                        status VARCHAR(32) NOT NULL DEFAULT 'pending',
                        ordered_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE returns (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        order_id INTEGER NOT NULL,
                        return_type VARCHAR(32) NOT NULL DEFAULT 'customer_return',
                        status VARCHAR(32) NOT NULL DEFAULT 'requested',
                        refund_amount_inr NUMERIC(12, 2) NOT NULL DEFAULT 0,
                        reverse_shipping_cost_inr NUMERIC(10, 2) NOT NULL DEFAULT 0,
                        requested_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
            )
        init_db(engine)
        order_cols = {c["name"] for c in inspect(engine).get_columns("orders")}
        ret_cols = {c["name"] for c in inspect(engine).get_columns("returns")}
        assert {
            "variant_size",
            "payment_fee_inr",
            "cod_handling_cost_inr",
            "ad_cost_inr",
            "customer_payment_inr",
        } <= order_cols
        assert {"loss_bearer", "seller_loss_share_pct"} <= ret_cols
    finally:
        engine.dispose()
