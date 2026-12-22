"""Command-line importer for manually exported Meesho product CSV files.

Usage:
    python -m services.import_csv_cli path/to/products.csv
    python -m services.import_csv_cli path/to/products.csv --dry-run
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from sqlalchemy.orm import sessionmaker

from data.database import SessionLocal, _create_engine, init_db
from services.csv_importer import (
    CSVFormatError,
    ImportResult,
    import_products_csv_file,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="import_csv_cli",
        description=(
            "Import manually exported Meesho product CSV data into reseller-ai. "
            "Does not scrape Meesho."
        ),
    )
    parser.add_argument("csv_path", help="Path to the exported CSV file.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate rows and compute margins without writing to the database.",
    )
    parser.add_argument(
        "--db-url",
        default=None,
        help="Optional SQLAlchemy database URL override (defaults to config.DATABASE_URL).",
    )
    return parser


def _print_summary(result: ImportResult, csv_path: str) -> None:
    mode = "DRY RUN" if result.dry_run else "IMPORT COMPLETE"
    print(f"[{mode}] {csv_path}")
    print(
        f"Total rows: {result.total_rows} | "
        f"Created: {result.created} | "
        f"Updated: {result.updated} | "
        f"Failed: {result.failed}"
    )

    if result.items:
        print("\nProcessed products:")
        for item in result.items:
            print(
                f"  - [{item.action}] {item.name} | "
                f"Cost: INR {item.supplier_price} | Sell: INR {item.my_selling_price} | "
                f"Margin: INR {item.margin_inr} ({item.margin_percent:.2f}%)"
            )

    if result.errors:
        print("\nRow errors:")
        for err in result.errors:
            print(f"  - Row {err.row}: {err.message}")


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.db_url:
        custom_engine = _create_engine(args.db_url)
        init_db(custom_engine)
        session_factory = sessionmaker(
            bind=custom_engine, autocommit=False, autoflush=False, future=True
        )
    else:
        custom_engine = None
        init_db()
        session_factory = SessionLocal

    db = session_factory()
    try:
        result = import_products_csv_file(db, args.csv_path, dry_run=args.dry_run)
    except (FileNotFoundError, CSVFormatError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        db.close()
        if custom_engine is not None:
            custom_engine.dispose()

    _print_summary(result, args.csv_path)
    if result.total_rows > 0 and result.failed == result.total_rows:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
