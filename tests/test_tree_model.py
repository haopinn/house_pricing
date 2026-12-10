"""Acceptance tests for scripts.tree_model: training, JSON export and numpy-only prediction."""
import json
import math
import sys
from datetime import date, timedelta

import numpy as np
import polars as pl
import pytest

from scripts.tree_model import evaluate_trees, export, fit, predict_log, train

KINDS = ("highrise", "midrise", "apartment")
SCHEMA = {"county": pl.String, "town": pl.String, "building_type": pl.String, "trade_date": pl.Date,
          "area_ping": pl.Float64, "rooms": pl.Int64, "age_years": pl.Float64, "price_wan_ping": pl.Float64,
          "x": pl.Float64, "y": pl.Float64, "presale": pl.Boolean}


def homes(n=3000, seed=3, presale_share=0.0, price=None):
    """Price falls 1% per year of age; 信義區 is dearer than 內湖區. A third have no point, a tenth no age."""
    rng = np.random.default_rng(seed)
    rows = []
    for i in range(n):
        town, kind = ("信義區", "內湖區")[i % 2], KINDS[int(rng.integers(3))]
        presale = bool(rng.random() < presale_share)
        age = None if presale or rng.random() < 0.1 else float(rng.uniform(0, 40))
        x = None if rng.random() < 1 / 3 else 300_000 + float(rng.uniform(0, 5000))
        log_price = (4.5 if town == "信義區" else 3.8) - 0.01 * (20 if age is None else age) + float(rng.normal(0, 0.03))
        if price:
            log_price = price(log_price, x, presale)
        rows.append({"county": "臺北市", "town": town, "building_type": kind,
                     "trade_date": date(2023, 1, 1) + timedelta(days=int(rng.integers(0, 1000))),
                     "area_ping": float(rng.uniform(15, 60)), "rooms": int(rng.integers(1, 5)), "age_years": age,
                     "price_wan_ping": math.exp(log_price), "x": x, "y": None if x is None else 2_770_000.0,
                     "presale": presale})
    return pl.DataFrame(rows, schema=SCHEMA)


def target(**changes):
    return pl.DataFrame([{"county": "臺北市", "town": "信義區", "building_type": "highrise", "trade_date": date(2025, 6, 1),
                          "area_ping": 30.0, "rooms": 3, "age_years": 10.0, "price_wan_ping": None, "x": 302_500.0,
                          "y": 2_770_000.0, "presale": False, **changes}], schema=SCHEMA)


def saved(value):
    return json.loads(json.dumps(value, allow_nan=False))


def test_exported_trees_predict_exactly_like_scikit_learn():
    rng = np.random.default_rng(0)
    X = rng.normal(size=(5000, 5))
    X[rng.random(X.shape) < 0.2] = np.nan
    y = np.where(np.isnan(X[:, 0]), 2.0, np.nan_to_num(X[:, 0])) + np.nan_to_num(X[:, 1]) ** 2 + rng.normal(0, 0.1, 5000)
    estimator = train(X, y)
    fresh = rng.normal(scale=3, size=(1000, 5))
    fresh[rng.random(fresh.shape) < 0.3] = np.nan
    fresh[0], fresh[1], fresh[2] = np.nan, 1e12, -1e12
    for sample in (X, fresh):
        assert evaluate_trees(saved(export(estimator)), sample) == pytest.approx(estimator.predict(sample), abs=1e-9)


def test_a_split_on_missingness_alone_survives_json():
    X = np.array([[np.nan], [1.0]] * 500)                              # scikit-learn stores this threshold as infinity
    y = np.array([5.0, 1.0] * 500)
    exported = saved(export(train(X, y)))
    assert evaluate_trees(exported, np.array([[np.nan], [1.0], [1e300]])) == pytest.approx([5, 1, 1], abs=1e-3)


def test_prediction_follows_the_generating_rule_and_round_trips():
    model = fit(homes(6000))
    for changes, truth in (({}, 4.4), ({"town": "內湖區"}, 3.7), ({"age_years": 30.0}, 4.2)):
        assert predict_log(model, target(**changes))[0] == pytest.approx(truth, abs=0.04), changes
    assert predict_log(saved(model), target())[0] == predict_log(model, target())[0]
    assert math.isfinite(predict_log(model, target(age_years=None))[0])
    assert len(predict_log(model, pl.concat([target(), target(town="內湖區")]))) == 2
    assert fit(homes(500)) == fit(homes(500))                          # deterministic


def test_prediction_does_not_need_scikit_learn(monkeypatch):
    model = fit(homes(500))
    for name in [name for name in sys.modules if name == "sklearn" or name.startswith("sklearn.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setitem(sys.modules, "sklearn", None)
    assert math.isfinite(predict_log(model, target())[0])
    with pytest.raises(ImportError):
        fit(homes(100))


def test_unknown_places_and_missing_values_are_refused():
    model = fit(homes(500), coords=True, presale=True)
    for bad in ({"town": "烏來區"}, {"county": "新北市"}, {"rooms": None}, {"area_ping": 0.0}, {"area_ping": None},
                {"trade_date": None}, {"building_type": "house"}, {"building_type": None}):
        with pytest.raises(ValueError):
            predict_log(model, target(**bad))


def test_presale_rows_are_left_out_unless_asked_for():
    frame = homes(4000, presale_share=0.4, price=lambda log_price, x, presale: log_price + (0.5 if presale else 0))
    inflated = frame.with_columns(pl.when("presale").then(pl.col("price_wan_ping") * 10).otherwise("price_wan_ping"))
    assert fit(frame) == fit(inflated) == fit(frame.filter(~pl.col("presale")))
    flagged = fit(frame, presale=True)
    assert flagged != fit(inflated, presale=True)
    existing, contract = (predict_log(flagged, target(age_years=None, presale=flag))[0] for flag in (False, True))
    assert contract - existing == pytest.approx(0.5, abs=0.1)
    # The price level of a town comes from existing homes only.
    assert fit(frame, presale=True)["towns"] == fit(inflated, presale=True)["towns"]


def test_coordinates_matter_only_when_asked_for():
    frame = homes(6000, price=lambda log_price, x, presale: log_price + (0.0 if x is None else (x - 302_500) / 10_000))
    west, east = target(x=300_500.0), target(x=304_500.0)
    plain, located = fit(frame), fit(frame, coords=True)
    assert predict_log(plain, west)[0] == predict_log(plain, east)[0]
    assert predict_log(located, east)[0] - predict_log(located, west)[0] == pytest.approx(0.4, abs=0.08)
    assert math.isfinite(predict_log(located, target(x=None, y=None))[0])
