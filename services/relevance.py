"""Category relevance scoring using an Indian calendar and cached Google Trends.

Outputs ``season_score`` (0-100) and ``trend_score`` (0-100) per product
category for all-India (``IN``) and selected Indian states such as Kerala
(``IN-KL``) or Tamil Nadu (``IN-TN``).

Google Trends responses are cached daily in the SQLite ``trend_cache`` table
to minimize API calls and gracefully avoid rate-limit failures.
"""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Callable, Sequence
from datetime import date, datetime, timezone
from functools import reduce
from operator import mul
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from config import get_settings
from models.product import Product
from models.relevance import TrendCache

_WHITESPACE_RE = re.compile(r"\s+")
_ISO_GEO_RE = re.compile(r"^IN(?:-[A-Z]{2})?$")

# Friendly Indian state/region names -> Google Trends ISO-3166-2 geo codes.
INDIAN_STATE_CODES: dict[str, str] = {
    "india": "IN",
    "all india": "IN",
    "in": "IN",
    "kerala": "IN-KL",
    "tamil nadu": "IN-TN",
    "karnataka": "IN-KA",
    "maharashtra": "IN-MH",
    "delhi": "IN-DL",
    "gujarat": "IN-GJ",
    "rajasthan": "IN-RJ",
    "uttar pradesh": "IN-UP",
    "west bengal": "IN-WB",
    "andhra pradesh": "IN-AP",
    "telangana": "IN-TS",
    "punjab": "IN-PB",
    "haryana": "IN-HR",
    "madhya pradesh": "IN-MP",
    "bihar": "IN-BR",
    "odisha": "IN-OR",
    "assam": "IN-AS",
    "goa": "IN-GA",
    "jharkhand": "IN-JH",
    "chhattisgarh": "IN-CT",
    "uttarakhand": "IN-UT",
    "himachal pradesh": "IN-HP",
    "jammu and kashmir": "IN-JK",
}

_last_live_fetch_monotonic: float = 0.0


class TrendFetchError(RuntimeError):
    """Raised when live Google Trends retrieval fails or returns no data."""


class CalendarOccurrence(BaseModel):
    """Inclusive start/end date range for a festival or season occurrence."""

    start: date
    end: date

    @model_validator(mode="after")
    def _validate_range(self) -> "CalendarOccurrence":
        if self.end < self.start:
            raise ValueError(
                f"Occurrence end ({self.end}) cannot precede start ({self.start})."
            )
        return self


class CalendarEvent(BaseModel):
    """Single editable festival or seasonal demand entry."""

    id: str
    name: str
    type: Literal["festival", "season"]
    lead_time_days: int = Field(ge=0, le=90)
    regions: list[str] = Field(default_factory=lambda: ["IN"])
    occurrences: list[CalendarOccurrence]
    category_weights: dict[str, float] = Field(default_factory=dict)

    @field_validator("regions")
    @classmethod
    def _normalize_regions(cls, regions: list[str]) -> list[str]:
        return [normalize_geo(r) for r in regions] or ["IN"]

    @field_validator("category_weights")
    @classmethod
    def _validate_weights(cls, weights: dict[str, float]) -> dict[str, float]:
        normalized: dict[str, float] = {}
        for key, value in weights.items():
            if not (0.0 <= value <= 1.0):
                raise ValueError(
                    f"Weight for {key!r} must be between 0.0 and 1.0 (got {value})."
                )
            normalized[_normalize_category(key)] = float(value)
        return normalized


class IndianCalendar(BaseModel):
    """Root schema for ``data/indian_calendar.json``."""

    schema_version: str = "1.0"
    description: str = ""
    events: list[CalendarEvent] = Field(default_factory=list)


class ActiveEventScore(BaseModel):
    """Contribution of a single festival/season to a category's season_score."""

    event_id: str
    event_name: str
    phase: Literal["lead_window", "active"]
    days_until_start: int
    region_multiplier: float
    category_weight: float
    contribution: float


class SeasonScoreDetail(BaseModel):
    """Detailed seasonal relevance calculation for one category and region."""

    geo: str
    as_of: date
    season_score: float
    active_events: list[ActiveEventScore] = Field(default_factory=list)


class TrendFetchResult(BaseModel):
    """Normalized output returned by a Google Trends fetcher."""

    score: float = Field(ge=0.0, le=100.0)
    direction: Literal["rising", "falling", "stable", "unknown"] = "unknown"


class TrendScoreDetail(BaseModel):
    """Trend score result including daily cache metadata."""

    geo: str
    timeframe: str
    cache_date: date
    trend_score: float | None = None
    trend_direction: Literal["rising", "falling", "stable", "unknown"] = "unknown"
    cache_hit: bool = False
    stale_fallback: bool = False
    error: str | None = None


class StateRelevanceResult(BaseModel):
    """Combined season and trend scores for one state/region."""

    geo: str
    season_score: float
    trend_score: float | None = None
    trend_direction: Literal["rising", "falling", "stable", "unknown"] = "unknown"
    cache_hit: bool = False
    stale_fallback: bool = False
    active_events: list[ActiveEventScore] = Field(default_factory=list)
    error: str | None = None


class CategoryRelevanceResult(BaseModel):
    """Aggregated relevance scores for a product category across requested states."""

    category: str
    as_of: date
    states: list[str]
    season_score: float
    trend_score: float | None = None
    by_state: list[StateRelevanceResult] = Field(default_factory=list)


TrendFetcher = Callable[[str, str, str], TrendFetchResult]


def _normalize_category(value: str) -> str:
    return _WHITESPACE_RE.sub(" ", value).strip().lower()


def normalize_geo(value: str) -> str:
    """Normalize an Indian state name or ISO code to Google Trends ``IN`` / ``IN-XX`` format."""
    cleaned = _WHITESPACE_RE.sub(" ", value).strip()
    if not cleaned:
        raise ValueError("State/region code cannot be empty.")

    lowered = cleaned.lower()
    if lowered in INDIAN_STATE_CODES:
        return INDIAN_STATE_CODES[lowered]

    upper = cleaned.upper()
    if _ISO_GEO_RE.fullmatch(upper):
        return upper

    raise ValueError(
        f"Unsupported Indian region/state code: {value!r}. "
        "Use 'IN', an ISO code like 'IN-KL', or a state name like 'Kerala'."
    )


def parse_states(raw_states: str | Sequence[str] | None) -> list[str]:
    """Parse and deduplicate a comma-separated string or list of Indian states."""
    if raw_states is None:
        settings = get_settings()
        items = [s for s in settings.trends_default_states.split(",") if s.strip()]
    elif isinstance(raw_states, str):
        items = [s for s in raw_states.split(",") if s.strip()]
    else:
        items = [s for s in raw_states if s.strip()]

    if not items:
        return ["IN"]

    normalized: list[str] = []
    for item in items:
        geo = normalize_geo(item)
        if geo not in normalized:
            normalized.append(geo)
    return normalized


def load_calendar(path: str | Path | None = None) -> IndianCalendar:
    """Load and validate the editable Indian festival and season calendar JSON."""
    if path is None:
        configured = Path(get_settings().calendar_json_path)
        if not configured.is_absolute() and not configured.exists():
            # Fallback relative to repository root (parent of services/).
            configured = Path(__file__).resolve().parent.parent / configured
        calendar_path = configured
    else:
        calendar_path = Path(path)

    if not calendar_path.is_file():
        raise FileNotFoundError(f"Calendar JSON file not found: {calendar_path}")

    raw_data = json.loads(calendar_path.read_text(encoding="utf-8"))
    return IndianCalendar.model_validate(raw_data)


def _match_category_weight(category_key: str, weights: dict[str, float]) -> float:
    """Return exact weight, best substring/keyword match weight, or default."""
    if category_key in weights:
        return weights[category_key]

    best_key = ""
    best_weight: float | None = None
    for key, weight in weights.items():
        if key == "default":
            continue
        if key in category_key or category_key in key:
            if len(key) > len(best_key):
                best_key = key
                best_weight = weight

    if best_weight is not None:
        return best_weight
    return weights.get("default", 0.0)


def _region_multiplier(geo: str, event_regions: list[str]) -> float:
    if "IN" in event_regions or geo in event_regions:
        return 1.0
    if geo == "IN":
        return 0.6
    return 0.25


def score_season_relevance(
    category: str,
    calendar: IndianCalendar,
    *,
    as_of: date | None = None,
    geo: str = "IN",
) -> SeasonScoreDetail:
    """Compute a 0-100 seasonal relevance score for a category on ``as_of``."""
    target_date = as_of or date.today()
    normalized_geo = normalize_geo(geo)
    category_key = _normalize_category(category)

    active_events: list[ActiveEventScore] = []
    contributions: list[float] = []

    for event in calendar.events:
        best_time_factor = 0.0
        best_phase: Literal["lead_window", "active"] | None = None
        best_days_until = 0

        for occ in event.occurrences:
            if occ.start <= target_date <= occ.end:
                best_time_factor = 1.0
                best_phase = "active"
                best_days_until = 0
                break

            days_until = (occ.start - target_date).days
            if 0 < days_until <= event.lead_time_days and event.lead_time_days > 0:
                progress = 1.0 - (days_until / event.lead_time_days)
                time_factor = 0.35 + (0.65 * progress)
                if time_factor > best_time_factor:
                    best_time_factor = time_factor
                    best_phase = "lead_window"
                    best_days_until = days_until

        if best_phase is None or best_time_factor <= 0.0:
            continue

        cat_weight = _match_category_weight(category_key, event.category_weights)
        if cat_weight <= 0.0:
            continue

        reg_mult = _region_multiplier(normalized_geo, event.regions)
        contribution = round(
            min(100.0, 100.0 * best_time_factor * cat_weight * reg_mult), 2
        )
        contributions.append(contribution)
        active_events.append(
            ActiveEventScore(
                event_id=event.id,
                event_name=event.name,
                phase=best_phase,
                days_until_start=best_days_until,
                region_multiplier=reg_mult,
                category_weight=cat_weight,
                contribution=contribution,
            )
        )

    if not contributions:
        season_score = 0.0
    else:
        # Noisy-OR combination smoothly boosts overlapping events while staying in [0, 100].
        inverse_product = reduce(
            mul, (1.0 - (c / 100.0) for c in contributions), 1.0
        )
        season_score = round(min(100.0, max(0.0, (1.0 - inverse_product) * 100.0)), 2)

    active_events.sort(key=lambda item: item.contribution, reverse=True)
    return SeasonScoreDetail(
        geo=normalized_geo,
        as_of=target_date,
        season_score=season_score,
        active_events=active_events,
    )


def _compute_trend_direction(recent_mean: float, prior_mean: float | None) -> Literal[
    "rising", "falling", "stable", "unknown"
]:
    if prior_mean is None:
        return "unknown"
    if prior_mean == 0:
        return "rising" if recent_mean > 0 else "stable"
    delta_ratio = (recent_mean - prior_mean) / prior_mean
    if delta_ratio >= 0.10:
        return "rising"
    if delta_ratio <= -0.10:
        return "falling"
    return "stable"


def fetch_pytrends_score(
    category: str,
    geo: str,
    timeframe: str = "today 3-m",
) -> TrendFetchResult:
    """Fetch India/state-level Google Trends interest via ``pytrends``.

    Avoids passing deprecated ``retries``/``backoff_factor`` arguments so
    ``pytrends`` works smoothly with urllib3 2.x.
    """
    try:
        from pytrends.request import TrendReq
    except ImportError as exc:
        raise TrendFetchError(
            "pytrends is not installed. Run `pip install pytrends`."
        ) from exc

    try:
        client = TrendReq(hl="en-IN", tz=330, timeout=(10, 25))
        client.build_payload([category], timeframe=timeframe, geo=geo)
        df = client.interest_over_time()
    except Exception as exc:  # noqa: BLE001 — includes TooManyRequestsError & timeouts
        raise TrendFetchError(f"Google Trends request failed: {exc}") from exc

    if df is None or df.empty or category not in df.columns:
        raise TrendFetchError(
            f"Google Trends returned no interest data for {category!r} in {geo}."
        )

    series_df = df
    if "isPartial" in series_df.columns and len(series_df) > 7:
        non_partial = series_df[series_df["isPartial"] == False]  # noqa: E712
        if not non_partial.empty:
            series_df = non_partial

    values = [float(v) for v in series_df[category].tolist() if math.isfinite(float(v))]
    if not values:
        raise TrendFetchError(
            f"Google Trends returned empty numeric values for {category!r} in {geo}."
        )

    recent_slice = values[-14:]
    prior_slice = values[-28:-14]
    recent_mean = sum(recent_slice) / len(recent_slice)
    prior_mean = (sum(prior_slice) / len(prior_slice)) if prior_slice else None

    score = round(min(100.0, max(0.0, recent_mean)), 2)
    direction = _compute_trend_direction(recent_mean, prior_mean)
    return TrendFetchResult(score=score, direction=direction)


def _respect_rate_limit_delay(min_delay_seconds: float) -> None:
    global _last_live_fetch_monotonic
    if min_delay_seconds <= 0:
        return
    now = time.monotonic()
    elapsed = now - _last_live_fetch_monotonic
    if _last_live_fetch_monotonic > 0 and elapsed < min_delay_seconds:
        time.sleep(min_delay_seconds - elapsed)
    _last_live_fetch_monotonic = time.monotonic()


def get_or_fetch_trend_score(
    db: Session,
    category: str,
    geo: str,
    *,
    as_of: date | None = None,
    timeframe: str | None = None,
    force_refresh: bool = False,
    min_delay_seconds: float | None = None,
    trend_fetcher: TrendFetcher | None = None,
) -> TrendScoreDetail:
    """Return today's cached trend score or fetch and cache it once per day."""
    settings = get_settings()
    target_date = as_of or date.today()
    normalized_geo = normalize_geo(geo)
    category_key = _normalize_category(category)
    active_timeframe = timeframe or settings.trends_timeframe
    delay = (
        settings.trends_min_delay_seconds
        if min_delay_seconds is None
        else min_delay_seconds
    )

    today_entry = db.execute(
        select(TrendCache).where(
            TrendCache.category_key == category_key,
            TrendCache.geo == normalized_geo,
            TrendCache.timeframe == active_timeframe,
            TrendCache.cache_date == target_date,
        )
    ).scalars().first()

    if today_entry is not None and not force_refresh:
        return TrendScoreDetail(
            geo=normalized_geo,
            timeframe=active_timeframe,
            cache_date=today_entry.cache_date,
            trend_score=today_entry.trend_score,
            trend_direction=today_entry.trend_direction,  # type: ignore[arg-type]
            cache_hit=True,
            stale_fallback=False,
        )

    fetcher = trend_fetcher or fetch_pytrends_score
    try:
        if trend_fetcher is None:
            _respect_rate_limit_delay(delay)
        fetched = fetcher(category.strip(), normalized_geo, active_timeframe)
    except Exception as exc:  # noqa: BLE001 — fall back cleanly to stale cache
        stale_entry = db.execute(
            select(TrendCache)
            .where(
                TrendCache.category_key == category_key,
                TrendCache.geo == normalized_geo,
                TrendCache.timeframe == active_timeframe,
                TrendCache.cache_date < target_date,
            )
            .order_by(desc(TrendCache.cache_date))
            .limit(1)
        ).scalars().first()

        if stale_entry is not None:
            return TrendScoreDetail(
                geo=normalized_geo,
                timeframe=active_timeframe,
                cache_date=stale_entry.cache_date,
                trend_score=stale_entry.trend_score,
                trend_direction=stale_entry.trend_direction,  # type: ignore[arg-type]
                cache_hit=True,
                stale_fallback=True,
                error=str(exc),
            )
        return TrendScoreDetail(
            geo=normalized_geo,
            timeframe=active_timeframe,
            cache_date=target_date,
            trend_score=None,
            trend_direction="unknown",
            cache_hit=False,
            stale_fallback=False,
            error=str(exc),
        )

    now_utc = datetime.now(timezone.utc)
    if today_entry is not None:
        today_entry.trend_score = fetched.score
        today_entry.trend_direction = fetched.direction
        today_entry.category_label = category.strip()
        today_entry.fetched_at = now_utc
    else:
        db.add(
            TrendCache(
                category_key=category_key,
                category_label=category.strip(),
                geo=normalized_geo,
                timeframe=active_timeframe,
                cache_date=target_date,
                trend_score=fetched.score,
                trend_direction=fetched.direction,
                fetched_at=now_utc,
            )
        )
    db.commit()

    return TrendScoreDetail(
        geo=normalized_geo,
        timeframe=active_timeframe,
        cache_date=target_date,
        trend_score=fetched.score,
        trend_direction=fetched.direction,
        cache_hit=False,
        stale_fallback=False,
    )


def score_category_relevance(
    db: Session,
    category: str,
    *,
    states: str | Sequence[str] | None = None,
    as_of: date | None = None,
    calendar: IndianCalendar | None = None,
    timeframe: str | None = None,
    force_refresh: bool = False,
    min_delay_seconds: float | None = None,
    trend_fetcher: TrendFetcher | None = None,
) -> CategoryRelevanceResult:
    """Compute ``season_score`` and ``trend_score`` (0-100) for one category."""
    cleaned_category = _WHITESPACE_RE.sub(" ", category).strip()
    if not cleaned_category:
        raise ValueError("category cannot be empty.")

    target_date = as_of or date.today()
    resolved_states = parse_states(states)
    active_calendar = calendar or load_calendar()

    by_state: list[StateRelevanceResult] = []
    season_scores: list[float] = []
    trend_scores: list[float] = []

    for geo in resolved_states:
        season = score_season_relevance(
            cleaned_category,
            active_calendar,
            as_of=target_date,
            geo=geo,
        )
        trend = get_or_fetch_trend_score(
            db,
            cleaned_category,
            geo,
            as_of=target_date,
            timeframe=timeframe,
            force_refresh=force_refresh,
            min_delay_seconds=min_delay_seconds,
            trend_fetcher=trend_fetcher,
        )
        season_scores.append(season.season_score)
        if trend.trend_score is not None:
            trend_scores.append(trend.trend_score)

        by_state.append(
            StateRelevanceResult(
                geo=geo,
                season_score=season.season_score,
                trend_score=trend.trend_score,
                trend_direction=trend.trend_direction,
                cache_hit=trend.cache_hit,
                stale_fallback=trend.stale_fallback,
                active_events=season.active_events,
                error=trend.error,
            )
        )

    avg_season = round(sum(season_scores) / len(season_scores), 2)
    avg_trend = (
        round(sum(trend_scores) / len(trend_scores), 2) if trend_scores else None
    )

    return CategoryRelevanceResult(
        category=cleaned_category,
        as_of=target_date,
        states=resolved_states,
        season_score=avg_season,
        trend_score=avg_trend,
        by_state=by_state,
    )


def get_catalog_categories(db: Session) -> list[str]:
    """Return distinct non-empty product categories currently stored in ``products``."""
    rows = db.execute(
        select(Product.category)
        .where(Product.category.is_not(None))
        .distinct()
        .order_by(Product.category)
    ).scalars().all()
    return [row.strip() for row in rows if row and row.strip()]


def score_categories_batch(
    db: Session,
    categories: Sequence[str] | None = None,
    *,
    states: str | Sequence[str] | None = None,
    as_of: date | None = None,
    calendar: IndianCalendar | None = None,
    timeframe: str | None = None,
    force_refresh: bool = False,
    min_delay_seconds: float | None = None,
    trend_fetcher: TrendFetcher | None = None,
) -> list[CategoryRelevanceResult]:
    """Score multiple categories (defaults to all distinct categories in ``products``)."""
    target_categories = (
        list(categories) if categories is not None else get_catalog_categories(db)
    )
    active_calendar = calendar or load_calendar()
    return [
        score_category_relevance(
            db,
            category,
            states=states,
            as_of=as_of,
            calendar=active_calendar,
            timeframe=timeframe,
            force_refresh=force_refresh,
            min_delay_seconds=min_delay_seconds,
            trend_fetcher=trend_fetcher,
        )
        for category in target_categories
        if category and category.strip()
    ]
