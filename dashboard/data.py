"""Shared pure-Python data layer powering the Streamlit dashboard and API snapshot."""

from __future__ import annotations

from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from agents.orchestrator import PendingApprovalsQueue, get_pending_approvals
from agents.weekly_report import WeeklyReport, generate_weekly_report
from models.dropshipping import AIDecisionLog


class DecisionLogEntry(BaseModel):
    """Serializable view of one ``ai_decision_log`` audit row."""

    id: int
    module: str
    decision_type: str
    entity_type: str | None = None
    entity_id: int | None = None
    model_name: str | None = None
    summary: str
    confidence: float | None = None
    created_at: str = ""


class DashboardSnapshot(BaseModel):
    """Complete read-only snapshot consumed by the Streamlit UI and REST API."""

    window_days: int
    report: WeeklyReport
    approvals: PendingApprovalsQueue
    decision_log: list[DecisionLogEntry] = Field(default_factory=list)


def get_dashboard_snapshot(
    db: Session,
    *,
    days: int = 30,
    decision_limit: int = 100,
    decision_module: str | None = None,
) -> DashboardSnapshot:
    """Aggregate KPIs, products, funnel, segments, alerts, approvals, and AI logs."""
    report = generate_weekly_report(db, days=days, log_decision=False)
    approvals = get_pending_approvals(db)

    stmt = select(AIDecisionLog).order_by(desc(AIDecisionLog.id)).limit(decision_limit)
    if decision_module:
        stmt = (
            select(AIDecisionLog)
            .where(AIDecisionLog.module == decision_module)
            .order_by(desc(AIDecisionLog.id))
            .limit(decision_limit)
        )
    logs = db.execute(stmt).scalars().all()
    decision_entries = [
        DecisionLogEntry(
            id=row.id,
            module=row.module,
            decision_type=row.decision_type,
            entity_type=row.entity_type,
            entity_id=row.entity_id,
            model_name=row.model_name,
            summary=row.summary,
            confidence=row.confidence,
            created_at=row.created_at.isoformat() if row.created_at else "",
        )
        for row in logs
    ]

    return DashboardSnapshot(
        window_days=days,
        report=report,
        approvals=approvals,
        decision_log=decision_entries,
    )
