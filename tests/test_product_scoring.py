"""Unit tests for rule-based and XGBoost product scoring and weekly recommendations."""

from collections import Counter
from collections.abc import Generator
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

import main
import services.relevance as relevance_service
from data.database import get_db, init_db
from models import Customer, Order, Product, ProductMetric
from services.product_scoring import (
    build_product_features,
    classify_price_band,
    compute_competition_proxy,
    compute_expected_profit,
    compute_price_stability,
    compute_promotion_score,
    get_scoring_status,
    recommend_weekly_products,
    score_rule_based,
    train_xgboost_models,
)
from services.relevance import TrendFetchResult


def _seed_labeled_orders(
    db: Session,
    *,
    customer: Customer,
    products: list[Product],
    count: int,
    return_every: int = 10,
    start_idx: int = 1,
) -> None:
    """Seed deterministic terminal order outcomes (delivered, sold, returned, rto)."""
    for i in range(count):
        product = products[i % len(products)]
        # Make high-return product more likely to return/RTO so models learn real signal.
        if product.category == "High Return Cat":
            bucket = (i // len(products)) % 3
            status = "rto" if bucket == 0 else "returned" if bucket == 1 else "delivered"
        else:
            per_prod_idx = i // len(products)
            status = (
                "returned"
                if (return_every > 0 and per_prod_idx % return_every == 0)
                else ("sold" if per_prod_idx % 2 == 0 else "delivered")
            )
        db.add(
            Order(
                order_number=f"ORD-SCORING-{start_idx + i:04d}",
                customer=customer,
                product=product,
                quantity=1,
                unit_price_inr=product.selling_price_inr,
                cost_price_inr=product.cost_price_inr,
                total_amount_inr=product.selling_price_inr,
                margin_inr=product.selling_price_inr - product.cost_price_inr,
                status=status,
            )
        )
    db.commit()


def test_price_band_and_competition_proxy() -> None:
    """Price bands and competition proxy stay within documented ranges."""
    assert classify_price_band(199.0) == "budget"
    assert classify_price_band(499.0) == "sweet_spot"
    assert classify_price_band(999.0) == "mid"
    assert classify_price_band(1500.0) == "premium"

    low_comp = compute_competition_proxy(category_product_count=1, review_count=5)
    high_comp = compute_competition_proxy(category_product_count=12, review_count=10000)
    assert 0.0 <= low_comp < high_comp <= 1.0


def test_high_return_risk_is_heavily_penalized() -> None:
    """Identical sale probability and margin should score much lower when return risk is high."""
    low_score, _, low_penalty, low_flag = compute_promotion_score(
        prob_sale=0.80, prob_return=0.10, margin_percent=50.0
    )
    high_score, _, high_penalty, high_flag = compute_promotion_score(
        prob_sale=0.80, prob_return=0.45, margin_percent=50.0
    )
    assert low_flag is False
    assert high_flag is True
    assert high_penalty > low_penalty
    assert high_score < low_score - 15.0


def test_rule_based_score_explains_all_eleven_features(db_session: Session) -> None:
    """Rule-based scorer should emit contributions for all 11 dropshipping features."""
    product = Product(
        title="Anarkali Kurti",
        category="Women Ethnic",
        cost_price_inr=Decimal("250.00"),
        selling_price_inr=Decimal("550.00"),
        margin_inr=Decimal("300.00"),
        margin_percent=54.55,
        estimated_delivery_days=4,
    )
    metric = ProductMetric(product=product, rating=4.6, reviews_count=180)
    db_session.add_all([product, metric])
    db_session.commit()

    feats = build_product_features(
        product,
        latest_metric=metric,
        season_score=85.0,
        trend_score=74.0,
        category_return_stats={"women ethnic": (1, 10)},
        category_counts=Counter({"women ethnic": 2}),
        supplier_price_history_prices=[250.0, 250.0, 255.0],
        estimated_delivery_days=4,
        ad_cost_inr=60.0,
    )
    rule_score, prob_sale, prob_return, breakdown = score_rule_based(feats)

    assert 0.0 <= rule_score <= 100.0
    assert 0.0 <= prob_sale <= 1.0
    assert 0.0 <= prob_return <= 1.0
    assert {c.feature for c in breakdown.contributions} == {
        "margin_percent",
        "expected_profit_inr",
        "rating",
        "review_count",
        "season_score",
        "trend_score",
        "price_band",
        "supplier_price_stability",
        "estimated_delivery_days",
        "competition_proxy",
        "category_return_rate",
    }
    assert feats.price_band == "sweet_spot"
    assert feats.category_order_count == 10
    assert feats.raw_category_return_rate == 0.1
    assert feats.price_stability_imputed is False
    assert feats.delivery_imputed is False
    assert feats.estimated_delivery_days == 4
    assert feats.expected_profit_inr > 0


def test_expected_profit_and_price_stability_economics() -> None:
    """Expected profit accounts for fees, ad cost, and return loss; volatile prices penalize stability."""
    low_ret_profit, fee, cpa, low_loss = compute_expected_profit(
        selling_price_inr=600.0,
        cost_price_inr=300.0,
        prob_return=0.10,
        payment_fee_pct=2.5,
        ad_cost_inr=60.0,
        reverse_shipping_inr=90.0,
    )
    high_ret_profit, _, _, high_loss = compute_expected_profit(
        selling_price_inr=600.0,
        cost_price_inr=300.0,
        prob_return=0.50,
        payment_fee_pct=2.5,
        ad_cost_inr=60.0,
        reverse_shipping_inr=90.0,
    )
    assert fee == 15.0
    assert cpa == 60.0
    assert high_loss > low_loss
    assert low_ret_profit > high_ret_profit

    steady, imputed_s = compute_price_stability([300.0, 300.0, 302.0, 300.0])
    volatile, imputed_v = compute_price_stability([200.0, 400.0, 180.0, 420.0])
    assert imputed_s is False and imputed_v is False
    assert steady > 0.90
    assert volatile < 0.40


def test_weekly_recommendations_rank_and_penalize_returns(
    db_session: Session,
    tmp_path: Path,
) -> None:
    """Weekly ranking should promote strong winners above high return-risk items."""
    customer = Customer(name="Kavya", phone="+919900001111")
    winner = Product(
        title="Festive Silk Saree",
        category="Sarees",
        cost_price_inr=Decimal("280.00"),
        selling_price_inr=Decimal("599.00"),
        margin_inr=Decimal("319.00"),
        margin_percent=53.26,
    )
    risky = Product(
        title="Oversized Party Jacket",
        category="High Return Cat",
        cost_price_inr=Decimal("700.00"),
        selling_price_inr=Decimal("1499.00"),
        margin_inr=Decimal("799.00"),
        margin_percent=53.30,
    )
    db_session.add_all(
        [
            customer,
            winner,
            risky,
            ProductMetric(product=winner, rating=4.7, reviews_count=120),
            ProductMetric(product=risky, rating=3.1, reviews_count=35),
        ]
    )
    db_session.commit()

    # Give risky category a real history of heavy returns/RTOs, winner mostly delivered.
    for i in range(12):
        db_session.add(
            Order(
                order_number=f"ORD-RISK-{i}",
                customer=customer,
                product=risky,
                quantity=1,
                unit_price_inr=Decimal("1499.00"),
                cost_price_inr=Decimal("700.00"),
                total_amount_inr=Decimal("1499.00"),
                margin_inr=Decimal("799.00"),
                status="rto" if i < 9 else "delivered",
            )
        )
        db_session.add(
            Order(
                order_number=f"ORD-WIN-{i}",
                customer=customer,
                product=winner,
                quantity=1,
                unit_price_inr=Decimal("599.00"),
                cost_price_inr=Decimal("280.00"),
                total_amount_inr=Decimal("599.00"),
                margin_inr=Decimal("319.00"),
                status="delivered",
            )
        )
    db_session.commit()

    result = recommend_weekly_products(
        db_session,
        limit=5,
        states=["IN", "IN-KL"],
        as_of=date(2026, 8, 20),  # Onam active -> boosts Sarees in Kerala
        model_dir=tmp_path / "models",
        trend_fetcher=lambda cat, _g, _tf: TrendFetchResult(
            score=78.0 if cat == "Sarees" else 42.0,
            direction="rising",
        ),
    )

    assert result.model_mode == "rule_based"
    assert result.labeled_order_count == 24
    assert result.total_candidates == 2
    assert len(result.recommendations) == 2

    top, bottom = result.recommendations[0], result.recommendations[1]
    assert top.rank == 1 and top.product_id == winner.id
    assert bottom.rank == 2 and bottom.product_id == risky.id
    assert top.promotion_score > bottom.promotion_score
    assert bottom.high_return_risk is True
    assert "return/RTO risk" in bottom.reason
    assert "P(sale)" in top.reason
    assert "Strengths:" in top.reason


def _xgboost_load_error() -> str | None:
    try:
        import xgboost  # noqa: F401

        return None
    except Exception as exc:  # noqa: BLE001
        return str(exc)


def test_xgboost_200_order_gate_and_graceful_fallback(
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """XGBoost stays inactive below 200 orders and falls back cleanly if unavailable."""
    model_dir = tmp_path / "xgb_models"
    customer = Customer(name="Rohan", phone="+919900002222")
    p1 = Product(
        title="Kasavu Saree",
        category="Sarees",
        cost_price_inr=Decimal("300.00"),
        selling_price_inr=Decimal("600.00"),
        margin_inr=Decimal("300.00"),
        margin_percent=50.0,
    )
    p2 = Product(
        title="Slim Fit Blazer",
        category="High Return Cat",
        cost_price_inr=Decimal("800.00"),
        selling_price_inr=Decimal("1600.00"),
        margin_inr=Decimal("800.00"),
        margin_percent=50.0,
    )
    db_session.add_all(
        [
            customer,
            p1,
            p2,
            ProductMetric(product=p1, rating=4.6, reviews_count=150),
            ProductMetric(product=p2, rating=3.2, reviews_count=20),
        ]
    )
    db_session.commit()

    def fake_trend(_c: str, _g: str, _tf: str) -> TrendFetchResult:
        return TrendFetchResult(score=65.0, direction="rising")

    # Seed 199 labeled orders + 5 pending orders (pending must NOT count toward 200).
    _seed_labeled_orders(db_session, customer=customer, products=[p1, p2], count=199)
    for j in range(5):
        db_session.add(
            Order(
                order_number=f"ORD-PENDING-{j}",
                customer=customer,
                product=p1,
                quantity=1,
                unit_price_inr=Decimal("600.00"),
                cost_price_inr=Decimal("300.00"),
                total_amount_inr=Decimal("600.00"),
                margin_inr=Decimal("300.00"),
                status="pending",
            )
        )
    db_session.commit()

    too_early = train_xgboost_models(
        db_session,
        model_dir=model_dir,
        as_of=date(2026, 8, 20),
        trend_fetcher=fake_trend,
    )
    assert too_early.trained is False
    assert too_early.model_mode == "rule_based"
    assert too_early.labeled_order_count == 199
    assert too_early.orders_needed == 1

    # Add 1 more labeled order -> 200 total!
    _seed_labeled_orders(
        db_session,
        customer=customer,
        products=[p1],
        count=1,
        return_every=0,
        start_idx=500,
    )

    # Verify training + persistence + XGBoost prediction switching using a deterministic
    # stand-in booster when the native DLL is blocked by Windows App Control.
    class FakeDMatrix:
        def __init__(self, data: np.ndarray, label=None, feature_names=None) -> None:
            self.data = data

    class FakeBooster:
        def __init__(self, kind: str = "sale") -> None:
            self.kind = kind

        def save_model(self, path: str) -> None:
            Path(path).write_text(f'{{"kind": "{self.kind}"}}', encoding="utf-8")

        def load_model(self, path: str) -> None:
            self.kind = "return" if "return" in Path(path).name else "sale"

        def predict(self, dmat: FakeDMatrix) -> np.ndarray:
            # Feature 6 is category_return_rate: lower return rate -> higher sale prob.
            cat_ret = dmat.data[:, 6]
            if self.kind == "sale":
                return np.clip(0.90 - cat_ret, 0.05, 0.95)
            return np.clip(0.05 + cat_ret, 0.05, 0.95)

    def fake_train(_params, _dtrain, num_boost_round=60) -> FakeBooster:
        return FakeBooster(kind="sale")

    fake_xgb = SimpleNamespace(
        DMatrix=FakeDMatrix,
        Booster=FakeBooster,
        train=fake_train,
    )
    import sys

    monkeypatch.setitem(sys.modules, "xgboost", fake_xgb)

    trained = train_xgboost_models(
        db_session,
        model_dir=model_dir,
        as_of=date(2026, 8, 20),
        trend_fetcher=fake_trend,
    )
    assert trained.trained is True
    assert trained.model_mode == "xgboost"
    assert trained.labeled_order_count == 200
    assert (model_dir / "sale_model.json").is_file()
    assert (model_dir / "return_model.json").is_file()
    assert (model_dir / "metadata.json").is_file()
    assert "sale_val_logloss" in trained.metrics
    assert "return_val_logloss" in trained.metrics

    status = get_scoring_status(db_session, model_dir=model_dir)
    assert status.active_mode == "xgboost"
    assert status.xgb_model_ready is True

    recs = recommend_weekly_products(
        db_session,
        mode="auto",
        model_dir=model_dir,
        as_of=date(2026, 8, 20),
        trend_fetcher=fake_trend,
    )
    assert recs.model_mode == "xgboost"
    assert len(recs.recommendations) == 2
    by_id = {item.product_id: item for item in recs.recommendations}
    assert by_id[p1.id].prob_sale > by_id[p2.id].prob_sale
    assert by_id[p2.id].prob_return > by_id[p1.id].prob_return
    assert by_id[p1.id].promotion_score > by_id[p2.id].promotion_score


@pytest.mark.skipif(
    _xgboost_load_error() is not None,
    reason=f"native xgboost library could not be loaded: {_xgboost_load_error()}",
)
def test_xgboost_native_library_trains_and_predicts(
    db_session: Session,
    tmp_path: Path,
) -> None:
    """End-to-end training & inference against the real XGBoost native library."""
    model_dir = tmp_path / "native_xgb"
    customer = Customer(name="Meera", phone="+919900003333")
    p1 = Product(
        title="Kasavu Saree",
        category="Sarees",
        cost_price_inr=Decimal("300.00"),
        selling_price_inr=Decimal("600.00"),
        margin_inr=Decimal("300.00"),
        margin_percent=50.0,
    )
    p2 = Product(
        title="Slim Fit Blazer",
        category="High Return Cat",
        cost_price_inr=Decimal("800.00"),
        selling_price_inr=Decimal("1600.00"),
        margin_inr=Decimal("800.00"),
        margin_percent=50.0,
    )
    db_session.add_all(
        [
            customer,
            p1,
            p2,
            ProductMetric(product=p1, rating=4.6, reviews_count=150),
            ProductMetric(product=p2, rating=3.2, reviews_count=20),
        ]
    )
    db_session.commit()
    _seed_labeled_orders(db_session, customer=customer, products=[p1, p2], count=200)

    trained = train_xgboost_models(
        db_session,
        model_dir=model_dir,
        as_of=date(2026, 8, 20),
        trend_fetcher=lambda _c, _g, _tf: TrendFetchResult(score=65.0, direction="rising"),
    )
    assert trained.trained is True
    assert trained.model_mode == "xgboost"
    assert (model_dir / "sale_model.json").is_file()
    assert (model_dir / "return_model.json").is_file()

    recs = recommend_weekly_products(
        db_session,
        mode="xgboost",
        model_dir=model_dir,
        as_of=date(2026, 8, 20),
        trend_fetcher=lambda _c, _g, _tf: TrendFetchResult(score=65.0, direction="rising"),
    )
    assert recs.model_mode == "xgboost"
    assert len(recs.recommendations) == 2


def test_scoring_and_recommendations_endpoints(
    monkeypatch: pytest.MonkeyPatch,
    test_engine: Engine,
    tmp_path: Path,
) -> None:
    """Verify /scoring/status, /scoring/train, and /recommendations/weekly endpoints."""
    monkeypatch.setattr(main, "init_db", lambda: init_db(test_engine))
    monkeypatch.setattr(
        relevance_service,
        "fetch_pytrends_score",
        lambda _c, _g, _tf: TrendFetchResult(score=70.0, direction="rising"),
    )
    monkeypatch.setenv("SCORING_MODEL_DIR", str(tmp_path / "api_models"))
    from config import get_settings

    get_settings.cache_clear()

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
                title="Printed Kurti",
                category="Women Ethnic",
                cost_price_inr=Decimal("250.00"),
                selling_price_inr=Decimal("550.00"),
                margin_inr=Decimal("300.00"),
                margin_percent=54.55,
            )
        )
        db.commit()

    with TestClient(app) as client:
        status_resp = client.get("/scoring/status")
        assert status_resp.status_code == 200
        assert status_resp.json()["active_mode"] == "rule_based"
        assert status_resp.json()["orders_needed"] == 200

        train_resp = client.post("/scoring/train", json={"states": ["IN-KL"]})
        assert train_resp.status_code == 200
        assert train_resp.json()["trained"] is False

        recs_resp = client.get("/recommendations/weekly?limit=5&states=IN,Kerala")
        assert recs_resp.status_code == 200
        body = recs_resp.json()
        assert body["model_mode"] == "rule_based"
        assert len(body["recommendations"]) == 1
        assert body["recommendations"][0]["title"] == "Printed Kurti"
        assert body["recommendations"][0]["score_breakdown"]["contributions"]

        # Requesting xgboost before training returns 400
        bad_mode = client.get("/recommendations/weekly?mode=xgboost")
        assert bad_mode.status_code == 400

    get_settings.cache_clear()
