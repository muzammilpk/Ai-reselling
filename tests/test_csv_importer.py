"""Tests for the manual Meesho CSV product importer, upload endpoint, and CLI."""

from collections.abc import Generator
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, inspect
from sqlalchemy.orm import Session, sessionmaker

import main
from data.database import get_db, init_db
from models import Product, ProductMetric
from services.csv_importer import (
    CSVFormatError,
    calculate_margin,
    import_products_csv_bytes,
    import_products_csv_text,
)
from services.import_csv_cli import main as cli_main

HEADER = (
    "name,category,supplier_price,my_selling_price,"
    "rating,review_count,image_url,return_policy"
)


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


def test_import_cleans_data_calculates_margins_and_persists(
    db_session: Session,
) -> None:
    """Valid rows (including currency symbols, commas, BOM, /5 rating) import cleanly."""
    csv_text = (
        "\ufeff"
        "Name , Category , Supplier Price , My Selling Price , Rating , Review Count , Image URL , Return Policy\n"
        '"  Cotton   Anarkali Kurti  ", " Women Ethnic ", "₹ 320.50", "Rs. 1,000", "4.3 / 5", "1,240", "https://images.example.com/kurti.jpg", " 7 days   easy return "\n'
        '"Brass Jhumka Set","Jewellery","INR 150","250","","","http://images.example.com/jhumka.png",""\n'
        "       , , , , , , , \n"
    )

    result = import_products_csv_text(db_session, csv_text)

    assert result.dry_run is False
    assert result.total_rows == 2
    assert result.created == 2
    assert result.updated == 0
    assert result.failed == 0
    assert result.errors == []

    products = db_session.query(Product).order_by(Product.id).all()
    assert len(products) == 2

    kurti = products[0]
    assert kurti.title == "Cotton Anarkali Kurti"
    assert kurti.category == "Women Ethnic"
    assert kurti.cost_price_inr == Decimal("320.50")
    assert kurti.selling_price_inr == Decimal("1000.00")
    assert kurti.margin_inr == Decimal("679.50")
    assert kurti.margin_percent == 67.95
    assert kurti.image_url == "https://images.example.com/kurti.jpg"
    assert kurti.return_policy == "7 days easy return"

    metrics = db_session.query(ProductMetric).all()
    assert len(metrics) == 1  # Jhumka had no rating or review_count
    assert metrics[0].product_id == kurti.id
    assert metrics[0].rating == 4.3
    assert metrics[0].reviews_count == 1240
    assert metrics[0].source == "csv_import"


def test_import_upserts_existing_and_duplicate_rows(db_session: Session) -> None:
    """Re-importing the same product updates prices/margin and appends a metric snapshot."""
    initial_csv = (
        f"{HEADER}\n"
        "Silk Saree,Sarees,400,800,4.1,50,https://example.com/saree.jpg,7 day return\n"
    )
    first = import_products_csv_text(db_session, initial_csv)
    assert first.created == 1
    assert first.updated == 0

    # Re-import with case change, blank image_url (should preserve existing), and duplicate in same CSV.
    update_csv = (
        f"{HEADER}\n"
        "silk saree,sarees,420,900,4.4,75,,\n"
        "Silk Saree,Sarees,450,900,4.5,80,https://example.com/saree-v2.jpg,No return\n"
    )
    second = import_products_csv_text(db_session, update_csv)
    assert second.created == 0
    assert second.updated == 2
    assert second.failed == 0

    products = db_session.query(Product).all()
    assert len(products) == 1
    saree = products[0]
    assert saree.cost_price_inr == Decimal("450.00")
    assert saree.selling_price_inr == Decimal("900.00")
    assert saree.margin_inr == Decimal("450.00")
    assert saree.margin_percent == 50.0
    assert saree.image_url == "https://example.com/saree-v2.jpg"
    assert saree.return_policy == "No return"

    metrics = db_session.query(ProductMetric).order_by(ProductMetric.id).all()
    assert len(metrics) == 3
    assert [m.reviews_count for m in metrics] == [50, 75, 80]


def test_import_reports_row_validation_errors_and_keeps_valid_rows(
    db_session: Session,
) -> None:
    """Invalid rows are reported with CSV row numbers while valid rows succeed."""
    csv_text = (
        f"{HEADER}\n"
        "Valid Kurti,Ethnic,200,500,4.2,10,https://example.com/ok.jpg,7 days\n"
        ",Ethnic,200,500,4.2,10,https://example.com/a.jpg,7 days\n"
        "Bad Price,Ethnic,-50,0,6.0,1.5,ftp://bad.example.com/x.jpg,7 days\n"
        "Text Price,Ethnic,abc,xyz,notnum,-2,not-a-url,7 days\n"
    )

    result = import_products_csv_text(db_session, csv_text)

    assert result.total_rows == 4
    assert result.created == 1
    assert result.failed == 3
    assert [err.row for err in result.errors] == [3, 4, 5]
    assert "name is required" in result.errors[0].message
    assert "greater than 0" in result.errors[1].message
    assert "rating must be between 0 and 5" in result.errors[1].message
    assert "review_count" in result.errors[1].message
    assert "image_url" in result.errors[1].message
    assert db_session.query(Product).count() == 1


def test_import_missing_columns_empty_duplicate_headers_and_bad_encoding(
    db_session: Session,
) -> None:
    """Malformed CSV headers or non-UTF8 content raise CSVFormatError."""
    with pytest.raises(CSVFormatError, match="empty"):
        import_products_csv_text(db_session, "")

    with pytest.raises(CSVFormatError, match="missing required columns"):
        import_products_csv_text(db_session, "name,category\nKurti,Ethnic\n")

    with pytest.raises(CSVFormatError, match="duplicate column headers"):
        import_products_csv_text(db_session, f"{HEADER},Name\n")

    with pytest.raises(CSVFormatError, match="UTF-8"):
        import_products_csv_bytes(db_session, b"\xff\xfe\x00\x00")


def test_import_dry_run_does_not_write_to_db(db_session: Session) -> None:
    """dry_run=True validates rows and calculates margins without persisting."""
    csv_text = (
        f"{HEADER}\n"
        "Dry Run Dupatta,Ethnic,100,250,4.0,5,https://example.com/d.jpg,7 days\n"
        "Dry Run Dupatta,Ethnic,120,300,4.2,9,https://example.com/d.jpg,7 days\n"
    )
    result = import_products_csv_text(db_session, csv_text, dry_run=True)

    assert result.dry_run is True
    assert result.created == 1
    assert result.updated == 1
    assert result.items[0].margin_inr == "150.00"
    assert result.items[0].margin_percent == 60.0
    assert db_session.query(Product).count() == 0
    assert db_session.query(ProductMetric).count() == 0


def test_upload_endpoint_imports_csv_and_handles_errors(
    monkeypatch: pytest.MonkeyPatch,
    test_engine: Engine,
) -> None:
    """POST /products/import-csv persists valid uploads and rejects invalid ones."""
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
        f"{HEADER}\n"
        "Cotton Stole,Accessories,120,299,4.5,88,https://example.com/stole.jpg,7 day return\n"
        "Bad Row,Accessories,0,299,4.5,10,,7 day return\n"
    ).encode("utf-8")

    with TestClient(app) as client:
        # Reject non-CSV extension
        resp_ext = client.post(
            "/products/import-csv",
            files={"file": ("products.xlsx", b"fake", "application/octet-stream")},
        )
        assert resp_ext.status_code == 400
        assert "Only .csv" in resp_ext.json()["detail"]

        # Reject missing headers
        resp_hdr = client.post(
            "/products/import-csv",
            files={"file": ("bad.csv", b"name,price\nItem,100\n", "text/csv")},
        )
        assert resp_hdr.status_code == 400
        assert "missing required columns" in resp_hdr.json()["detail"]

        # Dry run succeeds without persisting
        resp_dry = client.post(
            "/products/import-csv?dry_run=true",
            files={"file": ("meesho.csv", csv_content, "text/csv")},
        )
        assert resp_dry.status_code == 200
        dry_data = resp_dry.json()
        assert dry_data["dry_run"] is True
        assert dry_data["created"] == 1
        assert dry_data["failed"] == 1

        with testing_session_local() as check_db:
            assert check_db.query(Product).count() == 0

        # Real upload persists valid row
        resp_ok = client.post(
            "/products/import-csv",
            files={"file": ("meesho.csv", csv_content, "text/csv")},
        )
        assert resp_ok.status_code == 200
        data = resp_ok.json()
        assert data["filename"] == "meesho.csv"
        assert data["created"] == 1
        assert data["failed"] == 1
        assert data["items"][0]["margin_inr"] == "179.00"
        assert data["items"][0]["margin_percent"] == 59.87

        with testing_session_local() as check_db:
            assert check_db.query(Product).count() == 1
            assert check_db.query(ProductMetric).count() == 1


def test_cli_importer_imports_dry_runs_and_handles_failures(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI importer should support --db-url, --dry-run, and error exit codes."""
    db_file = tmp_path / "cli_test.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    csv_file = tmp_path / "meesho_export.csv"
    csv_file.write_text(
        f"{HEADER}\n"
        "Oxidised Earrings,Jewellery,80,200,4.6,210,https://example.com/ear.jpg,7 days\n",
        encoding="utf-8",
    )

    # Dry run does not save rows
    exit_dry = cli_main([str(csv_file), "--dry-run", "--db-url", db_url])
    assert exit_dry == 0
    out_dry = capsys.readouterr().out
    assert "[DRY RUN]" in out_dry
    assert "Margin: INR 120.00 (60.00%)" in out_dry

    # Real import saves row
    exit_ok = cli_main([str(csv_file), "--db-url", db_url])
    assert exit_ok == 0
    out_ok = capsys.readouterr().out
    assert "[IMPORT COMPLETE]" in out_ok
    assert "Created: 1" in out_ok

    verify_engine = create_engine(db_url, future=True)
    try:
        assert "products" in inspect(verify_engine).get_table_names()
        with sessionmaker(bind=verify_engine)() as session:
            product = session.query(Product).one()
            assert product.title == "Oxidised Earrings"
            assert product.margin_inr == Decimal("120.00")
            assert product.margin_percent == 60.0
    finally:
        verify_engine.dispose()

    # Missing file returns exit code 1
    assert cli_main([str(tmp_path / "missing.csv"), "--db-url", db_url]) == 1
    assert "not found" in capsys.readouterr().err

    # Invalid CSV (missing columns) returns exit code 1
    bad_csv = tmp_path / "bad.csv"
    bad_csv.write_text("name,price\nOops,100\n", encoding="utf-8")
    assert cli_main([str(bad_csv), "--db-url", db_url]) == 1
    assert "missing required columns" in capsys.readouterr().err
