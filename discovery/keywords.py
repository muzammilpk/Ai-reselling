"""Daily demand keyword generator driven by the Indian calendar and Google Trends."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import date

from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from config import get_settings
from models.discovery import DiscoveryCandidate, DiscoveryKeyword
from models.dropshipping import AIDecisionLog
from models.product import Product
from services.relevance import (
    IndianCalendar,
    TrendFetcher,
    load_calendar,
    parse_states,
    score_category_relevance,
)

_STATE_LABELS: dict[str, str] = {
    "IN": "India",
    "IN-KL": "Kerala",
    "IN-TN": "Tamil Nadu",
    "IN-KA": "Karnataka",
    "IN-MH": "Maharashtra",
    "IN-DL": "Delhi",
    "IN-GJ": "Gujarat",
    "IN-WB": "West Bengal",
    "IN-AP": "Andhra Pradesh",
    "IN-TS": "Telangana",
    "IN-UP": "Uttar Pradesh",
    "IN-RJ": "Rajasthan",
    "IN-PB": "Punjab",
    "IN-HR": "Haryana",
    "IN-BR": "Bihar",
    "IN-MP": "Madhya Pradesh",
    "IN-OR": "Odisha",
    "IN-AS": "Assam",
}

_FALLBACK_CATEGORIES: tuple[str, ...] = (
    "sarees",
    "kurtis",
    "women ethnic",
    "jewellery",
    "home decor",
    "kitchenware",
    "footwear",
    "gifts",
)


class DiscoveryKeywordRead(BaseModel):
    id: int
    keyword: str
    category: str
    state: str
    event_id: str | None = None
    event_name: str | None = None
    days_until_event: int | None = None
    season_score: float
    trend_score: float | None = None
    trend_direction: str
    demand_score: float
    reason: str
    search_tip: str
    has_matching_candidates: bool
    alert_sent: bool
    generated_for_date: date


class KeywordGenerationResponse(BaseModel):
    generated_for_date: date
    states: list[str]
    total_keywords: int
    rising_without_candidates: int
    keywords: list[DiscoveryKeywordRead] = Field(default_factory=list)


def _state_label(geo: str) -> str:
    return _STATE_LABELS.get(geo.upper(), geo)


def _serialize_keyword(row: DiscoveryKeyword) -> DiscoveryKeywordRead:
    return DiscoveryKeywordRead(
        id=row.id,
        keyword=row.keyword,
        category=row.category,
        state=row.state,
        event_id=row.event_id,
        event_name=row.event_name,
        days_until_event=row.days_until_event,
        season_score=row.season_score,
        trend_score=row.trend_score,
        trend_direction=row.trend_direction,
        demand_score=row.demand_score,
        reason=row.reason,
        search_tip=row.search_tip,
        has_matching_candidates=row.has_matching_candidates,
        alert_sent=row.alert_sent,
        generated_for_date=row.generated_for_date,
    )


def _existing_categories(db: Session) -> set[str]:
    cand_cats = db.execute(
        select(DiscoveryCandidate.category).where(
            DiscoveryCandidate.status.notin_(("rejected",))
        )
    ).scalars().all()
    prod_cats = db.execute(
        select(Product.category).where(Product.is_active == True)  # noqa: E712
    ).scalars().all()
    result: set[str] = set()
    for cat in (*cand_cats, *prod_cats):
        if cat:
            result.add(cat.strip().lower())
    return result


def _category_matches(category: str, existing: set[str]) -> bool:
    key = category.strip().lower()
    if key in existing:
        return True
    return any(key in ex or ex in key for ex in existing)


def _pick_candidate_categories(
    calendar: IndianCalendar,
    *,
    as_of: date,
    max_categories: int = 12,
) -> list[str]:
    """Gather high-weight categories from upcoming/active calendar events."""
    seen: dict[str, float] = {}
    for ev in calendar.events:
        # Consider events active or starting within 60 days.
        in_window = False
        for occ in ev.occurrences:
            days_until = (occ.start - as_of).days
            if occ.start <= as_of <= occ.end or (0 <= days_until <= 60):
                in_window = True
                break
        if not in_window:
            continue
        for cat, weight in ev.category_weights.items():
            if cat == "default":
                continue
            key = cat.strip().lower()
            seen[key] = max(seen.get(key, 0.0), float(weight))

    if not seen:
        return list(_FALLBACK_CATEGORIES[:max_categories])
    ranked = sorted(seen.items(), key=lambda kv: (-kv[1], kv[0]))
    return [cat for cat, _ in ranked[:max_categories]]


def generate_discovery_keywords(
    db: Session,
    *,
    states: str | Sequence[str] | None = None,
    categories: Sequence[str] | None = None,
    as_of: date | None = None,
    calendar: IndianCalendar | None = None,
    trend_fetcher: TrendFetcher | None = None,
    max_keywords: int = 15,
) -> KeywordGenerationResponse:
    """Generate and store daily demand keywords with human-readable reasons."""
    settings = get_settings()
    target_date = as_of or date.today()
    active_calendar = calendar or load_calendar()
    resolved_states = parse_states(states or settings.discovery_default_states)
    target_cats = (
        [c.strip().lower() for c in categories if c.strip()]
        if categories
        else _pick_candidate_categories(active_calendar, as_of=target_date, max_categories=10)
    )
    existing_cats = _existing_categories(db)
    candidates_out: list[DiscoveryKeyword] = []

    for cat in target_cats:
        rel = score_category_relevance(
            db,
            cat,
            states=resolved_states,
            as_of=target_date,
            calendar=active_calendar,
            trend_fetcher=trend_fetcher,
        )
        for st_res in rel.by_state:
            # Prefer high-weight regional/upcoming festival lead-windows over broad seasons.
            top_event = (
                sorted(
                    st_res.active_events,
                    key=lambda ev: (
                        ev.region_multiplier > 1.0,
                        ev.phase == "lead_window",
                        ev.contribution,
                    ),
                    reverse=True,
                )[0]
                if st_res.active_events
                else None
            )
            trend_val = st_res.trend_score
            trend_component = trend_val if trend_val is not None else 50.0
            demand_score = round(0.55 * st_res.season_score + 0.45 * trend_component, 2)
            state_name = _state_label(st_res.geo)

            parts: list[str] = []
            event_id: str | None = None
            event_name: str | None = None
            days_until: int | None = None

            if top_event is not None:
                event_id = top_event.event_id
                event_name = top_event.event_name
                days_until = top_event.days_until_start
                if top_event.phase == "active":
                    parts.append(f"{event_name} is active now")
                elif days_until is not None and days_until > 0:
                    parts.append(f"{event_name} in {days_until} days")
                else:
                    parts.append(f"{event_name} upcoming")

            if trend_val is not None:
                parts.append(
                    f"{cat} demand {st_res.trend_direction} in {state_name} (trend {trend_val:.0f}/100)"
                )
            else:
                parts.append(f"seasonal {cat} interest in {state_name} (season {st_res.season_score:.0f}/100)")

            reason = ", ".join(parts)
            keyword = f"{event_name.lower()} {cat}" if event_name else f"trending {cat}"
            search_tip = (
                f"Search Meesho for '{keyword}' or '{cat}' (rating >= {settings.discovery_min_rating}, "
                "clear return policy, fast dispatch), then paste/clip promising items into Amina."
            )
            has_match = _category_matches(cat, existing_cats)

            # Upsert for (generated_for_date, keyword, state) to stay idempotent daily.
            row = db.execute(
                select(DiscoveryKeyword).where(
                    DiscoveryKeyword.generated_for_date == target_date,
                    DiscoveryKeyword.keyword == keyword,
                    DiscoveryKeyword.state == st_res.geo,
                )
            ).scalars().first()
            if row is None:
                row = DiscoveryKeyword(
                    keyword=keyword,
                    category=cat,
                    state=st_res.geo,
                    event_id=event_id,
                    event_name=event_name,
                    days_until_event=days_until,
                    season_score=st_res.season_score,
                    trend_score=trend_val,
                    trend_direction=st_res.trend_direction,
                    demand_score=demand_score,
                    reason=reason,
                    search_tip=search_tip,
                    has_matching_candidates=has_match,
                    generated_for_date=target_date,
                )
                db.add(row)
            else:
                row.event_id = event_id
                row.event_name = event_name
                row.days_until_event = days_until
                row.season_score = st_res.season_score
                row.trend_score = trend_val
                row.trend_direction = st_res.trend_direction
                row.demand_score = demand_score
                row.reason = reason
                row.search_tip = search_tip
                row.has_matching_candidates = has_match
            candidates_out.append(row)

    candidates_out.sort(key=lambda r: r.demand_score, reverse=True)
    kept = candidates_out[:max_keywords]
    db.flush()

    rising_gap = sum(
        1
        for k in kept
        if not k.has_matching_candidates
        and (
            (k.trend_score or 0.0) >= settings.discovery_rising_trend_threshold
            or k.trend_direction == "rising"
            or k.season_score >= 70.0
        )
    )
    db.add(
        AIDecisionLog(
            module="discovery",
            decision_type="generate_keywords",
            entity_type="discovery_keywords",
            entity_id=None,
            model_name="relevance_keyword_generator",
            summary=(
                f"Generated {len(kept)} demand keyword(s) for {target_date} across "
                f"{', '.join(resolved_states)}; {rising_gap} rising gap(s) with no matching candidates."
            ),
            output_json=json.dumps(
                [{"keyword": k.keyword, "state": k.state, "demand_score": k.demand_score} for k in kept]
            ),
        )
    )
    db.commit()
    return KeywordGenerationResponse(
        generated_for_date=target_date,
        states=resolved_states,
        total_keywords=len(kept),
        rising_without_candidates=rising_gap,
        keywords=[_serialize_keyword(k) for k in kept],
    )


def list_discovery_keywords(
    db: Session,
    *,
    generated_for_date: date | None = None,
    only_gaps: bool = False,
    limit: int = 50,
) -> list[DiscoveryKeywordRead]:
    """Return saved discovery keywords ordered by newest date and highest demand."""
    stmt = select(DiscoveryKeyword)
    if generated_for_date is not None:
        stmt = stmt.where(DiscoveryKeyword.generated_for_date == generated_for_date)
    if only_gaps:
        stmt = stmt.where(DiscoveryKeyword.has_matching_candidates == False)  # noqa: E712
    stmt = stmt.order_by(
        desc(DiscoveryKeyword.generated_for_date),
        desc(DiscoveryKeyword.demand_score),
    ).limit(limit)
    rows = db.execute(stmt).scalars().all()
    return [_serialize_keyword(r) for r in rows]
