"""FastAPI router for user-initiated /discovery pipeline, Telegram webhook, and CSV exports."""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from data.database import get_db
from discovery.exporters import export_shopify_csv, export_woocommerce_csv
from discovery.keywords import (
    DiscoveryKeywordRead,
    KeywordGenerationResponse,
    generate_discovery_keywords,
    list_discovery_keywords,
)
from discovery.service import (
    CandidateCreateRequest,
    CandidateDecisionRequest,
    DailyAlertDispatchResult,
    DiscoveryCandidateRead,
    FeedbackLearningSummary,
    create_candidate,
    get_candidate,
    get_feedback_learning_summary,
    handle_candidate_decision,
    import_candidates_from_csv,
    list_candidates,
    publish_draft_listing,
    score_candidate,
    score_pending_candidates,
    send_daily_alerts,
)
from discovery.telegram_client import parse_callback_data
from services.suppliers import SupplierFormatError

router = APIRouter(prefix="/discovery", tags=["discovery"])
MAX_CSV_UPLOAD_BYTES = 10 * 1024 * 1024


class GenerateKeywordsRequest(BaseModel):
    states: list[str] | None = None
    categories: list[str] | None = None
    max_keywords: int = 15


class SendAlertsRequest(BaseModel):
    dry_run: bool | None = None


@router.post("/keywords/generate", response_model=KeywordGenerationResponse)
def api_generate_keywords(
    payload: GenerateKeywordsRequest | None = None,
    db: Session = Depends(get_db),
) -> KeywordGenerationResponse:
    req = payload or GenerateKeywordsRequest()
    try:
        return generate_discovery_keywords(
            db,
            states=req.states,
            categories=req.categories,
            max_keywords=req.max_keywords,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/keywords", response_model=list[DiscoveryKeywordRead])
def api_list_keywords(
    generated_for_date: date | None = Query(default=None),
    only_gaps: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
) -> list[DiscoveryKeywordRead]:
    return list_discovery_keywords(
        db,
        generated_for_date=generated_for_date,
        only_gaps=only_gaps,
        limit=limit,
    )


@router.post(
    "/candidates",
    response_model=DiscoveryCandidateRead,
    status_code=status.HTTP_201_CREATED,
)
def api_create_candidate(
    payload: CandidateCreateRequest,
    db: Session = Depends(get_db),
) -> DiscoveryCandidateRead:
    return create_candidate(db, payload)


@router.post("/candidates/import-csv")
async def api_import_candidates_csv(
    file: UploadFile = File(...),
    supplier_code: str = Query(default="meesho"),
    dry_run: bool = Query(default=False),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    filename = file.filename or ""
    if not filename.lower().endswith(".csv"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Only .csv files are supported.")
    content = await file.read(MAX_CSV_UPLOAD_BYTES + 1)
    if len(content) > MAX_CSV_UPLOAD_BYTES or not content:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="CSV file is empty or exceeds 10 MB.")
    try:
        return import_candidates_from_csv(db, content, supplier_code=supplier_code, dry_run=dry_run)
    except (ValueError, SupplierFormatError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/candidates", response_model=list[DiscoveryCandidateRead])
def api_list_candidates(
    status_filter: str | None = Query(default=None, alias="status"),
    category: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
) -> list[DiscoveryCandidateRead]:
    return list_candidates(db, status_filter=status_filter, category=category, limit=limit)


@router.get("/candidates/{candidate_id}", response_model=DiscoveryCandidateRead)
def api_get_candidate(
    candidate_id: int,
    db: Session = Depends(get_db),
) -> DiscoveryCandidateRead:
    try:
        return get_candidate(db, candidate_id)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/candidates/{candidate_id}/score", response_model=DiscoveryCandidateRead)
def api_score_candidate(
    candidate_id: int,
    db: Session = Depends(get_db),
) -> DiscoveryCandidateRead:
    try:
        return score_candidate(db, candidate_id)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/candidates/score-all", response_model=list[DiscoveryCandidateRead])
def api_score_all_candidates(db: Session = Depends(get_db)) -> list[DiscoveryCandidateRead]:
    return score_pending_candidates(db)


@router.post("/alerts/send", response_model=DailyAlertDispatchResult)
def api_send_daily_alerts(
    payload: SendAlertsRequest | None = None,
    db: Session = Depends(get_db),
) -> DailyAlertDispatchResult:
    req = payload or SendAlertsRequest()
    return send_daily_alerts(db, dry_run=req.dry_run)


@router.post("/candidates/{candidate_id}/decision", response_model=DiscoveryCandidateRead)
def api_candidate_decision(
    candidate_id: int,
    payload: CandidateDecisionRequest,
    db: Session = Depends(get_db),
) -> DiscoveryCandidateRead:
    try:
        return handle_candidate_decision(
            db,
            candidate_id,
            decision=payload.decision,
            reason=payload.reason,
            snooze_days=payload.snooze_days,
            language=payload.language,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/candidates/{candidate_id}/publish", response_model=DiscoveryCandidateRead)
def api_publish_candidate_listing(
    candidate_id: int,
    db: Session = Depends(get_db),
) -> DiscoveryCandidateRead:
    try:
        return publish_draft_listing(db, candidate_id)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/telegram/webhook")
def api_telegram_webhook(
    update: dict[str, Any],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Handle Telegram inline Approve/Reject/Snooze callback_query updates."""
    cb = update.get("callback_query")
    if not isinstance(cb, dict):
        return {"ok": True, "ignored": True}
    parsed = parse_callback_data(str(cb.get("data", "")))
    if parsed is None:
        return {"ok": True, "ignored": True}
    decision, candidate_id = parsed
    try:
        updated = handle_candidate_decision(
            db,
            candidate_id,
            decision=decision,  # type: ignore[arg-type]
            reason="telegram_inline_button",
        )
    except LookupError:
        return {"ok": False, "error": f"Candidate {candidate_id} not found"}
    return {"ok": True, "candidate_id": updated.id, "decision": decision, "status": updated.status}


@router.get("/export/shopify.csv", response_class=PlainTextResponse)
def api_export_shopify(
    include_listed: bool = Query(default=False),
    db: Session = Depends(get_db),
) -> PlainTextResponse:
    csv_text = export_shopify_csv(db, include_listed=include_listed)
    return PlainTextResponse(
        content=csv_text,
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="amina-shopify-products.csv"'},
    )


@router.get("/export/woocommerce.csv", response_class=PlainTextResponse)
def api_export_woocommerce(
    include_listed: bool = Query(default=False),
    db: Session = Depends(get_db),
) -> PlainTextResponse:
    csv_text = export_woocommerce_csv(db, include_listed=include_listed)
    return PlainTextResponse(
        content=csv_text,
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="amina-woocommerce-products.csv"'},
    )


@router.get("/learning/stats", response_model=FeedbackLearningSummary)
def api_learning_stats(db: Session = Depends(get_db)) -> FeedbackLearningSummary:
    return get_feedback_learning_summary(db)


@router.get("/extension/bookmarklet")
def api_get_bookmarklet() -> dict[str, str]:
    snippet = (
        "javascript:(function(){"
        "var q=function(s){var e=document.querySelector(s);return e?e.innerText.trim():'';};"
        "var img=document.querySelector('meta[property=\"og:image\"]');"
        "var p={meesho_url:location.href,"
        "name:q('h1')||document.title,"
        "supplier_price:parseFloat((document.body.innerText.match(/₹\\s*([0-9,]+)/)||['','0'])[1].replace(/,/g,''))||0,"
        "category:prompt('Category (e.g. sarees, kurtis):','kurtis')||'kurtis',"
        "sizes:prompt('Sizes (comma-separated, optional):','')||null,"
        "rating:parseFloat((document.body.innerText.match(/([1-5]\\.[0-9])\\s*★?/)||['',''])[1])||null,"
        "review_count:parseInt((document.body.innerText.match(/([0-9,]+)\\s*Reviews?/i)||['','0'])[1].replace(/,/g,''),10)||0,"
        "image_url:img?img.content:null,source:'extension'};"
        "fetch('http://127.0.0.1:8000/discovery/candidates',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(p)})"
        ".then(function(r){return r.json().then(function(d){alert(r.ok?'Saved candidate #'+d.id:'Error: '+JSON.stringify(d));});})"
        ".catch(function(e){alert('Failed: '+e);});"
        "})();"
    )
    return {
        "name": "Send to Amina Discovery",
        "bookmarklet": snippet,
        "instructions": "Create a browser bookmark with this value as the URL and click it on a single Meesho product page you are viewing.",
    }
