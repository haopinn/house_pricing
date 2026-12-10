"""Check blind labels, spatial overlap and coordinate ablation on the frozen backtest."""
from datetime import date
import hashlib
import json
from pathlib import Path
import sys

import numpy as np
import polars as pl
from sklearn.ensemble import ExtraTreesRegressor

from research.national_resale_backtest import load_snapshot, predict_rows
from research.national_resale_model import BLOCK_M, HOLDOUT_MOD, features


def main(snapshot: Path) -> None:
    frame, lineage = load_snapshot(snapshot)
    published = json.loads((snapshot / "metrics.json").read_text())
    assert lineage == published["snapshot"]
    train = frame.filter(pl.col("trade_date").dt.year() == 2022).sort(["available_on", "record_key"])
    test = frame.filter(pl.col("trade_date").dt.year() == 2023).sort(["trade_date", "record_key"])
    assert not set(train["record_key"]) & set(test["record_key"])
    true_price = test["price_wan_ping"].to_numpy() * 10000

    # Predict with every 2023 price replaced. Restore true prices only in this scorer.
    blinded = test.with_columns((pl.col("price_wan_ping") + 1000).alias("price_wan_ping"))
    records = predict_rows(pl.concat([train, blinded]))
    assert len(records) == test.height
    assert [r["trade_date"] for r in records] == test["trade_date"].to_list()
    assert [r["county"] for r in records] == test["county"].to_list()
    predictions = np.array([r["extra_trees"] for r in records])
    error = np.abs(predictions - true_price)
    common = np.array([r["kriging"] is not None for r in records])
    expected = published["thresholds"]["5"]["overall"]["models"]["extra_trees"]
    assert int(common.sum()) == published["thresholds"]["5"]["overall"]["common_n"]
    assert np.isclose(error.mean(), expected["own_mae"], rtol=0, atol=1e-9)
    assert np.isclose(error[common].mean(), expected["common_mae"], rtol=0, atol=1e-9)

    early_end = date(2023, 1, 7)
    early = test.filter(pl.col("trade_date") <= early_end)
    ordinary_early = predict_rows(pl.concat([train, early]))
    revised_train = train.with_columns(
        pl.when(pl.col("available_on") > early_end)
        .then(pl.col("price_wan_ping") * 100)
        .otherwise(pl.col("price_wan_ping"))
        .alias("price_wan_ping")
    )
    mixed_early = predict_rows(pl.concat([revised_train, blinded.head(early.height)]))
    np.testing.assert_array_equal([r["extra_trees"] for r in ordinary_early], predictions[:early.height])
    np.testing.assert_array_equal([r["extra_trees"] for r in mixed_early], predictions[:early.height])

    def cohort(mask, errors=error):
        return {"n": int(np.sum(mask)), "mae": float(errors[mask].mean())}

    earliest = {}
    for group, when in train.select("location_group", "available_on").iter_rows():
        earliest.setdefault(group, when)
    seen = np.array([group in earliest and earliest[group] <= when
                     for group, when in test.select("location_group", "trade_date").iter_rows()])
    print(json.dumps({
        "record_id_overlap": 0,
        "fully_blinded_prices": {"n": test.height, "own_mae": float(error.mean()),
                                 "common_mae": float(error[common].mean())},
        "per_prediction_invariance": {"n_targets": early.height,
                                      "unavailable_2022_labels_changed": revised_train.filter(
                                          pl.col("available_on") > early_end).height},
        "same_position_under_visibility": cohort(seen),
        "first_time_position": cohort(~seen),
    }, ensure_ascii=False), flush=True)

    # From April onward the whole 2022 pool is visible. Hold the test set constant.
    from_april = test.filter(pl.col("trade_date") >= date(2023, 4, 1))
    assert train["available_on"].max() <= from_april["trade_date"].min()

    def matrix(rows, coords):
        base = np.array([features(row) for row in rows.iter_rows(named=True)])
        return np.column_stack([base, rows.select("x", "y").to_numpy()]) if coords else base

    def fit(X, y, X_test):
        model = ExtraTreesRegressor(n_estimators=100, random_state=0, n_jobs=1)
        model.fit(X, y)
        return np.array([np.exp(val) * 10000 for val in model.predict(X_test)])

    train_x, test_x = matrix(train, True), matrix(from_april, True)
    train_y = np.log(train["price_wan_ping"].to_numpy())
    april_truth = from_april["price_wan_ping"].to_numpy() * 10000
    normal = fit(train_x, train_y, test_x)
    np.testing.assert_allclose(normal, predictions[-from_april.height:], atol=1e-8, rtol=1e-12)
    no_xy = fit(train_x[:, :-2], train_y, test_x[:, :-2])

    def spatial_fold(row):
        x, y = np.floor(row / BLOCK_M).astype(int)
        return hashlib.sha256(f"{x},{y}".encode()).digest()[0] % HOLDOUT_MOD

    train_folds = np.array([spatial_fold(row) for row in train_x[:, -2:]])
    test_folds = np.array([spatial_fold(row) for row in test_x[:, -2:]])
    blocked = np.full(from_april.height, np.nan)
    for fold in range(HOLDOUT_MOD):
        keep, holdout = train_folds != fold, test_folds == fold
        assert set(map(spatial_fold, train_x[keep, -2:])).isdisjoint(test_folds[holdout])
        blocked[holdout] = fit(train_x[keep], train_y[keep], test_x[holdout])
    assert np.all(np.isfinite(blocked))
    print(json.dumps({
        "april_to_december_n": from_april.height,
        "xy_mae": float(np.mean(np.abs(normal - april_truth))),
        "without_xy_mae": float(np.mean(np.abs(no_xy - april_truth))),
        "held_out_2km_blocks_mae": float(np.mean(np.abs(blocked - april_truth))),
        "spatial_folds": HOLDOUT_MOD,
    }, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
