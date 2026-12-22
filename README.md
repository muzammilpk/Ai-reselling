# reseller-ai

Foundation project for automating a Meesho reselling business in India. Built with **FastAPI**, **SQLite via SQLAlchemy 2.0**, and **Pydantic Settings**.

> **Current status:** Foundation plus manual Meesho CSV product importer (API upload endpoint + CLI). No scraping is performed.

## Project Structure

```text
reseller-ai/
├── .env.example        # Template listing all supported environment variables
├── .gitignore          # Excludes secrets, virtualenvs, caches, and SQLite files
├── config.py           # Environment-driven configuration and API key settings
├── main.py             # Minimal FastAPI entrypoint with startup DB init and /health
├── pyproject.toml      # Project metadata and pytest configuration
├── requirements.txt    # Runtime and test dependencies
├── data/               # Database engine, session factory, and schema initialization
├── models/             # SQLAlchemy 2.0 ORM table definitions
├── agents/             # Placeholder for future AI agents
├── services/           # Placeholder for future business logic and integrations
├── dashboard/          # Placeholder for future web dashboard UI and routes
└── tests/              # Automated test suite for config, schema, and API bootstrap
```

## Module Overview

### `config.py`
Centralized `Settings` class built with `pydantic-settings`. Reads application settings, the database URL, and external API keys from environment variables (and optionally from a local `.env` file). All API keys default to `None` so development and tests run without secrets.

### `/data`
Handles database connectivity and lifecycle:
- `database.py` creates the SQLAlchemy engine, enables SQLite foreign-key enforcement (`PRAGMA foreign_keys=ON`), creates missing parent directories for file-backed SQLite databases, and provides `SessionLocal`, `get_db()` (FastAPI dependency), and `init_db()`.

### `/models`
Defines the SQLAlchemy 2.0 ORM schema across modular files:
- `base.py` — Shared `Base` declarative class and `TimestampMixin` (`created_at`, `updated_at`).
- `product.py` — `products` and `product_metrics`.
- `customer.py` — `customers` and `conversations`.
- `order.py` — `orders`.
- `marketing.py` — `ad_campaigns` and `ad_results`.
- `content.py` — `content_posts`.
- `__init__.py` — Re-exports all models so importing `models` registers every table on `Base.metadata`.

### `/agents`
Reserved for future AI agent modules (for example: product research, pricing optimization, customer chat handling, ad optimization, and social content generation). Currently contains only `__init__.py`.

### `/services`
Contains business logic and manual data ingestion helpers (no Meesho scraping):
- `csv_importer.py` — Cleans, validates, calculates profit margins, and upserts manually exported Meesho product CSVs into `products` and `product_metrics`.
- `import_csv_cli.py` — Command-line runner for importing a local CSV export (`python -m services.import_csv_cli`).

Future integrations (WhatsApp Business, Instagram, Meta/Google Ads, Razorpay, Shiprocket, and LLM providers) will live here as well.

### `/dashboard`
Reserved for future dashboard routes, templates, and reporting views to monitor product performance, orders, conversations, campaigns, and content posts. Currently contains only `__init__.py`.

### `/tests`
Contains `pytest` tests verifying:
- `test_config.py` — Default settings and environment-variable loading for API keys.
- `test_database.py` — Creation of all 8 tables, SQLite foreign-key enforcement, legacy column migration, CRUD relationships, unique constraints, and cascade/restrict delete rules.
- `test_api.py` — FastAPI application startup lifespan and `/health` endpoint response.
- `test_csv_importer.py` — CSV cleaning/validation, margin calculation, upsert behavior, dry-run mode, `POST /products/import-csv`, and the CLI importer.

## Database Tables

| Table | Purpose | Key Relationships |
| --- | --- | --- |
| `products` | Resellable products sourced from Meesho (SKU, prices in INR, supplier, stock status). | Has many `product_metrics`, `orders`, `ad_campaigns`, `content_posts`. |
| `product_metrics` | Time-series snapshots of views, clicks, orders, revenue, profit, ratings, and return rate. | Belongs to `products` (`CASCADE` on delete). |
| `customers` | End customers across WhatsApp, Instagram, Facebook, or Meesho with Indian address fields. | Has many `conversations`, `orders`. |
| `conversations` | Individual inbound/outbound messages exchanged with customers. | Belongs to `customers` (`CASCADE` on delete). |
| `orders` | Reseller orders tracking quantity, INR pricing/margin, COD/prepaid mode, and fulfillment status. | Belongs to `customers` and `products` (`RESTRICT` on delete). |
| `ad_campaigns` | Paid campaigns on Meta, Google, Meesho, or YouTube with INR budgets and dates. | Optionally links to `products` (`SET NULL`); has many `ad_results`. |
| `ad_results` | Daily ad performance metrics (impressions, reach, clicks, conversions, spend, revenue, ROAS, CTR, CPC). Unique per `(campaign_id, report_date)`. | Belongs to `ad_campaigns` (`CASCADE` on delete). |
| `content_posts` | Organic social media posts/reels/shorts with scheduling and engagement metrics. | Optionally links to `products` (`SET NULL`). |

## Setup

1. Create and activate a virtual environment (Python 3.11+):
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   ```
2. Install dependencies:
   ```powershell
   pip install -r requirements.txt
   ```
3. Copy the environment template and fill in any API keys as integrations are added:
   ```powershell
   Copy-Item .env.example .env
   ```

## Running the App

```powershell
uvicorn main:app --reload
```

Verify it is running by visiting `http://127.0.0.1:8000/health`.

## Running Tests

```powershell
pytest
```

## Importing Meesho Products from CSV (Manual Export Only)

This project never scrapes Meesho. Export your product data manually as a UTF-8 CSV with these required columns (header names are case-insensitive and spaces/hyphens are normalized):

`name`, `category`, `supplier_price`, `my_selling_price`, `rating`, `review_count`, `image_url`, `return_policy`

Margin calculation (stored on `products` alongside `image_url` and `return_policy`):
- `margin_inr = my_selling_price - supplier_price`
- `margin_percent = (margin_inr / my_selling_price) * 100`

Existing products matching `(name, category)` case-insensitively are updated, and a `product_metrics` snapshot (`source="csv_import"`) is recorded whenever `rating` or `review_count` is present.

**Via CLI:**
```powershell
python -m services.import_csv_cli path\to\products.csv
python -m services.import_csv_cli path\to\products.csv --dry-run
```

**Via FastAPI upload endpoint:**
```powershell
curl -X POST "http://127.0.0.1:8000/products/import-csv" -F "file=@path\to\products.csv"
# Add ?dry_run=true to validate and preview margins without saving
```
