"""FastAPI application entrypoint for reseller-ai."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, File, HTTPException, Query, UploadFile, status
from sqlalchemy.orm import Session

from config import get_settings
from data.database import get_db, init_db
from services.csv_importer import (
    CSVFormatError,
    ImportResult,
    import_products_csv_bytes,
)

settings = get_settings()
MAX_CSV_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB


class UploadImportResponse(ImportResult):
    """Response model for the product CSV upload endpoint."""

    filename: str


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

    return application


app = create_app()
