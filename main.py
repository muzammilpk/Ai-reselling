"""FastAPI application entrypoint for reseller-ai (storefront dropshipping model)."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from typing import Literal

from fastapi import Depends, FastAPI, File, HTTPException, Query, UploadFile, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ads.router import router as ads_router
from agents import (
    DailyRunResult,
    PendingApprovalsQueue,
    PriceAlertResolutionResult,
    WeeklyReport,
    generate_weekly_report,
    get_pending_approvals,
    resolve_price_alert,
    run_daily_cycle,
)
from analytics.router import router as analytics_router
from config import get_settings
from dashboard import DashboardSnapshot, get_dashboard_snapshot
from data.database import get_db, init_db
from discovery.router import router as discovery_router
from models.product import Product
from orders import (
    CreateCustomerOrderRequest,
    MarkSupplierOrderPlacedRequest,
    OrderWorkflowResponse,
    PrePlacementCheckResult,
    RecordReturnRequest,
    ShipmentUpdateRequest,
    TrueProfitBreakdown,
    compute_true_order_profit,
    create_customer_order,
    get_order_detail,
    list_orders,
    mark_supplier_order_placed,
    pre_placement_check,
    record_order_return,
    update_shipment_status,
)
from pricing.engine import (
    PricingInput,
    PricingRecommendation,
    calculate_recommended_price,
)
from services.channel_planner import (
    ChannelResultCreate,
    ChannelResultRead,
    PlanStatus,
    ProductChannelPlan,
    WeeklyChannelPlanPayload,
    generate_weekly_channel_plan,
    get_channel_plan,
    list_channel_plans,
    list_channel_results,
    log_channel_result,
    recommend_channels_for_product,
    review_channel_plan,
)
from services.content_generator import (
    ABTestSummaryResponse,
    ContentGenerationError,
    GenerateContentResponse,
    StoredVariantRead,
    VariantMetricsUpdate,
    generate_product_content_variants,
    get_ab_test_summary,
    list_content_variants,
    log_variant_metrics,
)
from services.product_scoring import (
    ScoringStatusResponse,
    TrainingResult,
    WeeklyRecommendationsResponse,
    _ad_cpa_by_product,
    _smoothed_return_rate,
    get_category_return_stats,
    get_scoring_status,
    recommend_weekly_products,
    train_xgboost_models,
)
from services.relevance import (
    CategoryRelevanceResult,
    IndianCalendar,
    load_calendar,
    score_categories_batch,
    score_category_relevance,
)
from services.suppliers import (
    PriceCheckResult,
    StockCheckResult,
    SupplierFormatError,
    SupplierImportResult,
    get_supplier_adapter,
    list_supplier_adapters,
)
from storefront.router import router as storefront_router

settings = get_settings()
MAX_CSV_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB


class UploadImportResponse(SupplierImportResult):
    """Response model for supplier CSV upload endpoints."""

    filename: str


class RelevanceRefreshRequest(BaseModel):
    """Optional filters for refreshing daily category relevance scores."""

    categories: list[str] | None = None
    states: list[str] | None = None
    force_refresh: bool = False


class ScoringTrainRequest(BaseModel):
    """Optional parameters for triggering XGBoost model training."""

    states: list[str] | None = None


class WeeklyChannelPlanRequest(BaseModel):
    """Parameters for generating an approvable weekly channel promotion plan."""

    product_ids: list[int] | None = None
    limit: int = 5
    states: list[str] | None = None
    week_start: date | None = None
    seed: int | None = None


class PlanReviewRequest(BaseModel):
    """Manual approval or rejection notes for a weekly channel plan."""

    approval_notes: str | None = None


class ContentGenerateRequest(BaseModel):
    """Request body for generating 3 honest A/B variants via Claude API."""

    product_id: int
    language: str = "english"
    delivery_info: str | None = None
    return_policy: str | None = None


class DailyOrchestratorRequest(BaseModel):
    """Parameters for triggering a safe dry-run daily orchestrator cycle."""

    states: list[str] | None = None
    top_n: int = 5
    language: str = "english"


class ResolvePriceAlertRequest(BaseModel):
    """Explicit owner decision on a supplier price-change alert."""

    approve_new_price: bool = False
    new_price_inr: float | None = None


async def _handle_supplier_csv_upload(
    *,
    supplier_code: str,
    file: UploadFile,
    dry_run: bool,
    db: Session,
) -> UploadImportResponse:
    try:
        adapter = get_supplier_adapter(supplier_code)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc

    filename = file.filename or ""
    if not filename.lower().endswith(".csv"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only .csv files are supported.",
        )

    content = await file.read(MAX_CSV_UPLOAD_BYTES + 1)
    if len(content) > MAX_CSV_UPLOAD_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="CSV file exceeds the 10 MB upload limit.",
        )
    if not content:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded CSV file is empty.",
        )

    try:
        result = adapter.import_products(db, content, dry_run=dry_run)
    except SupplierFormatError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    return UploadImportResponse(filename=filename, **result.model_dump())


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Initialize database schema on application startup."""
    init_db()
    yield


def create_app() -> FastAPI:
    """Create and configure the FastAPI application instance."""
    application = FastAPI(
        title=settings.app_name,
        version="0.2.0",
        description="Storefront dropshipping automation API (Meesho first, adapter-based).",
        lifespan=lifespan,
    )

    @application.get("/health", tags=["system"])
    def health_check() -> dict[str, str]:
        """Return basic service health metadata."""
        return {
            "status": "ok",
            "app": settings.app_name,
            "environment": settings.app_env,
        }

    # --- Supplier adapters & price/stock checks ---

    @application.get("/suppliers", tags=["suppliers"])
    def get_suppliers() -> list[dict[str, str]]:
        """List registered supplier platform adapters."""
        return list_supplier_adapters()

    @application.post(
        "/suppliers/{supplier_code}/import-csv",
        response_model=UploadImportResponse,
        tags=["suppliers"],
    )
    async def import_supplier_csv(
        supplier_code: str,
        file: UploadFile = File(..., description="Manually exported supplier CSV file"),
        dry_run: bool = Query(
            default=False,
            description="Validate rows and compute margins without saving to the database.",
        ),
        db: Session = Depends(get_db),
    ) -> UploadImportResponse:
        """Import products via a registered supplier adapter (CSV export, no scraping)."""
        return await _handle_supplier_csv_upload(
            supplier_code=supplier_code,
            file=file,
            dry_run=dry_run,
            db=db,
        )

    @application.post(
        "/products/import-csv",
        response_model=UploadImportResponse,
        tags=["suppliers"],
    )
    async def import_meesho_csv_shortcut(
        file: UploadFile = File(..., description="Manually exported Meesho CSV file"),
        dry_run: bool = Query(
            default=False,
            description="Validate rows and compute margins without saving to the database.",
        ),
        db: Session = Depends(get_db),
    ) -> UploadImportResponse:
        """Import Meesho products via the default Meesho CsvAdapter."""
        return await _handle_supplier_csv_upload(
            supplier_code="meesho",
            file=file,
            dry_run=dry_run,
            db=db,
        )

    @application.get(
        "/suppliers/{supplier_code}/products/{product_id}/price",
        response_model=PriceCheckResult,
        tags=["suppliers"],
    )
    def check_supplier_price(
        supplier_code: str,
        product_id: int,
        db: Session = Depends(get_db),
    ) -> PriceCheckResult:
        """Return latest supplier price snapshot and alert status for a product."""
        try:
            adapter = get_supplier_adapter(supplier_code)
            return adapter.check_price(db, product_id)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from exc
        except LookupError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from exc

    @application.get(
        "/suppliers/{supplier_code}/products/{product_id}/stock",
        response_model=StockCheckResult,
        tags=["suppliers"],
    )
    def check_supplier_stock(
        supplier_code: str,
        product_id: int,
        db: Session = Depends(get_db),
    ) -> StockCheckResult:
        """Return latest supplier stock status and delivery estimate for a product."""
        try:
            adapter = get_supplier_adapter(supplier_code)
            return adapter.check_stock(db, product_id)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from exc
        except LookupError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from exc

    # --- Pricing engine ---

    @application.post(
        "/pricing/calculate",
        response_model=PricingRecommendation,
        tags=["pricing"],
    )
    def calculate_pricing(payload: PricingInput) -> PricingRecommendation:
        """Compute recommended psychological price, expected profit, listing rule, and bundles."""
        try:
            return calculate_recommended_price(payload)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

    @application.get(
        "/pricing/products/{product_id}",
        response_model=PricingRecommendation,
        tags=["pricing"],
    )
    def price_catalog_product(
        product_id: int,
        competitor_min_inr: float | None = Query(default=None, gt=0.0),
        competitor_max_inr: float | None = Query(default=None, gt=0.0),
        shipping_cost_inr: float | None = Query(default=None, ge=0.0),
        payment_gateway_fee_pct: float | None = Query(default=None, ge=0.0, lt=50.0),
        cod_handling_cost_inr: float | None = Query(default=None, ge=0.0),
        expected_ad_cost_inr: float | None = Query(default=None, ge=0.0),
        db: Session = Depends(get_db),
    ) -> PricingRecommendation:
        """Price a catalog product using its DB cost, category return rate, and ad CPA."""
        product = db.get(Product, product_id)
        if product is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Product {product_id} not found.",
            )
        cat_stats = get_category_return_stats(db)
        cat_key = (product.category or "").strip().lower()
        returns_cnt, total_cnt = cat_stats.get(cat_key, (0, 0))
        return_rate = _smoothed_return_rate(returns_cnt, total_cnt)
        cpa_map = _ad_cpa_by_product(db)

        shipping = (
            shipping_cost_inr
            if shipping_cost_inr is not None
            else (
                float(product.shipping_cost_inr)
                if product.shipping_cost_inr and float(product.shipping_cost_inr) > 0
                else None
            )
        )
        ad_cost = (
            expected_ad_cost_inr
            if expected_ad_cost_inr is not None
            else cpa_map.get(product.id)
        )

        try:
            return calculate_recommended_price(
                PricingInput(
                    supplier_price_inr=float(product.cost_price_inr),
                    shipping_cost_inr=shipping,
                    payment_gateway_fee_pct=payment_gateway_fee_pct,
                    cod_handling_cost_inr=cod_handling_cost_inr,
                    expected_return_rate=return_rate,
                    expected_ad_cost_inr=ad_cost,
                    competitor_min_inr=competitor_min_inr,
                    competitor_max_inr=competitor_max_inr,
                )
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

    # --- Relevance scoring ---

    @application.get(
        "/relevance/calendar",
        response_model=IndianCalendar,
        tags=["relevance"],
    )
    def get_relevance_calendar() -> IndianCalendar:
        """Return the editable Indian festival and season calendar."""
        try:
            return load_calendar()
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=str(exc),
            ) from exc

    @application.get(
        "/relevance",
        response_model=list[CategoryRelevanceResult],
        tags=["relevance"],
    )
    def get_category_relevance(
        category: str | None = Query(
            default=None,
            description="Single product category to score. Omit to score all catalog categories.",
        ),
        states: str | None = Query(
            default=None,
            description="Comma-separated Indian regions/states (e.g. 'IN,IN-KL,Tamil Nadu').",
        ),
        force_refresh: bool = Query(
            default=False,
            description="Bypass today's Google Trends cache and re-fetch live data.",
        ),
        db: Session = Depends(get_db),
    ) -> list[CategoryRelevanceResult]:
        """Score seasonal and Google Trends relevance (0-100) per category."""
        try:
            if category is not None:
                return [
                    score_category_relevance(
                        db,
                        category,
                        states=states,
                        force_refresh=force_refresh,
                    )
                ]
            return score_categories_batch(
                db,
                states=states,
                force_refresh=force_refresh,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

    @application.post(
        "/relevance/refresh",
        response_model=list[CategoryRelevanceResult],
        tags=["relevance"],
    )
    def refresh_category_relevance(
        payload: RelevanceRefreshRequest | None = None,
        db: Session = Depends(get_db),
    ) -> list[CategoryRelevanceResult]:
        """Run a daily relevance refresh for catalog or specified categories."""
        req = payload or RelevanceRefreshRequest()
        try:
            return score_categories_batch(
                db,
                categories=req.categories,
                states=req.states,
                force_refresh=req.force_refresh,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

    # --- Product scoring & weekly recommendations ---

    @application.get(
        "/scoring/status",
        response_model=ScoringStatusResponse,
        tags=["scoring"],
    )
    def scoring_status(
        db: Session = Depends(get_db),
    ) -> ScoringStatusResponse:
        """Report active scoring mode, labeled order readiness, and model metrics."""
        return get_scoring_status(db)

    @application.post(
        "/scoring/train",
        response_model=TrainingResult,
        tags=["scoring"],
    )
    def train_scoring_model(
        payload: ScoringTrainRequest | None = None,
        db: Session = Depends(get_db),
    ) -> TrainingResult:
        """Train XGBoost sale/return models once at least 200 labeled orders exist."""
        req = payload or ScoringTrainRequest()
        try:
            return train_xgboost_models(db, states=req.states)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

    @application.get(
        "/recommendations/weekly",
        response_model=WeeklyRecommendationsResponse,
        tags=["scoring"],
    )
    def weekly_recommendations(
        limit: int = Query(default=10, ge=1, le=100),
        states: str | None = Query(
            default=None,
            description="Comma-separated Indian regions/states (e.g. 'IN,IN-KL').",
        ),
        mode: Literal["auto", "rule_based", "xgboost"] = Query(
            default="auto",
            description="Use 'auto' (XGBoost once trained & >=200 orders), 'rule_based', or 'xgboost'.",
        ),
        min_score: float = Query(default=0.0, ge=0.0, le=100.0),
        db: Session = Depends(get_db),
    ) -> WeeklyRecommendationsResponse:
        """Return ranked list of products to promote this week with explanations."""
        try:
            return recommend_weekly_products(
                db,
                limit=limit,
                states=states,
                mode=mode,
                min_score=min_score,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

    # --- Channel planning (Thompson sampling) ---

    @application.post(
        "/channels/results",
        response_model=ChannelResultRead,
        status_code=status.HTTP_201_CREATED,
        tags=["channels"],
    )
    def create_channel_result(
        payload: ChannelResultCreate,
        db: Session = Depends(get_db),
    ) -> ChannelResultRead:
        """Log clicks, chats, and orders for a channel so Thompson Sampling learns."""
        try:
            return log_channel_result(db, payload)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

    @application.get(
        "/channels/results",
        response_model=list[ChannelResultRead],
        tags=["channels"],
    )
    def get_channel_results(
        channel: str | None = Query(default=None),
        category: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=500),
        db: Session = Depends(get_db),
    ) -> list[ChannelResultRead]:
        """List logged promotion outcomes per channel."""
        try:
            return list_channel_results(
                db, channel=channel, category=category, limit=limit
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

    @application.get(
        "/channels/recommend/{product_id}",
        response_model=ProductChannelPlan,
        tags=["channels"],
    )
    def recommend_product_channels(
        product_id: int,
        states: str | None = Query(
            default=None,
            description="Comma-separated Indian regions/states (e.g. 'IN-KL,IN-TN').",
        ),
        seed: int | None = Query(default=None),
        db: Session = Depends(get_db),
    ) -> ProductChannelPlan:
        """Rank the 5 promotion channels and suggest audience segments for a product."""
        try:
            return recommend_channels_for_product(
                db, product_id, states=states, seed=seed
            )
        except LookupError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

    @application.post(
        "/channels/plans/weekly",
        response_model=WeeklyChannelPlanPayload,
        status_code=status.HTTP_201_CREATED,
        tags=["channels"],
    )
    def create_weekly_channel_plan(
        payload: WeeklyChannelPlanRequest | None = None,
        db: Session = Depends(get_db),
    ) -> WeeklyChannelPlanPayload:
        """Generate a weekly channel plan saved in pending_approval status."""
        req = payload or WeeklyChannelPlanRequest()
        try:
            return generate_weekly_channel_plan(
                db,
                product_ids=req.product_ids,
                limit=req.limit,
                states=req.states,
                week_start=req.week_start,
                seed=req.seed,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

    @application.get(
        "/channels/plans",
        response_model=list[WeeklyChannelPlanPayload],
        tags=["channels"],
    )
    def get_all_channel_plans(
        status_filter: PlanStatus | None = Query(default=None, alias="status"),
        limit: int = Query(default=20, ge=1, le=100),
        db: Session = Depends(get_db),
    ) -> list[WeeklyChannelPlanPayload]:
        """List saved weekly channel plans."""
        return list_channel_plans(db, status_filter=status_filter, limit=limit)

    @application.get(
        "/channels/plans/{plan_id}",
        response_model=WeeklyChannelPlanPayload,
        tags=["channels"],
    )
    def get_single_channel_plan(
        plan_id: int,
        db: Session = Depends(get_db),
    ) -> WeeklyChannelPlanPayload:
        """Retrieve a specific weekly channel plan."""
        try:
            return get_channel_plan(db, plan_id)
        except LookupError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from exc

    @application.post(
        "/channels/plans/{plan_id}/approve",
        response_model=WeeklyChannelPlanPayload,
        tags=["channels"],
    )
    def approve_channel_plan(
        plan_id: int,
        payload: PlanReviewRequest | None = None,
        db: Session = Depends(get_db),
    ) -> WeeklyChannelPlanPayload:
        """Manually approve a weekly channel plan."""
        try:
            return review_channel_plan(
                db,
                plan_id,
                decision="approved",
                approval_notes=payload.approval_notes if payload else None,
            )
        except LookupError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from exc

    @application.post(
        "/channels/plans/{plan_id}/reject",
        response_model=WeeklyChannelPlanPayload,
        tags=["channels"],
    )
    def reject_channel_plan(
        plan_id: int,
        payload: PlanReviewRequest | None = None,
        db: Session = Depends(get_db),
    ) -> WeeklyChannelPlanPayload:
        """Manually reject a weekly channel plan."""
        try:
            return review_channel_plan(
                db,
                plan_id,
                decision="rejected",
                approval_notes=payload.approval_notes if payload else None,
            )
        except LookupError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from exc

    # --- Content generator & A/B testing ---

    @application.post(
        "/content/generate",
        response_model=GenerateContentResponse,
        status_code=status.HTTP_201_CREATED,
        tags=["content"],
    )
    def generate_content(
        payload: ContentGenerateRequest,
        db: Session = Depends(get_db),
    ) -> GenerateContentResponse:
        """Generate 3 A/B content variants (A, B, C) for a product using Claude API."""
        try:
            return generate_product_content_variants(
                db,
                payload.product_id,
                language=payload.language,
                delivery_info=payload.delivery_info,
                return_policy=payload.return_policy,
            )
        except LookupError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
        except ContentGenerationError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=str(exc),
            ) from exc

    @application.get(
        "/content/variants",
        response_model=list[StoredVariantRead],
        tags=["content"],
    )
    def get_content_variants(
        product_id: int | None = Query(default=None),
        language: str | None = Query(default=None),
        ab_group_id: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
        db: Session = Depends(get_db),
    ) -> list[StoredVariantRead]:
        """List saved A/B content variants with optional filters."""
        try:
            return list_content_variants(
                db,
                product_id=product_id,
                language=language,
                ab_group_id=ab_group_id,
                limit=limit,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

    @application.post(
        "/content/variants/{post_id}/metrics",
        response_model=ABTestSummaryResponse,
        tags=["content"],
    )
    def update_variant_metrics(
        post_id: int,
        payload: VariantMetricsUpdate,
        db: Session = Depends(get_db),
    ) -> ABTestSummaryResponse:
        """Log engagement/conversion response for a variant and update A/B winner."""
        try:
            return log_variant_metrics(db, post_id, payload)
        except LookupError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from exc

    @application.get(
        "/content/ab-tests/{ab_group_id}",
        response_model=ABTestSummaryResponse,
        tags=["content"],
    )
    def get_ab_test(
        ab_group_id: str,
        db: Session = Depends(get_db),
    ) -> ABTestSummaryResponse:
        """Retrieve all variants in an A/B test group ranked by response score."""
        try:
            return get_ab_test_summary(db, ab_group_id)
        except LookupError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from exc

    # --- Manual dropshipping order management ---

    @application.post(
        "/orders",
        response_model=OrderWorkflowResponse,
        status_code=status.HTTP_201_CREATED,
        tags=["orders"],
    )
    def create_order(
        payload: CreateCustomerOrderRequest,
        db: Session = Depends(get_db),
    ) -> OrderWorkflowResponse:
        """Create a storefront order and generate a manual supplier-order task."""
        try:
            return create_customer_order(db, payload)
        except LookupError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

    @application.get(
        "/orders",
        response_model=list[OrderWorkflowResponse],
        tags=["orders"],
    )
    def get_all_orders(
        status_filter: str | None = Query(default=None, alias="status"),
        limit: int = Query(default=50, ge=1, le=200),
        db: Session = Depends(get_db),
    ) -> list[OrderWorkflowResponse]:
        """List storefront orders with copy packages, tracking, returns, and true profit."""
        return list_orders(db, status_filter=status_filter, limit=limit)

    @application.get(
        "/orders/{order_id}",
        response_model=OrderWorkflowResponse,
        tags=["orders"],
    )
    def get_order(
        order_id: int,
        db: Session = Depends(get_db),
    ) -> OrderWorkflowResponse:
        """Retrieve complete fulfillment details and true profit for an order."""
        try:
            return get_order_detail(db, order_id)
        except LookupError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from exc

    @application.get(
        "/orders/{order_id}/pre-check",
        response_model=PrePlacementCheckResult,
        tags=["orders"],
    )
    def order_pre_placement_check(
        order_id: int,
        db: Session = Depends(get_db),
    ) -> PrePlacementCheckResult:
        """Re-check latest supplier price & stock before manual placement."""
        try:
            return pre_placement_check(db, order_id, log_warning=True)
        except LookupError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from exc

    @application.post(
        "/orders/{order_id}/place-supplier-order",
        response_model=OrderWorkflowResponse,
        tags=["orders"],
    )
    def record_manual_supplier_order(
        order_id: int,
        payload: MarkSupplierOrderPlacedRequest,
        db: Session = Depends(get_db),
    ) -> OrderWorkflowResponse:
        """Record supplier order ID & tracking after placing the order manually."""
        try:
            return mark_supplier_order_placed(db, order_id, payload)
        except LookupError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from exc

    @application.patch(
        "/orders/{order_id}/shipment",
        response_model=OrderWorkflowResponse,
        tags=["orders"],
    )
    def update_order_shipment(
        order_id: int,
        payload: ShipmentUpdateRequest,
        db: Session = Depends(get_db),
    ) -> OrderWorkflowResponse:
        """Update shipment status, carrier, tracking number, and ETA."""
        try:
            return update_shipment_status(db, order_id, payload)
        except LookupError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from exc

    @application.post(
        "/orders/{order_id}/returns",
        response_model=OrderWorkflowResponse,
        tags=["orders"],
    )
    def create_order_return(
        order_id: int,
        payload: RecordReturnRequest,
        db: Session = Depends(get_db),
    ) -> OrderWorkflowResponse:
        """Record a return/RTO with reason, refund amount, and who bears the loss."""
        try:
            return record_order_return(db, order_id, payload)
        except LookupError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from exc

    @application.get(
        "/orders/{order_id}/profit",
        response_model=TrueProfitBreakdown,
        tags=["orders"],
    )
    def get_order_true_profit(
        order_id: int,
        db: Session = Depends(get_db),
    ) -> TrueProfitBreakdown:
        """Compute true profit per order after supplier cost, fees, ad cost, and return loss."""
        try:
            return compute_true_order_profit(db, order_id)
        except LookupError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from exc

    # --- Daily orchestrator, weekly report, approvals & dashboard snapshot ---

    @application.post(
        "/agents/daily-run",
        response_model=DailyRunResult,
        tags=["agents"],
    )
    def trigger_daily_orchestrator(
        payload: DailyOrchestratorRequest | None = None,
        db: Session = Depends(get_db),
    ) -> DailyRunResult:
        """Run the daily pipeline in dry-run mode and stop for manual approval."""
        req = payload or DailyOrchestratorRequest()
        try:
            return run_daily_cycle(
                db,
                states=req.states,
                top_n=req.top_n,
                language=req.language,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

    @application.get(
        "/agents/weekly-report",
        response_model=WeeklyReport,
        tags=["agents"],
    )
    def get_weekly_report(
        days: int = Query(default=7, ge=1, le=365),
        log_decision: bool = Query(default=False),
        db: Session = Depends(get_db),
    ) -> WeeklyReport:
        """Return the plain-English weekly report (what worked, failed, next steps)."""
        return generate_weekly_report(db, days=days, log_decision=log_decision)

    @application.get(
        "/agents/approvals",
        response_model=PendingApprovalsQueue,
        tags=["agents"],
    )
    def list_pending_approvals(
        db: Session = Depends(get_db),
    ) -> PendingApprovalsQueue:
        """List all channel plans, ad drafts, price alerts, and content awaiting approval."""
        return get_pending_approvals(db)

    @application.post(
        "/agents/price-alerts/{listing_id}/resolve",
        response_model=PriceAlertResolutionResult,
        tags=["agents"],
    )
    def resolve_listing_price_alert(
        listing_id: int,
        payload: ResolvePriceAlertRequest,
        db: Session = Depends(get_db),
    ) -> PriceAlertResolutionResult:
        """Explicitly approve a recalculated live price or dismiss a supplier price alert."""
        try:
            return resolve_price_alert(
                db,
                listing_id,
                approve_new_price=payload.approve_new_price,
                new_price_inr=payload.new_price_inr,
            )
        except LookupError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from exc

    @application.get(
        "/dashboard/snapshot",
        response_model=DashboardSnapshot,
        tags=["dashboard"],
    )
    def dashboard_snapshot(
        days: int = Query(default=30, ge=1, le=365),
        decision_limit: int = Query(default=100, ge=1, le=500),
        decision_module: str | None = Query(default=None),
        db: Session = Depends(get_db),
    ) -> DashboardSnapshot:
        """Return aggregated metrics, alerts, approvals, and AI decision logs."""
        return get_dashboard_snapshot(
            db,
            days=days,
            decision_limit=decision_limit,
            decision_module=decision_module,
        )

    application.include_router(storefront_router)
    application.include_router(ads_router)
    application.include_router(analytics_router)
    application.include_router(discovery_router)
    return application


app = create_app()
