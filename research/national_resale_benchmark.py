"""Time the national Extra Trees and Ridge plus Kriging paths on a frozen snapshot."""
from bisect import bisect_right
from datetime import date
from pathlib import Path
import json
import sys
from time import perf_counter_ns
from unittest.mock import patch

import numpy as np
import polars as pl
from scipy.spatial import cKDTree

from research import national_resale_backtest as bt
from research.national_resale_model import _ridge_log, features


def main(snapshot: Path) -> None:
    frame, lineage = bt.load_snapshot(snapshot)
    published = json.loads((snapshot / "metrics.json").read_text())
    assert published["snapshot"] == lineage
    train = frame.filter(pl.col("trade_date").dt.year() == bt.TRAIN_YEAR).sort(["available_on", "record_key"])
    test = frame.filter(pl.col("trade_date").dt.year() == bt.TEST_YEAR).sort(["trade_date", "record_key"])
    clock = perf_counter_ns
    started = clock()
    pool = bt._Pool(train)
    pool_setup_ms = (clock() - started) / 1e6
    coords = np.column_stack([pool.xs, pool.ys])
    tree_ms = []
    for _ in range(7):
        start = clock()
        cKDTree(coords)
        tree_ms.append((clock() - start) / 1e6)
    counts = sorted({bisect_right(pool.available, d) for d in test["trade_date"].unique()})
    assert counts[-1] == train.height and len(counts) == published["fits"]["refits"]

    estimator = bt.ExtraTreesRegressor

    class TimedExtraTrees:
        def __init__(self, **kwargs):
            self.start = clock()
            self.model = estimator(**kwargs)

        def fit(self, X, y):
            self.model.fit(X, y)
            self.elapsed = clock() - self.start

        def predict(self, X):
            return self.model.predict(X)

    def time_fit(n):
        start = clock()
        fit = pool.fit(n)
        total = clock() - start
        assert fit["ridge"] is not None and fit["variogram"] is not None
        extra = fit["extra"].elapsed
        return fit, (extra / 1e6, (total - extra) / 1e6)

    with patch.object(bt, "ExtraTreesRegressor", TimedExtraTrees):
        time_fit(train.height)  # warm up
        replay = np.array([time_fit(n)[1] for n in counts])
        measurements = [time_fit(train.height) for _ in range(5)]
    fit = measurements[-1][0]
    train_ms = np.median([ms for _, ms in measurements], axis=0)
    trees = fit["extra"].model.estimators_
    print(json.dumps({
        "fit_rows": train.height,
        "fit_cutoffs": len(counts),
        "fit_ms_median_extra_ridge_kriging": train_ms.tolist(),
        "sum_replay_seconds_extra_ridge_kriging": (replay.sum(axis=0) / 1000).tolist(),
        "pool_setup_ms": pool_setup_ms,
        "index_only_ms_median": float(np.median(tree_ms)),
        "tree_depth_min_median_max": np.percentile([e.tree_.max_depth for e in trees], [0, 50, 100]).tolist(),
    }, ensure_ascii=False), flush=True)

    # From April onward the final 2022 fit applies throughout. Use the same targets in both paths.
    after = test.filter(pl.col("trade_date") >= date(2023, 4, 1)).select(bt.TARGET_COLUMNS).to_dicts()
    assert pool.available[-1] < date(2023, 4, 1)
    counts_per_target = [len(bt._neighbours(fit, row)[0]) for row in after]
    targets = [row for row, n in zip(after, counts_per_target) if n >= bt.MIN_LOCAL_SITES]
    support = [n for n in counts_per_target if n >= bt.MIN_LOCAL_SITES]
    expected = sum(v["common_n"] for month, v in published["thresholds"]["5"]["by_month"].items()
                   if month >= "2023-04")
    assert len(targets) == expected

    def extra_one(row):
        return bt._ntd(bt._extra_predictions(fit, [row])[0])

    def krige_one(row):
        base = _ridge_log(fit["ridge"], features(row))
        sites, _ = bt._neighbours(fit, row)
        if len(sites) < bt.MIN_LOCAL_SITES:
            return bt._ntd(base)
        value, reason = bt._kriging(fit, row, sites, fit["resid"][sites], base)
        assert reason is None
        return value

    def extra_batch(rows):
        return [bt._ntd(log_price) for log_price in bt._extra_predictions(fit, rows)]

    def krige_batch(rows):
        return [krige_one(row) for row in rows]

    # Verify both isolated paths against the original prediction entry point.
    for row in targets[:20]:
        extra_log = bt._extra_predictions(fit, [row])[0]
        reference = bt._record(fit, row, extra_log)
        assert extra_one(row) == reference["extra_trees"]
        assert krige_one(row) == reference["kriging"]

    sample = np.random.default_rng(0).choice(len(targets), 1024, replace=False)
    single_times = [[], []]
    single_methods = (extra_one, krige_one)
    for i, pos in enumerate(sample):
        for j in (0, 1) if i % 2 else (1, 0):
            start = clock()
            result = single_methods[j](targets[pos])
            single_times[j].append((clock() - start) / 1e6)
            assert result is not None

    batch_times = [[], []]
    batch_methods = (extra_batch, krige_batch)
    for func in batch_methods:
        func(targets[:200])
    for i in range(5):
        for j in (0, 1) if i % 2 else (1, 0):
            start = clock()
            predictions = batch_methods[j](targets)
            batch_times[j].append((clock() - start) / 1e6)
            assert len(predictions) == len(targets) and all(p is not None for p in predictions)

    print(json.dumps({
        "single_n": len(sample),
        "batch_n": len(targets),
        "single_p50_p95_ms_extra_ridge_kriging": [np.percentile(ms, [50,95]).tolist() for ms in single_times],
        "batch_ms_median_extra_ridge_kriging": [float(np.median(ms)) for ms in batch_times],
        "batch_rows_sec_extra_ridge_kriging": [len(targets) * 1000 / float(np.median(ms)) for ms in batch_times],
        "neighbors_p50_p95_max": np.percentile(support, [50,95,100]).tolist(),
        "kriging_candidates_fewer_than_five_after_april": len(after) - len(targets),
    }, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
