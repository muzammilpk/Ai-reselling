"""Tests for channel ranking, audience segments, Thompson Sampling, and plan approval."""

from collections.abc import Generator
from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

import main
import services.relevance as relevance_service
from data.database import get_db, init_db
from models import Product
from services.channel_planner import (
    CHANNELS,
    ChannelResultCreate,
    generate_weekly_channel_plan,
    log_channel_result,
    normalize_channel,
    rank_channels_thompson_sampling,
    review_channel_plan,
    suggest_audience_segment,
)
from services.relevance import TrendFetchResult


def test_normalize_channel_aliases_and_validation() -> None:
    """All 5 channel names and common aliases resolve cleanly."""
    assert normalize_channel("Instagram Reels") == "instagram_reels"
    assert normalize_channel("WhatsApp status and broadcast") == "whatsapp_status_broadcast"
    assert normalize_channel("Facebook groups") == "facebook_groups"
    assert normalize_channel("YouTube Shorts") == "youtube_shorts"
    assert normalize_channel("Meta ads") == "meta_ads"

    with pytest.raises(ValueError, match="Unsupported channel"):
        normalize_channel("telegram_spam")


def test_audience_segment_tailored_to_category_state_and_price() -> None:
    """Audience segment reflects product category, Kerala language, and price band."""
    kasavu = Product(
        title="Kerala Kasavu Saree",
        category="Sarees",
        cost_price_inr=Decimal("300.00"),
        selling_price_inr=Decimal("599.00"),
    )
    seg = suggest_audience_segment(kasavu, states=["IN-KL"])
    assert seg.gender == "Women"
    assert "Sarees" in seg.interests
    assert seg.states == ["Kerala"]
    assert "Malayalam" in seg.languages
    assert "COD" in seg.notes

    # Auto-hints Kerala for Kasavu when caller only leaves default pan-India.
    auto_seg = suggest_audience_segment(kasavu, states=["IN"])
    assert "Kerala" in auto_seg.states
    assert "Malayalam" in auto_seg.languages


def test_thompson_sampling_shifts_effort_toward_winning_channel(
    db_session: Session,
) -> None:
    """Logging strong orders/chats/clicks shifts posterior & effort share to the winner."""
    baseline = rank_channels_thompson_sampling(db_session, "Sarees", seed=42)
    assert len(baseline) == 5
    assert {c.channel for c in baseline} == set(CHANNELS)
    assert round(sum(c.effort_share_pct for c in baseline), 1) == 100.0

    # Record strong real performance on WhatsApp and poor returns on Facebook groups.
    for day_offset in range(10):
        log_channel_result(
            db_session,
            ChannelResultCreate(
                category="Sarees",
                channel="whatsapp_status_broadcast",
                report_date=date(2026, 12, 1 + day_offset),
                posts_count=1,
                clicks=40,
                chats=18,
                orders=6,
            ),
        )
        log_channel_result(
            db_session,
            ChannelResultCreate(
                category="Sarees",
                channel="facebook_groups",
                report_date=date(2026, 12, 1 + day_offset),
                posts_count=4,
                clicks=2,
                chats=0,
                orders=0,
            ),
        )

    # Average posterior & effort share across multiple seeds to confirm stable bandit learning.
    wa_means: list[float] = []
    fb_means: list[float] = []
    wa_shares: list[float] = []
    fb_shares: list[float] = []
    for seed in range(10, 20):
        ranked = rank_channels_thompson_sampling(db_session, "Sarees", seed=seed)
        by_ch = {c.channel: c for c in ranked}
        wa_means.append(by_ch["whatsapp_status_broadcast"].posterior_mean)
        fb_means.append(by_ch["facebook_groups"].posterior_mean)
        wa_shares.append(by_ch["whatsapp_status_broadcast"].effort_share_pct)
        fb_shares.append(by_ch["facebook_groups"].effort_share_pct)

    avg_wa_mean = sum(wa_means) / len(wa_means)
    avg_fb_mean = sum(fb_means) / len(fb_means)
    avg_wa_share = sum(wa_shares) / len(wa_shares)
    avg_fb_share = sum(fb_shares) / len(fb_shares)

    assert avg_wa_mean > avg_fb_mean + 0.35
    # Winner gets drastically more effort than the losing arm while unexplored arms still explore.
    assert avg_wa_share > avg_fb_share + 15.0
    assert avg_wa_share > avg_fb_share * 10.0
    assert avg_fb_share < 5.0

    # Verify anti-spam notes exist on Facebook groups and WhatsApp.
    latest_by_ch = {c.channel: c for c in rank_channels_thompson_sampling(db_session, "Sarees", seed=7)}
    assert "auto-join" in latest_by_ch["facebook_groups"].safety_note.lower()
    assert latest_by_ch["facebook_groups"].manual_only is True
    assert "opted-in" in latest_by_ch["whatsapp_status_broadcast"].safety_note.lower()


def test_weekly_plan_requires_approval_and_supports_approve_reject(
    db_session: Session,
) -> None:
    """Weekly channel plan starts pending_approval and can be approved/rejected."""
    product = Product(
        title="Oxidised Jhumka",
        category="Jewellery",
        cost_price_inr=Decimal("100.00"),
        selling_price_inr=Decimal("249.00"),
    )
    db_session.add(product)
    db_session.commit()

    plan = generate_weekly_channel_plan(
        db_session,
        product_ids=[product.id],
        states=["IN-KL", "IN-TN"],
        week_start=date(2026, 12, 21),
        seed=99,
    )
    assert plan.plan_id is not None
    assert plan.status == "pending_approval"
    assert plan.requires_manual_approval is True
    assert "auto-join" in plan.anti_spam_notice.lower()
    assert len(plan.products) == 1
    assert len(plan.products[0].ranked_channels) == 5
    assert round(sum(plan.channel_effort_summary.values()), 1) == 100.0
    assert "Malayalam" in plan.products[0].audience_segment.languages
    assert "Tamil" in plan.products[0].audience_segment.languages

    approved = review_channel_plan(
        db_session,
        plan.plan_id,
        decision="approved",
        approval_notes="Looks good for this week.",
    )
    assert approved.status == "approved"
    assert approved.approved_at is not None
    assert approved.approval_notes == "Looks good for this week."

    rejected = review_channel_plan(
        db_session,
        plan.plan_id,
        decision="rejected",
        approval_notes="Hold until stock arrives.",
    )
    assert rejected.status == "rejected"
    assert rejected.approved_at is None


def test_channel_endpoints_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
    test_engine: Engine,
) -> None:
    """Verify channel result logging, recommendation, weekly plan, and approval routes."""
    monkeypatch.setattr(main, "init_db", lambda: init_db(test_engine))
    monkeypatch.setattr(
        relevance_service,
        "fetch_pytrends_score",
        lambda _c, _g, _tf: TrendFetchResult(score=68.0, direction="rising"),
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
        product = Product(
            title="Cotton Kurti",
            category="Kurtis",
            cost_price_inr=Decimal("220.00"),
            selling_price_inr=Decimal("499.00"),
            margin_inr=Decimal("279.00"),
            margin_percent=55.91,
        )
        db.add(product)
        db.commit()
        product_id = product.id

    with TestClient(app) as client:
        # Log channel result
        res_post = client.post(
            "/channels/results",
            json={
                "product_id": product_id,
                "category": "Kurtis",
                "channel": "Instagram Reels",
                "posts_count": 2,
                "clicks": 60,
                "chats": 15,
                "orders": 5,
            },
        )
        assert res_post.status_code == 201
        assert res_post.json()["channel"] == "instagram_reels"

        # List channel results
        res_list = client.get("/channels/results?channel=instagram_reels")
        assert res_list.status_code == 200
        assert len(res_list.json()) == 1

        # Recommend channels for product
        rec = client.get(f"/channels/recommend/{product_id}?states=IN-KL&seed=12")
        assert rec.status_code == 200
        rec_data = rec.json()
        assert len(rec_data["ranked_channels"]) == 5
        assert rec_data["audience_segment"]["states"] == ["Kerala"]

        # 404 for missing product
        assert client.get("/channels/recommend/99999").status_code == 404

        # Generate weekly channel plan
        plan_resp = client.post(
            "/channels/plans/weekly",
            json={"limit": 3, "states": ["IN-KL"], "seed": 12},
        )
        assert plan_resp.status_code == 201
        plan_id = plan_resp.json()["plan_id"]
        assert plan_resp.json()["status"] == "pending_approval"

        # List & fetch plan
        assert len(client.get("/channels/plans?status=pending_approval").json()) == 1
        assert client.get(f"/channels/plans/{plan_id}").status_code == 200

        # Approve plan
        approve_resp = client.post(
            f"/channels/plans/{plan_id}/approve",
            json={"approval_notes": "Approved for Reels + WhatsApp"},
        )
        assert approve_resp.status_code == 200
        assert approve_resp.json()["status"] == "approved"

        # Reject plan
        reject_resp = client.post(
            f"/channels/plans/{plan_id}/reject",
            json={"approval_notes": "Paused"},
        )
        assert reject_resp.status_code == 200
        assert reject_resp.json()["status"] == "rejected"
