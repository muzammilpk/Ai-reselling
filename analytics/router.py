"""FastAPI router for visitor segmentation, honest responses, A/B tests, and funnel reports."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from ads.service import list_decision_logs
from analytics.service import (
    AssignedResponseResult,
    AssignResponseRequest,
    ConvertABRequest,
    CreateResponseABTestRequest,
    FunnelReport,
    ResponseABTestEvaluation,
    SegmentSummaryReport,
    SessionClassification,
    assign_and_get_response,
    build_funnel_report,
    classify_single_session,
    create_response_ab_test,
    evaluate_ab_test,
    list_response_ab_tests,
    record_ab_conversion,
    segment_visitors,
)
from data.database import get_db

router = APIRouter(prefix="/analytics", tags=["analytics"])


@router.get("/segments", response_model=SegmentSummaryReport)
def api_segment_visitors(
    days: int = Query(default=30, ge=1, le=365),
    log_decisions: bool = Query(default=False),
    db: Session = Depends(get_db),
) -> SegmentSummaryReport:
    """Segment anonymous storefront visitors and recommend honest responses."""
    return segment_visitors(db, days=days, log_decisions=log_decisions)


@router.get("/segments/{session_id}", response_model=SessionClassification)
def api_classify_session(
    session_id: str,
    log_decision: bool = Query(default=True),
    db: Session = Depends(get_db),
) -> SessionClassification:
    """Classify one anonymous visitor session and return its honest response."""
    try:
        return classify_single_session(db, session_id, log_decision=log_decision)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/funnel", response_model=FunnelReport)
def api_funnel_report(
    days: int = Query(default=30, ge=1, le=365),
    channel: str | None = Query(default=None),
    db: Session = Depends(get_db),
) -> FunnelReport:
    """Return conversion funnel with drop-off count and % at every step."""
    return build_funnel_report(db, days=days, channel=channel)


@router.post(
    "/ab-tests",
    response_model=ResponseABTestEvaluation,
    status_code=status.HTTP_201_CREATED,
)
def api_create_ab_test(
    payload: CreateResponseABTestRequest,
    db: Session = Depends(get_db),
) -> ResponseABTestEvaluation:
    """Create a storefront response A/B test for a visitor segment."""
    try:
        exp = create_response_ab_test(db, payload)
        return evaluate_ab_test(db, exp.id, log_decision=False)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/ab-tests", response_model=list[ResponseABTestEvaluation])
def api_list_ab_tests(db: Session = Depends(get_db)) -> list[ResponseABTestEvaluation]:
    return list_response_ab_tests(db)


@router.get("/ab-tests/{experiment_id}", response_model=ResponseABTestEvaluation)
def api_evaluate_ab_test(
    experiment_id: int,
    log_decision: bool = Query(default=False),
    db: Session = Depends(get_db),
) -> ResponseABTestEvaluation:
    try:
        return evaluate_ab_test(db, experiment_id, log_decision=log_decision)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/ab-tests/{experiment_id}/assign", response_model=AssignedResponseResult)
def api_assign_ab_response(
    experiment_id: int,
    payload: AssignResponseRequest,
    db: Session = Depends(get_db),
) -> AssignedResponseResult:
    try:
        return assign_and_get_response(db, experiment_id, payload)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/ab-tests/{experiment_id}/convert", response_model=ResponseABTestEvaluation)
def api_record_ab_conversion(
    experiment_id: int,
    payload: ConvertABRequest,
    db: Session = Depends(get_db),
) -> ResponseABTestEvaluation:
    try:
        return record_ab_conversion(db, experiment_id, payload)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/decisions")
def api_list_analytics_decisions(
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    return list_decision_logs(db, module="analytics", limit=limit)
