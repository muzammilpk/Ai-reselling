"""Tests for seasonal calendar scoring, Google Trends daily caching, and API routes."""

from collections.abc import Generator
from datetime import date, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

import main
import services.relevance as relevance_service
from data.database import get_db, init_db
from models import Product, TrendCache
from services.relevance import (
    TrendFetchError,
    TrendFetchResult,
    get_or_fetch_trend_score,
    load_calendar,
    normalize_geo,
    parse_states,
    score_categories_batch,
    score_category_relevance,
    score_season_relevance,
)

EXPECTED_EVENT_IDS = {
    "diwali",
    "eid",
    "onam",
    "pongal",
    "wedding_season",
    "monsoon",
    "school_reopening",
    "new_year",
}


def test_default_calendar_loads_all_required_events_and_lead_times() -> None:
    """Editable JSON calendar must include all 8 required events with 2-4 week lead times."""
    calendar = load_calendar()
    ids = {event.id for event in calendar.events}
    assert EXPECTED_EVENT_IDS <= ids
    for event in calendar.events:
        assert 14 <= event.lead_time_days <= 28
        assert event.occurrences


def test_normalize_geo_and_parse_states() -> None:
    """State names and ISO codes should normalize and deduplicate cleanly."""
    assert normalize_geo("Kerala") == "IN-KL"
    assert normalize_geo("tamil nadu") == "IN-TN"
    assert normalize_geo("india") == "IN"
    assert normalize_geo("in-mh") == "IN-MH"
    assert parse_states("Kerala, IN-KL, India, Tamil Nadu") == [
        "IN-KL",
        "IN",
        "IN-TN",
    ]
    with pytest.raises(ValueError, match="Unsupported Indian region"):
        normalize_geo("US-CA")


def test_season_score_lead_time_ramp_and_state_boost() -> None:
    """Season score should ramp during 2-4 week lead windows and boost Kerala for Onam."""
    calendar = load_calendar()

    # Onam 2026 starts 2026-08-17 with 21-day lead window (starts 2026-07-27).
    kl_before = score_season_relevance(
        "sarees", calendar, as_of=date(2026, 7, 27), geo="IN-KL"
    )
    kl_mid_lead = score_season_relevance(
        "sarees", calendar, as_of=date(2026, 8, 10), geo="IN-KL"
    )
    kl_active = score_season_relevance(
        "sarees", calendar, as_of=date(2026, 8, 20), geo="IN-KL"
    )
    mh_active = score_season_relevance(
        "sarees", calendar, as_of=date(2026, 8, 20), geo="IN-MH"
    )
    assert kl_before.season_score < kl_mid_lead.season_score < kl_active.season_score
    assert kl_active.season_score > mh_active.season_score
    assert any(e.event_id == "onam" and e.phase == "active" for e in kl_active.active_events)

    # Monsoon/School reopening off-season check in December for rainwear vs New Year party wear.
    party_ny = score_season_relevance(
        "party wear", calendar, as_of=date(2026, 12, 22), geo="IN"
    )
    rain_dec = score_season_relevance(
        "rainwear", calendar, as_of=date(2026, 12, 22), geo="IN"
    )
    assert party_ny.season_score > rain_dec.season_score
    assert any(e.event_id == "new_year" and e.phase == "lead_window" for e in party_ny.active_events)


def test_season_score_exact_and_substring_matching() -> None:
    """Longer category keys should match before generic substrings."""
    calendar = load_calendar()
    # School reopening starts 2026-05-25; on 2026-05-26 school bags should score higher than generic bags.
    school_bags = score_season_relevance(
        "waterproof school bags", calendar, as_of=date(2026, 5, 26), geo="IN"
    )
    assert any(
        e.event_id == "school_reopening" and e.category_weight == 1.0
        for e in school_bags.active_events
    )


def test_trend_cache_hits_daily_and_force_refresh(db_session: Session) -> None:
    """Trends should be fetched once per day per (category, geo) unless force_refresh=True."""
    calls: list[tuple[str, str, str]] = []

    def fake_fetcher(category: str, geo: str, timeframe: str) -> TrendFetchResult:
        calls.append((category, geo, timeframe))
        return TrendFetchResult(score=72.5, direction="rising")

    today = date(2026, 12, 22)
    first = get_or_fetch_trend_score(
        db_session,
        "Women Ethnic",
        "Kerala",
        as_of=today,
        trend_fetcher=fake_fetcher,
    )
    second = get_or_fetch_trend_score(
        db_session,
        "  women ethnic  ",
        "IN-KL",
        as_of=today,
        trend_fetcher=fake_fetcher,
    )
    assert first.cache_hit is False
    assert first.trend_score == 72.5
    assert first.trend_direction == "rising"
    assert second.cache_hit is True
    assert second.trend_score == 72.5
    assert len(calls) == 1

    # Next day triggers a fresh fetch.
    next_day = today + timedelta(days=1)
    third = get_or_fetch_trend_score(
        db_session,
        "Women Ethnic",
        "IN-KL",
        as_of=next_day,
        trend_fetcher=fake_fetcher,
    )
    assert third.cache_hit is False
    assert len(calls) == 2

    # Force refresh on same day re-fetches and updates cached row.
    def updated_fetcher(category: str, geo: str, timeframe: str) -> TrendFetchResult:
        calls.append((category, geo, timeframe))
        return TrendFetchResult(score=88.0, direction="rising")

    forced = get_or_fetch_trend_score(
        db_session,
        "Women Ethnic",
        "IN-KL",
        as_of=next_day,
        force_refresh=True,
        trend_fetcher=updated_fetcher,
    )
    assert forced.cache_hit is False
    assert forced.trend_score == 88.0
    assert len(calls) == 3
    assert db_session.query(TrendCache).count() == 2


def test_trend_cache_falls_back_to_stale_on_rate_limit(db_session: Session) -> None:
    """When Google Trends fails (e.g., 429 rate limit), use the latest cached score."""
    yesterday = date(2026, 12, 21)
    today = date(2026, 12, 22)

    get_or_fetch_trend_score(
        db_session,
        "Sarees",
        "IN-KL",
        as_of=yesterday,
        trend_fetcher=lambda c, g, tf: TrendFetchResult(score=64.0, direction="stable"),
    )

    def failing_fetcher(_c: str, _g: str, _tf: str) -> TrendFetchResult:
        raise TrendFetchError("429 Too Many Requests")

    fallback = get_or_fetch_trend_score(
        db_session,
        "Sarees",
        "IN-KL",
        as_of=today,
        trend_fetcher=failing_fetcher,
    )
    assert fallback.stale_fallback is True
    assert fallback.cache_hit is True
    assert fallback.trend_score == 64.0
    assert fallback.cache_date == yesterday
    assert "429" in (fallback.error or "")

    # Without any prior cache entry, return None cleanly without crashing.
    cold_fail = get_or_fetch_trend_score(
        db_session,
        "Unseen Category",
        "IN-TN",
        as_of=today,
        trend_fetcher=failing_fetcher,
    )
    assert cold_fail.trend_score is None
    assert cold_fail.stale_fallback is False
    assert "429" in (cold_fail.error or "")


def test_score_category_and_catalog_batch(db_session: Session) -> None:
    """Batch scoring should aggregate state scores for categories in the products table."""
    db_session.add_all(
        [
            Product(
                title="Kasavu Saree",
                category="Sarees",
                cost_price_inr=Decimal("400.00"),
                selling_price_inr=Decimal("850.00"),
            ),
            Product(
                title="Party Dress",
                category="Party Wear",
                cost_price_inr=Decimal("350.00"),
                selling_price_inr=Decimal("799.00"),
            ),
        ]
    )
    db_session.commit()

    def fake_fetcher(category: str, geo: str, _tf: str) -> TrendFetchResult:
        scores = {
            ("Sarees", "IN"): 55.0,
            ("Sarees", "IN-KL"): 85.0,
            ("Party Wear", "IN"): 70.0,
            ("Party Wear", "IN-KL"): 60.0,
        }
        return TrendFetchResult(score=scores[(category, geo)], direction="rising")

    results = score_categories_batch(
        db_session,
        states=["IN", "Kerala"],
        as_of=date(2026, 8, 20),
        trend_fetcher=fake_fetcher,
    )
    assert [r.category for r in results] == ["Party Wear", "Sarees"]

    sarees = results[1]
    assert sarees.states == ["IN", "IN-KL"]
    assert sarees.trend_score == 70.0
    assert 0.0 <= sarees.season_score <= 100.0
    assert len(sarees.by_state) == 2

    # Kerala season score for Sarees during Onam should exceed all-India baseline.
    by_geo = {item.geo: item for item in sarees.by_state}
    assert by_geo["IN-KL"].season_score > by_geo["IN"].season_score


def test_relevance_endpoints(
    monkeypatch: pytest.MonkeyPatch,
    test_engine: Engine,
) -> None:
    """Verify /relevance/calendar, /relevance, and /relevance/refresh endpoints."""
    monkeypatch.setattr(main, "init_db", lambda: init_db(test_engine))
    monkeypatch.setattr(
        relevance_service,
        "fetch_pytrends_score",
        lambda _c, geo, _tf: TrendFetchResult(
            score=80.0 if geo == "IN-KL" else 60.0,
            direction="rising",
        ),
    )

    app = main.create_app()
    testing_session_local = sessionmaker(
        bind=test_engine, autocommit=False, autoflush=False, future=True
    )

    def override_get_db() -> Generator[Session, None, None]:
        db = testing_session_local()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db

    with testing_session_local() as db:
        db.add(
            Product(
                title="Festive Kurti",
                category="Women Ethnic",
                cost_price_inr=Decimal("300.00"),
                selling_price_inr=Decimal("650.00"),
            )
        )
        db.commit()

    with TestClient(app) as client:
        cal_resp = client.get("/relevance/calendar")
        assert cal_resp.status_code == 200
        cal_ids = {e["id"] for e in cal_resp.json()["events"]}
        assert EXPECTED_EVENT_IDS <= cal_ids

        single_resp = client.get("/relevance?category=Sarees&states=IN,Kerala")
        assert single_resp.status_code == 200
        data = single_resp.json()
        assert len(data) == 1
        assert data[0]["category"] == "Sarees"
        assert data[0]["trend_score"] == 70.0
        assert 0.0 <= data[0]["season_score"] <= 100.0

        # Invalid state returns 400
        bad_resp = client.get("/relevance?category=Sarees&states=INVALID")
        assert bad_resp.status_code == 400

        # Batch refresh picks up catalog category ("Women Ethnic")
        refresh_resp = client.post(
            "/relevance/refresh",
            json={"states": ["IN-KL"], "force_refresh": True},
        )
        assert refresh_resp.status_code == 200
        refreshed = refresh_resp.json()
        assert len(refreshed) == 1
        assert refreshed[0]["category"] == "Women Ethnic"
        assert refreshed[0]["trend_score"] == 80.0
