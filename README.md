# reseller-ai

Storefront **dropshipping** automation backend for India (Meesho first, adapter-based so other suppliers can be added later). You run your own storefront, customers order directly from you, and you fulfill orders on the supplier platform with the customer's shipping address and keep the margin.

Built with **FastAPI**, **SQLite via SQLAlchemy 2.0**, **Pydantic Settings**, **pytrends**, **XGBoost**, and the **Claude API**.

> **Safety & compliance:** No scraping of Meesho or other suppliers, no auto-joining Facebook groups, no cold spam, and no fake discounts/scarcity/reviews in generated copy.

## Project Structure

```text
reseller-ai/
├── .env.example          # Template listing all supported environment variables
├── .gitignore            # Excludes secrets, virtualenvs, caches, SQLite DBs, and local ML models
├── config.py             # Environment-driven config, API keys, and dropshipping unit-economics defaults
├── main.py               # FastAPI entrypoint with startup DB init/migrations and all API routes
├── pyproject.toml        # Project metadata and pytest configuration
├── requirements.txt      # Runtime and test dependencies
├── data/
│   ├── database.py       # SQLAlchemy engine, SQLite FK enforcement, and safe column migrations
│   └── indian_calendar.json  # Editable Indian festival & season calendar (2–4 week lead times)
├── models/               # SQLAlchemy 2.0 ORM definitions (23 tables)
├── discovery/            # Keyword generator, user-initiated intake, Chrome extension, Telegram alerts, CSV exports
├── pricing/              # Dropshipping pricing engine, ₹499-style rounding, bundles
├── orders/               # Manual supplier fulfillment tasks, copy packages, tracking, returns, true profit
├── storefront/           # Mobile-first HTML storefront, pincode/COD checks, Razorpay test mode, Meta Pixel
├── ads/                  # Meta Marketing API campaigns, retargeting/lookalikes, auto-pause & scaling (dry-run default)
├── analytics/            # Visitor segmentation, honest storefront responses, A/B tests & funnel report
├── agents/               # Daily orchestrator & weekly performance report (approval-gated)
├── services/
│   ├── suppliers/        # SupplierAdapter interface, CsvAdapter (Meesho), registry, and CLI
│   ├── relevance.py      # Indian calendar + daily-cached Google Trends (pytrends) scorer
│   ├── product_scoring.py # 11-feature dropshipping scorer (rule-based + XGBoost at 200+ orders)
│   ├── channel_planner.py # Thompson Sampling channel ranking & approvable weekly plans
│   └── content_generator.py # Claude API honest content generator (3 A/B variants, 4 languages)
├── dashboard/            # Streamlit control dashboard & shared snapshot data layer
└── tests/                # Automated pytest suite
```

## Module Overview

### `/discovery` (User-Initiated Discovery, Telegram Alerts & Exports)
- Zero bulk scraping or auto-ordering: candidates enter via `POST /discovery/candidates`, the single-page Chrome extension/bookmarklet in [discovery/extension/](discovery/extension/), or CSV upload through `SupplierAdapter`.
- `keywords.py` — Daily demand keywords & reasons from the Indian festival calendar + cached Google Trends by state (`discovery_keywords`).
- `service.py` — Scores candidates through `/pricing` and `product_scoring.py`, auto-rejects low profit / high return risk / rating below `DISCOVERY_MIN_RATING`, creates **draft-only** listings on Approve (nothing goes live until `POST /discovery/candidates/{id}/publish`), and feeds approve/reject/snooze decisions back into scoring.
- `telegram_client.py` — Daily top-5 candidate alerts & rising keyword-gap alerts with inline Approve/Reject/Snooze buttons (`TELEGRAM_ENABLED=false` and `DISCOVERY_DRY_RUN_DEFAULT=true`, daily cap `DISCOVERY_DAILY_ALERT_CAP=10`).
- `exporters.py` — Exports approved/draft listings as **Shopify** and **WooCommerce** product CSVs.

### `/agents` (Daily Orchestrator & Weekly Report)
- `orchestrator.py` — Runs the daily workflow: refresh category relevance → check supplier price and stock changes → recalculate recommended prices (without touching live prices) → score products → pick top 5 to list/promote → draft 3 honest A/B content variants (skipped cleanly if `ANTHROPIC_API_KEY` is unset) → propose a weekly channel plan (`pending_approval`) and dry-run Meta ad drafts (`pending_approval`) → pause for manual approval. Logs every run and resolution to `ai_decision_log`.
- `weekly_report.py` — Summarizes revenue, true profit after returns & ads, return/RTO rate, ad spend, cost per purchase, best/worst products, supplier price alerts, funnel drop-off, visitor segments, and plain-English **what worked / what failed / what to do next**.
- **Safety guarantee:** Nothing spends money or modifies live `Listing.listed_price_inr` automatically; live price updates require explicit approval via `resolve_price_alert` (or the dashboard Approvals tab).

### `/dashboard` (Streamlit Control Center)
- `data.py` — Pure-Python `get_dashboard_snapshot(db, days=30)` aggregator shared by the Streamlit app and `GET /dashboard/snapshot`.
- `app.py` — Interactive Streamlit UI (`streamlit run dashboard/app.py`) with tabs for **Overview & Products** (KPIs, best/worst products), **Funnel & Segments**, **Approvals & Alerts** (supplier price alerts + channel plans + dry-run ads + content drafts), **Orchestrator & Weekly Report**, and filterable **AI Decision Log**.

### `/config.py`
Centralized `Settings` class built with `pydantic-settings`. Reads database URL, API keys (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `MEESHO_API_KEY`, `META_ACCESS_TOKEN`, `INSTAGRAM_ACCESS_TOKEN`, `GOOGLE_ADS_DEVELOPER_TOKEN`, `RAZORPAY_*`, `SHIPROCKET_*`), and dropshipping defaults (`DROPSHIP_PAYMENT_FEE_PCT`, `DROPSHIP_DEFAULT_AD_COST_INR`, `DROPSHIP_REVERSE_SHIPPING_INR`, `DROPSHIP_PRICE_ALERT_THRESHOLD_PCT`).

### `/pricing`
Unit-economics pricing engine connected to both `CsvAdapter` price-rise alerts and `product_scoring.py`:
- Models supplier price, shipping to customer, payment gateway fee (`DROPSHIP_PAYMENT_FEE_PCT=2.0`), COD handling (`DROPSHIP_COD_HANDLING_COST_INR=30.0`), category return/RTO rate, ad cost (`DROPSHIP_DEFAULT_AD_COST_INR=60.0`), reverse shipping (`DROPSHIP_REVERSE_SHIPPING_INR=90.0`), and manual competitor price range.
- Snaps prices to Indian psychological points (`₹x49` / `₹x99` under `₹2,000`, `₹x99` above), suggests honest 2-pack and 3-pack bundles, and sets `recommend_listing=false` whenever expected profit is below `DROPSHIP_MIN_EXPECTED_PROFIT_INR=50.0`.
- When a supplier price changes on a listed product (`Listing.status == "listed"`), `CsvAdapter` flags the listing and attaches the recalculated price and expected profit to the `PriceChangeAlert`.

### `/analytics` (Visitor Segmentation, Honest Responses, A/B Tests & Funnel)
- Segments anonymous `session_id` visitors using `behavior_events`, `ad_results`, and `orders` into: `price_sensitive`, `quality_worried`, `gift_occasion_buyer`, `impulse_buyer`, and `just_browsing` (exposes no PII).
- Matches each segment to an honest storefront response: `return_policy_block`, `real_review_highlights` (falls back to `return_policy_block` when 0 verified reviews exist), `prepaid_discount`, `delivery_date_promise`, or `cart_reminder_email` (opted-in only).
- Blocks fake urgency, fake scarcity, fake reviews, and pressure tactics via automated compliance validation.
- Runs sticky 50/50 A/B experiments (`response_ab_tests`, `response_ab_assignments`) with conversion lift %, two-proportion z-score & p-value, automatically learning the winning response per segment.
- Builds an end-to-end **funnel report** (`ad_impressions → ad_clicks → storefront_views → add_to_cart → checkout_started → orders_placed → orders_delivered`) with drop-off count, drop-off %, and biggest leak.
- Logs decisions in `ai_decision_log`.

### `/ads` (Meta Marketing API Automation — Dry-Run ON by Default)
- Creates **traffic** and **sales** campaigns pointing to `/storefront`, attaching **3 creatives per product** from `content_generator` variants (or product-fact fallbacks if none generated yet).
- Start budget defaults to `₹250/day` (`₹200–₹300/day`); budgets above `ADS_DAILY_BUDGET_CAP_INR` (`₹500`) require manual approval (`pending_approval`).
- Calculates cost per purchase and profit per order using `/pricing` and `/orders` true-profit logic (before ad cost = break-even CPA).
- **Auto-pauses** when `spend >= ADS_MIN_SPEND_BEFORE_PAUSE_INR` (`₹300`) and `CPP > profit_per_order` (or 0 purchases).
- **Scales winners** by at most **`+20%/day`** (`ADS_MAX_DAILY_BUDGET_INCREASE_PCT`), pausing for approval if the new budget exceeds the daily cap.
- Builds **cart-abandoner retargeting** and **1% buyer lookalike** audiences from `behavior_events`.
- Writes results to `ad_campaigns` & `ad_results`, feeds `meta_ads` outcomes straight into `channel_results` (Thompson Sampling), and logs every decision in `ai_decision_log`.

### `/storefront` (Mobile-First Storefront + Razorpay Test Mode)
- Server-rendered mobile-first pages: `/storefront` (product listing), `/storefront/products/{product_id}` (PDP), `/storefront/cart`, `/storefront/checkout`, `/storefront/order-confirmed`.
- Shows honest delivery time, return policy, verified reviews only, and Indian e-commerce seller disclosures (legal name, address, email, phone, optional GSTIN) on every page.
- Live **pincode serviceability check** (blocks unserviceable pincodes, marks remote prefixes prepaid-only, and enforces `STOREFRONT_COD_LIMIT_INR=2000.0`).
- **Razorpay test mode** for prepaid orders (`STOREFRONT_RAZORPAY_TEST_MODE=true`; refuses live keys) with HMAC-SHA256 signature verification.
- Captures `view`, `time_on_page`, `add_to_cart`, `checkout_started`, `abandoned`, and `purchase` events into `behavior_events`, with **Meta Pixel** hooks (`META_PIXEL_ID`).
- Checkout flows directly into `/orders`, creating manual supplier-order tasks with copy-ready packages.

### `/orders` (Manual Supplier Fulfillment — No Automated Purchases)
- Creating a storefront customer order creates an `order_items` row, a `supplier_orders` task (`pending_placement`), an initial `shipments` row, and a copy-ready fulfillment package (`product_link`, `variant_size`, `quantity`, customer name, phone, full address, pincode, formatted `copy_text`).
- Pre-placement check re-reads latest supplier price and stock via `SupplierAdapter` and warns if stock is out/low, margin dropped, or margin turned negative.
- After placing the order manually on Meesho/supplier site, record the supplier order ID and tracking number, track shipment status (`pending`, `in_transit`, `out_for_delivery`, `delivered`, `rto`, `failed`), and log returns/RTOs with reason, refund amount, and who bears the loss (`seller`, `supplier`, `courier`, `customer`, `shared`).
- Computes **true profit per order**: `customer_payment - supplier_cost - payment_fee - cod_handling - ad_cost - seller_return_loss`.

### `/services/suppliers` (Adapter Pattern — No Scraping)
Replaces the standalone CSV importer with a pluggable supplier adapter architecture:
- `base.py` — `SupplierAdapter` abstract interface with `import_products`, `check_price`, and `check_stock`.
- `csv_adapter.py` — `CsvAdapter` for manually exported Meesho CSVs (`name`, `category`, `supplier_price`, `my_selling_price`, `rating`, `review_count`, `image_url`, `return_policy`, plus optional `supplier_sku`, `stock_status`, `estimated_delivery_days`). Records every snapshot in `supplier_price_history` and triggers `PriceChangeAlert` + `ai_decision_log` entries whenever a product with an active storefront `Listing` changes supplier price beyond the threshold.
- `registry.py` — adapter registry (`get_supplier_adapter("meesho")`, `register_supplier_adapter(...)`) so new supplier platforms plug in cleanly.
- `import_cli.py` — CLI importer (`python -m services.suppliers.import_cli path\to\products.csv --supplier meesho`).

### `/services/relevance.py`
Scores each category (`season_score` and `trend_score` `0–100`) using:
- Editable [indian_calendar.json](data/indian_calendar.json) covering **Diwali**, **Eid**, **Onam** (`IN-KL`), **Pongal** (`IN-TN`), **Wedding Season**, **Monsoon**, **School Reopening**, and **New Year** (`14–28` day demand lead times).
- State-level Google Trends data (`pytrends`, default `IN,IN-KL`) cached daily in `trend_cache` with stale fallback on rate limits (`429`).

### `/services/product_scoring.py`
Ranks active products into **"products to promote this week"** with `prob_sale`, `prob_return`, return-risk penalty, and human-readable reasons across **11 dropshipping features**:
`margin_percent`, `expected_profit_inr` (after payment fees, ad cost, and expected return loss), `rating`, `review_count`, `season_score`, `trend_score`, `price_band`, `supplier_price_stability` (from `supplier_price_history`), `estimated_delivery_days`, `competition_proxy`, and `category_return_rate` (Bayesian-smoothed from own orders).
- Uses explainable weighted rule-based scoring below **200 labeled orders** (`delivered`/`sold`/`returned`/`rto`), then trains and serves native XGBoost models (`data/models/`).

### `/services/channel_planner.py`
Uses Beta-Bernoulli Thompson Sampling on past clicks, chats, and orders (`channel_results`) to rank 5 channels:
- `instagram_reels` (Instagram Reels)
- `storefront_direct` (Storefront direct & SEO)
- `facebook_groups` (Facebook groups — manual posting guidance only)
- `youtube_shorts` (YouTube Shorts)
- `meta_ads` (Meta ads)

Suggests Indian audience segments (`age_range`, `gender`, `interests`, `states`, `languages`) and saves weekly plans in `channel_plans` with `status="pending_approval"` for manual review. Never auto-joins groups or spams.

### `/services/content_generator.py`
Uses the Claude API to generate **3 honest A/B testing variants (`A`, `B`, `C`)** per product in **English**, **Malayalam**, **Hindi**, or **Tamil**. Each variant contains:
- `storefront_caption` (concise storefront product blurb)
- `instagram_caption` and `instagram_hashtags`
- `reel_script` (`15–30` seconds with timed scenes, hook, and CTA)
- `ad_headline` and `ad_body`

Enforces honesty & disclosure rules (no fake discounts, fake stock counts, or made-up reviews; must include actual price, delivery info, and return policy) and automatically tracks the winning variant in `content_posts`.

## Database Tables (23)

| Table | Purpose |
| --- | --- |
| `products` | Supplier catalog products (INR cost/selling price, margin, return policy, stock status, estimated delivery days). |
| `product_metrics` | Time-series snapshots of views, clicks, orders, revenue, profit, ratings, and review counts. |
| `suppliers` | Supplier platforms integrated via `SupplierAdapter` (e.g. Meesho). |
| `listings` | Products listed on your own storefront with price-alert flags and supplier mapping. |
| `supplier_price_history` | Historical supplier price, stock status, and delivery-day snapshots with change % and alert flags. |
| `customers` | Storefront customers and Indian shipping address details. |
| `orders` | Customer orders placed on your storefront. |
| `order_items` | Line items within storefront orders linking products and listings. |
| `supplier_orders` | Fulfillment orders you place on supplier platforms with the customer's shipping address. |
| `shipments` | Carrier, tracking number, ETA, and delivery/RTO status per order. |
| `returns` | Customer returns, RTOs, and damaged-item claims with refund and reverse-shipping costs. |
| `behavior_events` | Storefront shopper funnel events (`product_view`, `add_to_cart`, `checkout_start`, `purchase`). |
| `ai_decision_log` | Audit log for AI scores, recommendations, generated content, and price-change alerts. |
| `ad_campaigns` | Paid advertising campaigns (Meta, Google, YouTube, etc.). |
| `ad_results` | Daily ad metrics (impressions, reach, clicks, conversions, spend, revenue, ROAS, CTR, CPC). |
| `content_posts` | Generated A/B content variants, response metrics, `response_score`, and `is_winner`. |
| `trend_cache` | Daily cached Google Trends scores per `(category_key, geo, timeframe, cache_date)`. |
| `channel_results` | Logged clicks, chats, and orders per channel/category for Thompson Sampling. |
| `channel_plans` | Approvable weekly channel promotion plans (`pending_approval`, `approved`, `rejected`). |
| `response_ab_tests` | Storefront honest-response A/B experiment definitions per visitor segment. |
| `response_ab_assignments` | Sticky visitor assignments & conversion outcomes for response A/B tests. |
| `discovery_keywords` | Daily generated demand keywords with season/trend reasons & candidate gap flags. |
| `discovery_candidates` | User-initiated candidate queue (`new`, `scored`, `alerted`, `approved`, `rejected`, `listed`) & owner feedback. |

## Setup & Usage

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env

# Run API server
uvicorn main:app --reload

# Run Streamlit dashboard
streamlit run dashboard/app.py

# Import Meesho CSV via supplier adapter CLI
python -m services.suppliers.import_cli path\to\products.csv --supplier meesho

# Run full test suite
pytest
```

## Key API Endpoints

- **System:** `GET /health`
- **Suppliers:** `GET /suppliers`, `POST /suppliers/{supplier_code}/import-csv`, `POST /products/import-csv` (Meesho shortcut), `GET /suppliers/{supplier_code}/products/{product_id}/price`, `GET /suppliers/{supplier_code}/products/{product_id}/stock`
- **Pricing:** `POST /pricing/calculate`, `GET /pricing/products/{product_id}`
- **Storefront:** `GET /storefront`, `GET /storefront/products/{product_id}`, `GET /storefront/cart`, `GET /storefront/checkout`, `GET /storefront/api/products`, `GET /storefront/api/pincode/{pincode}`, `POST /storefront/api/events`, `POST /storefront/api/payments/razorpay/order`, `POST /storefront/api/checkout`
- **Ads:** `GET /ads/campaigns`, `POST /ads/campaigns`, `POST /ads/campaigns/{campaign_id}/approve`, `POST /ads/campaigns/{campaign_id}/results`, `POST /ads/campaigns/{campaign_id}/optimize`, `POST /ads/audiences/retargeting`, `POST /ads/audiences/lookalike`, `GET /ads/decisions`
- **Analytics:** `GET /analytics/segments`, `GET /analytics/segments/{session_id}`, `GET /analytics/funnel`, `POST /analytics/ab-tests`, `GET /analytics/ab-tests`, `GET /analytics/ab-tests/{experiment_id}`, `POST /analytics/ab-tests/{experiment_id}/assign`, `POST /analytics/ab-tests/{experiment_id}/convert`, `GET /analytics/decisions`
- **Orders:** `POST /orders`, `GET /orders`, `GET /orders/{order_id}`, `GET /orders/{order_id}/pre-check`, `POST /orders/{order_id}/place-supplier-order`, `PATCH /orders/{order_id}/shipment`, `POST /orders/{order_id}/returns`, `GET /orders/{order_id}/profit`
- **Relevance:** `GET /relevance/calendar`, `GET /relevance`, `POST /relevance/refresh`
- **Scoring:** `GET /scoring/status`, `POST /scoring/train`, `GET /recommendations/weekly`
- **Channels:** `POST /channels/results`, `GET /channels/results`, `GET /channels/recommend/{product_id}`, `POST /channels/plans/weekly`, `GET /channels/plans`, `GET /channels/plans/{plan_id}`, `POST /channels/plans/{plan_id}/approve`, `POST /channels/plans/{plan_id}/reject`
- **Discovery:** `POST /discovery/keywords/generate`, `GET /discovery/keywords`, `POST /discovery/candidates`, `POST /discovery/candidates/import-csv`, `GET /discovery/candidates`, `POST /discovery/candidates/{id}/score`, `POST /discovery/candidates/score-all`, `POST /discovery/alerts/send`, `POST /discovery/candidates/{id}/decision`, `POST /discovery/candidates/{id}/publish`, `POST /discovery/telegram/webhook`, `GET /discovery/export/shopify.csv`, `GET /discovery/export/woocommerce.csv`, `GET /discovery/learning/stats`, `GET /discovery/extension/bookmarklet`
- **Agents & Dashboard:** `POST /agents/daily-run`, `GET /agents/weekly-report`, `GET /agents/approvals`, `POST /agents/price-alerts/{listing_id}/resolve`, `GET /dashboard/snapshot`
- **Content:** `POST /content/generate`, `GET /content/variants`, `POST /content/variants/{post_id}/metrics`, `GET /content/ab-tests/{ab_group_id}`
