"""FastAPI application entrypoint for reseller-ai."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from typing import Literal

from fastapi import Depends, FastAPI, File, HTTPException, Query, UploadFile, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from config import get_settings
from data.database import get_db, init_db
from services.csv_importer import (
    CSVFormatError,
    ImportResult,
    import_products_csv_bytes,
)
from services.product_scoring import (
    ScoringStatusResponse,
    TrainingResult,
    WeeklyRecommendationsResponse,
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

settings = get_settings()
MAX_CSV_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB


class UploadImportResponse(ImportResult):
    """Response model for the product CSV upload endpoint."""

    filename: str


class RelevanceRefreshRequest(BaseModel):
    """Optional filters for refreshing daily category relevance scores."""

    categories: list[str] | None = None
    states: list[str] | None = None
    force_refresh: bool = False


class ScoringTrainRequest(BaseModel):
    """Optional parameters for triggering XGBoost model training."""

    states: list[str] | None = None


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Initialize database schema on application startup."""
    init_db()
    yield


def create_app() -> FastAPI:
    """Create and configure the FastAPI application instance."""
    application = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        description="Foundation API for automating a Meesho reselling business in India.",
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

    @application.post(
        "/products/import-csv",
        response_model=UploadImportResponse,
        tags=["products"],
    )
    async def import_products_csv(
        file: UploadFile = File(..., description="Manually exported Meesho CSV file"),
        dry_run: bool = Query(
            default=False,
            description="Validate rows and compute margins without saving to the database.",
        ),
        db: Session = Depends(get_db),
    ) -> UploadImportResponse:
        """Import manually exported Meesho product data from an uploaded CSV."""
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
            result = import_products_csv_bytes(db, content, dry_run=dry_run)
        except CSVFormatError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

        return UploadImportResponse(filename=filename, **result.model_dump())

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

    return application


app = create_app()
