"""FastAPI router for Meta Ads campaign management and optimization."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ads.meta_client import MetaAPIError
from ads.service import (
    AdResultRead,
    AudienceSegmentBuildResponse,
    CampaignRead,
    CreateCampaignRequest,
    OptimizationDecision,
    RecordAdResultRequest,
    approve_ad_campaign,
    build_lookalike_campaign,
    build_retargeting_campaign,
    create_meta_campaign,
    list_campaigns,
    list_decision_logs,
    optimize_campaign,
    record_ad_result,
)
from data.database import get_db

router = APIRouter(prefix="/ads", tags=["ads"])


class AudienceBuildRequest(BaseModel):
    product_id: int
    lookback_days: int = Field(default=14, ge=1, le=180)
    daily_budget_inr: float | None = Field(default=None, gt=0.0)
    country: str = "IN"
    ratio: float = Field(default=0.01, gt=0.0, le=0.20)
    dry_run: bool | None = None


@router.get("/campaigns", response_model=list[CampaignRead])
def api_list_campaigns(
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
) -> list[CampaignRead]:
    return list_campaigns(db, limit=limit)


@router.post(
    "/campaigns",
    response_model=CampaignRead,
    status_code=status.HTTP_201_CREATED,
)
def api_create_campaign(
    payload: CreateCampaignRequest,
    db: Session = Depends(get_db),
) -> CampaignRead:
    try:
        return create_meta_campaign(db, payload)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except MetaAPIError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.post("/campaigns/{campaign_id}/approve", response_model=CampaignRead)
def api_approve_campaign(
    campaign_id: int,
    dry_run: bool | None = Query(default=None),
    db: Session = Depends(get_db),
) -> CampaignRead:
    try:
        return approve_ad_campaign(db, campaign_id, dry_run=dry_run)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except MetaAPIError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.post("/campaigns/{campaign_id}/results", response_model=AdResultRead)
def api_record_ad_result(
    campaign_id: int,
    payload: RecordAdResultRequest,
    db: Session = Depends(get_db),
) -> AdResultRead:
    try:
        return record_ad_result(db, campaign_id, payload)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/campaigns/{campaign_id}/optimize", response_model=OptimizationDecision)
def api_optimize_campaign(
    campaign_id: int,
    dry_run: bool | None = Query(default=None),
    db: Session = Depends(get_db),
) -> OptimizationDecision:
    try:
        return optimize_campaign(db, campaign_id, dry_run=dry_run)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except MetaAPIError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.post("/audiences/retargeting", response_model=AudienceSegmentBuildResponse)
def api_create_retargeting(
    payload: AudienceBuildRequest,
    db: Session = Depends(get_db),
) -> AudienceSegmentBuildResponse:
    try:
        return build_retargeting_campaign(
            db,
            payload.product_id,
            lookback_days=payload.lookback_days,
            daily_budget_inr=payload.daily_budget_inr,
            dry_run=payload.dry_run,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except MetaAPIError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.post("/audiences/lookalike", response_model=AudienceSegmentBuildResponse)
def api_create_lookalike(
    payload: AudienceBuildRequest,
    db: Session = Depends(get_db),
) -> AudienceSegmentBuildResponse:
    try:
        return build_lookalike_campaign(
            db,
            payload.product_id,
            country=payload.country,
            ratio=payload.ratio,
            daily_budget_inr=payload.daily_budget_inr,
            dry_run=payload.dry_run,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except MetaAPIError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.get("/decisions")
def api_list_ad_decisions(
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    return list_decision_logs(db, module="ads", limit=limit)
