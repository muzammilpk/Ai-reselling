"""Tests for the SupplierAdapter interface, CsvAdapter, history, and price-change alerts."""

from collections.abc import Generator
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, inspect
from sqlalchemy.orm import Session, sessionmaker

import main
from data.database import get_db, init_db
from models import AIDecisionLog, Listing, Product, ProductMetric, Supplier, SupplierPriceHistory
from services.suppliers import (
    CsvAdapter,
    SupplierAdapter,
    SupplierFormatError,
    calculate_margin,
    get_supplier_adapter,
    list_supplier_adapters,
)
from services.suppliers.import_cli import main as cli_main

HEADER = (
    "name,category,supplier_price,my_selling_price,"
    "rating,review_count,image_url,return_policy"
)


def test_adapter_interface_and_registry() -> None:
    """CsvAdapter implements SupplierAdapter and is registered for Meesho."""
    adapter = get_supplier_adapter("meesho")
    assert isinstance(adapter, SupplierAdapter)
    assert isinstance(adapter, CsvAdapter)
    assert adapter.supplier_code == "meesho"
    assert any(item["supplier_code"] == "meesho" for item in list_supplier_adapters())

    with pytest.raises(ValueError, match="Unsupported supplier adapter"):
        get_supplier_adapter("unknown_platform")


def test_calculate_margin_positive_zero_and_negative() -> None:
    """Margin INR and margin % (of selling price) should round to 2 decimals."""
    assert calculate_margin(Decimal("320.00"), Decimal("599.00")) == (
        Decimal("279.00"),
        46.58,
    )
    assert calculate_margin(Decimal("500.00"), Decimal("500.00")) == (
        Decimal("0.00"),
        0.0,
    )
    assert calculate_margin(Decimal("600.00"), Decimal("500.00")) == (
        Decimal("-100.00"),
        -20.0,
    )


def test_csv_adapter_cleans_imports_and_tracks_price_history(
    db_session: Session,
) -> None:
    """Valid CSV rows (BOM, currency symbols, optional SKU/stock/delivery) persist history."""
    csv_text = (
        "\ufeff"
        "Name , Category , Supplier Price , My Selling Price , Rating , Review Count , "
        "Image URL , Return Policy , Supplier SKU , Stock Status , Estimated Delivery Days\n"
        '"  Cotton   Anarkali Kurti  ", " Women Ethnic ", "₹ 320.50", "Rs. 1,000", '
        '"4.3 / 5", "1,240", "https://images.example.com/kurti.jpg", " 7 days   easy return ", '
        '"MSH-K-01", "in stock", "5"\n'
        '"Brass Jhumka Set","Jewellery","INR 150","250","","","http://images.example.com/jhumka.png","","","",""\n'
        "       , , , , , , , , , , \n"
    )
    adapter = CsvAdapter()
    result = adapter.import_products(db_session, csv_text)

    assert result.supplier_code == "meesho"
    assert result.adapter_type == "csv"
    assert result.total_rows == 2
    assert result.created == 2
    assert result.updated == 0
    assert result.failed == 0
    assert result.history_recorded == 2
    assert result.price_alerts == []

    supplier = db_session.query(Supplier).one()
    assert supplier.code == "meesho"

    products = db_session.query(Product).order_by(Product.id).all()
    kurti = products[0]
    assert kurti.title == "Cotton Anarkali Kurti"
    assert kurti.cost_price_inr == Decimal("320.50")
    assert kurti.selling_price_inr == Decimal("1000.00")
    assert kurti.margin_inr == Decimal("679.50")
    assert kurti.margin_percent == 67.95
    assert kurti.stock_status == "in_stock"
    assert kurti.estimated_delivery_days == 5

    # check_price and check_stock read latest supplier_price_history snapshot.
    price_check = adapter.check_price(db_session, kurti.id)
    assert price_check.current_price_inr == "320.50"
    assert price_check.is_listed is False

    stock_check = adapter.check_stock(db_session, kurti.id)
    assert stock_check.stock_status == "in_stock"
    assert stock_check.estimated_delivery_days == 5

    assert db_session.query(SupplierPriceHistory).count() == 2
    assert db_session.query(ProductMetric).count() == 1


def test_price_change_triggers_alert_only_for_listed_products(
    db_session: Session,
) -> None:
    """Changing supplier price alerts on active Listing and logs to ai_decision_log."""
    adapter = CsvAdapter(price_alert_threshold_pct=1.0)
    first_csv = (
        f"{HEADER}\n"
        "Listed Saree,Sarees,400,800,4.2,40,https://example.com/s.jpg,7 days\n"
        "Unlisted Scarf,Accessories,150,350,4.0,12,https://example.com/sc.jpg,7 days\n"
    )
    adapter.import_products(db_session, first_csv)

    saree = db_session.query(Product).filter_by(title="Listed Saree").one()
    supplier = db_session.query(Supplier).filter_by(code="meesho").one()
    listing = Listing(
        product_id=saree.id,
        supplier_id=supplier.id,
        listed_price_inr=Decimal("800.00"),
        status="listed",
    )
    db_session.add(listing)
    db_session.commit()

    # Re-import with supplier price hike (+15% on listed saree, +20% on unlisted scarf).
    second_csv = (
        f"{HEADER}\n"
        "Listed Saree,Sarees,460,800,4.2,45,https://example.com/s.jpg,7 days\n"
        "Unlisted Scarf,Accessories,180,350,4.0,15,https://example.com/sc.jpg,7 days\n"
    )
    res = adapter.import_products(db_session, second_csv)

    assert res.updated == 2
    assert len(res.price_alerts) == 1  # Only the listed saree fires an alert
    alert = res.price_alerts[0]
    assert alert.product_id == saree.id
    assert alert.previous_price_inr == "400.00"
    assert alert.new_price_inr == "460.00"
    assert alert.price_change_pct == 15.0

    db_session.refresh(listing)
    assert listing.is_price_alert_active is True
    assert listing.last_price_alert_at is not None

    # Price check reflects the latest alert state.
    price_check = adapter.check_price(db_session, saree.id)
    assert price_check.alert_triggered is True
    assert price_check.previous_price_inr == "400.00"
    assert price_check.current_price_inr == "460.00"
    assert price_check.is_listed is True

    # Alert logged in ai_decision_log.
    logs = db_session.query(AIDecisionLog).filter_by(decision_type="price_change_alert").all()
    assert len(logs) == 1


def test_csv_adapter_validation_errors_and_dry_run(db_session: Session) -> None:
    """Row errors are reported, malformed headers raise SupplierFormatError, dry-run skips writes."""
    adapter = CsvAdapter()

    with pytest.raises(SupplierFormatError, match="empty"):
        adapter.import_products(db_session, "")
    with pytest.raises(SupplierFormatError, match="missing required columns"):
        adapter.import_products(db_session, "name,category\nKurti,Ethnic\n")
    with pytest.raises(SupplierFormatError, match="duplicate column headers"):
        adapter.import_products(db_session, f"{HEADER},Name\n")
    with pytest.raises(SupplierFormatError, match="UTF-8"):
        adapter.import_products(db_session, b"\xff\xfe\x00\x00")

    bad_rows = (
        f"{HEADER}\n"
        "Valid Kurti,Ethnic,200,500,4.2,10,https://example.com/ok.jpg,7 days\n"
        ",Ethnic,200,500,4.2,10,https://example.com/a.jpg,7 days\n"
        "Bad Price,Ethnic,-50,0,6.0,1.5,ftp://bad.example.com/x.jpg,7 days\n"
    )
    dry = adapter.import_products(db_session, bad_rows, dry_run=True)
    assert dry.dry_run is True
    assert dry.created == 1
    assert dry.failed == 2
    assert db_session.query(Product).count() == 0
    assert db_session.query(SupplierPriceHistory).count() == 0

    real = adapter.import_products(db_session, bad_rows)
    assert real.created == 1
    assert real.failed == 2
    assert [err.row for err in real.errors] == [3, 4]


def test_supplier_endpoints_and_legacy_upload_shortcut(
    monkeypatch: pytest.MonkeyPatch,
    test_engine: Engine,
) -> None:
    """Verify /suppliers, import endpoints, check_price, and check_stock routes."""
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

    csv_content = (
        f"{HEADER},stock_status,estimated_delivery_days\n"
        "Cotton Stole,Accessories,120,299,4.5,88,https://example.com/stole.jpg,7 day return,in_stock,4\n"
    ).encode("utf-8")

    with TestClient(app) as client:
        sup_resp = client.get("/suppliers")
        assert sup_resp.status_code == 200
        assert sup_resp.json()[0]["supplier_code"] == "meesho"

        # Upload via /suppliers/meesho/import-csv
        up_resp = client.post(
            "/suppliers/meesho/import-csv",
            files={"file": ("meesho.csv", csv_content, "text/csv")},
        )
        assert up_resp.status_code == 200
        data = up_resp.json()
        assert data["supplier_code"] == "meesho"
        assert data["created"] == 1
        assert data["history_recorded"] == 1
        product_id = data["items"][0]["product_id"]

        # Check price & stock endpoints
        p_resp = client.get(f"/suppliers/meesho/products/{product_id}/price")
        assert p_resp.status_code == 200
        assert p_resp.json()["current_price_inr"] == "120.00"

        s_resp = client.get(f"/suppliers/meesho/products/{product_id}/stock")
        assert s_resp.status_code == 200
        assert s_resp.json()["stock_status"] == "in_stock"
        assert s_resp.json()["estimated_delivery_days"] == 4

        # /products/import-csv shortcut works too
        shortcut_resp = client.post(
            "/products/import-csv?dry_run=true",
            files={"file": ("meesho.csv", csv_content, "text/csv")},
        )
        assert shortcut_resp.status_code == 200
        assert shortcut_resp.json()["dry_run"] is True

        # Non-CSV rejected
        bad_ext = client.post(
            "/suppliers/meesho/import-csv",
            files={"file": ("items.xlsx", b"fake", "application/octet-stream")},
        )
        assert bad_ext.status_code == 400


def test_supplier_import_cli(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI importer imports via CsvAdapter, supports --dry-run, and handles errors."""
    db_file = tmp_path / "cli_supplier.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    csv_file = tmp_path / "meesho_export.csv"
    csv_file.write_text(
        f"{HEADER}\n"
        "Oxidised Earrings,Jewellery,80,200,4.6,210,https://example.com/ear.jpg,7 days\n",
        encoding="utf-8",
    )

    assert cli_main([str(csv_file), "--dry-run", "--db-url", db_url]) == 0
    assert "[DRY RUN]" in capsys.readouterr().out

    assert cli_main([str(csv_file), "--supplier", "meesho", "--db-url", db_url]) == 0
    out_ok = capsys.readouterr().out
    assert "[IMPORT COMPLETE]" in out_ok
    assert "History rows: 1" in out_ok

    verify_engine = create_engine(db_url, future=True)
    try:
        assert "supplier_price_history" in inspect(verify_engine).get_table_names()
        with sessionmaker(bind=verify_engine)() as session:
            assert session.query(Product).count() == 1
            assert session.query(SupplierPriceHistory).count() == 1
    finally:
        verify_engine.dispose()

    assert cli_main([str(tmp_path / "missing.csv"), "--db-url", db_url]) == 1
    assert "not found" in capsys.readouterr().err
