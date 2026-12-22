# reseller-ai

Foundation project for automating a Meesho reselling business in India. Built with **FastAPI**, **SQLite via SQLAlchemy 2.0**, and **Pydantic Settings**.

> **Current status:** Foundation, manual Meesho CSV product importer, category relevance scorer (editable Indian calendar JSON + daily-cached Google Trends via `pytrends`), product scoring/weekly promotion recommender (weighted rule-based + XGBoost at 200+ orders), and Thompson Sampling channel planner with audience segments and manual-approval weekly plans. No scraping, auto-joining, or spam is performed.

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
Handles database connectivity, lifecycle, and editable reference data:
- `database.py` creates the SQLAlchemy engine, enables SQLite foreign-key enforcement (`PRAGMA foreign_keys=ON`), creates missing parent directories for file-backed SQLite databases, and provides `SessionLocal`, `get_db()` (FastAPI dependency), and `init_db()`.
- `indian_calendar.json` stores the editable Indian festival and season calendar (Diwali, Eid, Onam, Pongal, Wedding Season, Monsoon, School Reopening, New Year) with 2–4 week demand lead times and category relevance weights.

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
- `relevance.py` — Scores product categories (`season_score` and `trend_score` from `0` to `100`) using `data/indian_calendar.json` and state-level Google Trends data (`pytrends`) cached daily in `trend_cache`.
- `product_scoring.py` — Ranks products to promote this week with `prob_sale`, `prob_return`, return-risk penalty, and human-readable reasons. Uses weighted rule-based scoring until 200+ labeled orders (`delivered`/`sold`/`returned`/`rto`) exist, then trains and serves native XGBoost models.
- `channel_planner.py` — Ranks 5 promotion channels (`instagram_reels`, `whatsapp_status_broadcast`, `facebook_groups`, `youtube_shorts`, `meta_ads`) using Beta-Bernoulli Thompson Sampling on past clicks/chats/orders, suggests Indian audience segments, and saves approvable weekly channel plans (never auto-joins groups or spams).

Future integrations (WhatsApp Business, Instagram, Meta/Google Ads, Razorpay, Shiprocket, and LLM providers) will live here as well.

### `/dashboard`
Reserved for future dashboard routes, templates, and reporting views to monitor product performance, orders, conversations, campaigns, and content posts. Currently contains only `__init__.py`.

### `/tests`
Contains `pytest` tests verifying:
- `test_config.py` — Default settings and environment-variable loading for API keys.
- `test_database.py` — Creation of all 8 tables, SQLite foreign-key enforcement, legacy column migration, CRUD relationships, unique constraints, and cascade/restrict delete rules.
- `test_api.py` — FastAPI application startup lifespan and `/health` endpoint response.
- `test_csv_importer.py` — CSV cleaning/validation, margin calculation, upsert behavior, dry-run mode, `POST /products/import-csv`, and the CLI importer.
- `test_relevance.py` — Indian calendar loading, 2–4 week lead-window ramps, state-level Onam/Pongal weighting, daily `trend_cache` hits, stale fallback on rate limits, and `/relevance` endpoints.
- `test_product_scoring.py` — Feature engineering, return-risk penalty, rule-based score breakdown, XGBoost 200-order gate, real training/prediction on synthetic order history, and `/scoring/*` + `/recommendations/weekly` endpoints.
- `test_channel_planner.py` — Channel alias normalization, audience segment suggestions, Thompson Sampling shift toward winning channels, anti-spam manual approval workflow, and `/channels/*` endpoints.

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
| `trend_cache` | Daily cached Google Trends scores per `(category_key, geo, timeframe, cache_date)` to avoid rate limits. | Standalone cache table. |
| `channel_results` | Logged promotion outcomes (`posts_count`, `clicks`, `chats`, `orders`, spend/revenue) per channel & category for Thompson Sampling. | Optionally links to `products` (`SET NULL`). |
| `channel_plans` | Saved weekly channel plans (`pending_approval`, `approved`, `rejected`) with audience segments and manual-only safety notes. | Standalone plan table. |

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

## Category Relevance Scoring (Indian Calendar + Google Trends)

Scores each product category with `season_score` (`0–100`) and `trend_score` (`0–100`):
- **Calendar:** Edit [indian_calendar.json](data/indian_calendar.json) to adjust dates, `lead_time_days` (14–28 days before each event), regional codes (`IN`, `IN-KL`, `IN-TN`, etc.), or `category_weights`.
- **Google Trends:** Queries India (`IN`) and selected states (default `IN,IN-KL` for all-India and Kerala) via `pytrends`. Responses are cached once per day per `(category, geo, timeframe)` in `trend_cache`, with automatic fallback to the most recent cached score if rate-limited (`429`).

**API Endpoints:**
```powershell
# Inspect editable Indian festival/season calendar
curl "http://127.0.0.1:8000/relevance/calendar"

# Score a single category across India and Kerala
curl "http://127.0.0.1:8000/relevance?category=Sarees&states=IN,Kerala"

# Score all distinct categories currently in the products table
curl "http://127.0.0.1:8000/relevance"

# Trigger daily refresh (set force_refresh=true to bypass today's cache)
curl -X POST "http://127.0.0.1:8000/relevance/refresh" -H "Content-Type: application/json" -d "{\"states\": [\"IN\", \"IN-KL\", \"IN-TN\"], \"force_refresh\": false}"
```

## Product Scoring & Weekly Promotion Recommendations

Ranks active products into **"products to promote this week"** with `prob_sale`, `prob_return`, and an explanation (`reason` + full `score_breakdown`).

### Features (8)
| Feature | Source / Formula | Rule Weight |
| --- | --- | --- |
| `margin_percent` | Profit margin % of selling price (scaled to 60% target) | `+0.22` |
| `rating` | Latest `product_metrics.rating` (neutral `3.5` if missing) | `+0.16` |
| `review_count` | Log-scaled latest `product_metrics.reviews_count` | `+0.10` |
| `season_score` | Indian calendar relevance (`0–100`) | `+0.18` |
| `trend_score` | Cached Google Trends score (`0–100`, neutral `50` if unavailable) | `+0.14` |
| `price_band` | `budget` (<₹300), `sweet_spot` (₹300–699), `mid` (₹700–1299), `premium` (₹1300+) | `+0.08` |
| `competition_proxy` | `0.6 * catalog_density + 0.4 * log10(reviews+1)/4` | `-0.12` |
| `category_return_rate` | Bayesian-smoothed `(returned + rto) / total_labeled_orders` from your own `orders` history | `-0.30` |

### Promotion Score & Return-Risk Penalty
- `base_score = 100 * (0.60 * prob_sale + 0.40 * clamp(margin_percent / 60, 0, 1))`
- `return_penalty = 55 * prob_return`, plus an extra steep penalty up to `+15` when `prob_return >= 0.35` (`high_return_risk = true`)
- `promotion_score = clamp(base_score - return_penalty, 0, 100)`

### Rule-Based vs XGBoost Mode
- **Below 200 labeled orders** (`delivered`/`sold`/`returned`/`rto`): automatically uses `rule_based` mode.
- **At 200+ labeled orders** (with both sale and return/RTO outcomes): trains two native XGBoost binary classifiers (`sale_model.json`, `return_model.json`) using leave-one-out category return rates to prevent target leakage, saves them under `data/models/`, and switches `mode="auto"` to `xgboost`.

**API Endpoints:**
```powershell
# Check active scoring mode, order count, and XGBoost readiness
curl "http://127.0.0.1:8000/scoring/status"

# Train XGBoost once >= 200 labeled orders exist
curl -X POST "http://127.0.0.1:8000/scoring/train"

# Get ranked weekly recommendations with reasons & full score breakdown
curl "http://127.0.0.1:8000/recommendations/weekly?limit=10&states=IN,IN-KL"
```

## Channel Recommendations & Weekly Plan (Thompson Sampling)

Ranks 5 channels per product using category priors updated by real clicks, chats, and orders logged in `channel_results`:
- **Instagram Reels** (`instagram_reels`)
- **WhatsApp status and broadcast** (`whatsapp_status_broadcast`)
- **Facebook groups** (`facebook_groups`) — manual posting guidance only
- **YouTube Shorts** (`youtube_shorts`)
- **Meta ads** (`meta_ads`)

Every product also gets suggested Indian audience segments (`age_range`, `gender`, `interests`, `states`, `languages`, and pricing notes).

**Anti-spam safety:** Never auto-joins Facebook groups, auto-posts, or blasts cold WhatsApp contacts. Every generated weekly plan starts in `pending_approval` status until you explicitly approve or reject it.

**API Endpoints:**
```powershell
# Log observed outcomes so the Thompson Sampling bandit shifts effort to winners
curl -X POST "http://127.0.0.1:8000/channels/results" -H "Content-Type: application/json" -d "{\"category\": \"Sarees\", \"channel\": \"whatsapp_status_broadcast\", \"posts_count\": 1, \"clicks\": 35, \"chats\": 12, \"orders\": 4}"

# Rank channels & suggest audience segments for one product
curl "http://127.0.0.1:8000/channels/recommend/1?states=IN-KL,IN-TN"

# Generate a weekly channel plan (saved as pending_approval)
curl -X POST "http://127.0.0.1:8000/channels/plans/weekly" -H "Content-Type: application/json" -d "{\"limit\": 5, \"states\": [\"IN\", \"IN-KL\"]}"

# Approve or reject a saved plan
curl -X POST "http://127.0.0.1:8000/channels/plans/1/approve" -H "Content-Type: application/json" -d "{\"approval_notes\": \"Approved\"}"
```
