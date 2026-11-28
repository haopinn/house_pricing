"""PyCaret regression comparison with month-based validation and a 3-month gap.

Run only in the isolated PyCaret environment, from the project root:
    /tmp/house-pricing-pycaret-3.3.2/bin/python research/pycaret_ml_poc.py

No project dependency files are changed. The script imports the existing
comparable-sales baseline and compares it with PyCaret point-regression models.
"""

from __future__ import annotations

import os
import sys
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import polars as pl

ROOT = Path(__file__).resolve().parents[1]
PYCARET_TMP = Path("/tmp/house-pricing-pycaret-3.3.2")
sys.path.insert(0, str(ROOT))
# PyCaret emits diagnostic logs relative to the current working directory even
# when its system_log option is disabled; keep those artifacts out of the repo.
os.chdir(PYCARET_TMP)

from research.baseline_valuation_poc import (  # noqa: E402
    MIN_COMPARABLES,
    PING_PER_SQM,
    PROPERTY_TIERS,
    PUBLICATION_LAG_MONTHS,
    TEST_MONTH_COUNT,
    predict_month as comparable_predict_month,
    prepare_data,
    shift_month,
)

from pycaret.regression import RegressionExperiment  # noqa: E402

SEED = 20261124
MODEL_IDS = ["ridge", "et", "lightgbm"]
FEATURE_COLUMNS = [
    "county",
    "township",
    "area_sqm",
    "age_years",
    "age_missing",
    "bedrooms",
    "month_index",
    "month_of_year",
]
CATEGORICAL_FEATURES = ["county", "township"]
NUMERIC_FEATURES = [
    "area_sqm",
    "age_years",
    "age_missing",
    "bedrooms",
    "month_index",
    "month_of_year",
]


class PrecomputedLaggedMonthCV:
    """Sklearn-compatible splitter using explicit month blocks and a time gap."""

    def __init__(self, folds: list[tuple[np.ndarray, np.ndarray]]) -> None:
        if len(folds) < 2:
            raise ValueError("At least two month-based CV folds are required")
        self.folds = folds

    def get_n_splits(self, X=None, y=None, groups=None) -> int:
        return len(self.folds)

    def split(self, X, y=None, groups=None):
        n_rows = len(X)
        for train_indices, validation_indices in self.folds:
            if not len(train_indices) or not len(validation_indices):
                raise ValueError("A time-CV fold has an empty train or validation set")
            if max(train_indices) >= n_rows or max(validation_indices) >= n_rows:
                raise ValueError("A time-CV index exceeds the training data length")
            yield train_indices, validation_indices


def make_cv(train_frame: pd.DataFrame) -> PrecomputedLaggedMonthCV:
    """Use the final six train months in three rolling 2-month validation blocks."""
    months = sorted(pd.unique(train_frame["_trade_month"]))
    if len(months) < 12:
        raise ValueError(f"Not enough distinct training months for CV: {len(months)}")
    validation_months = months[-6:]
    folds: list[tuple[np.ndarray, np.ndarray]] = []
    for offset in (0, 2, 4):
        block = validation_months[offset : offset + 2]
        block_start = pd.Timestamp(block[0]).date()
        cutoff = shift_month(block_start, -PUBLICATION_LAG_MONTHS)
        train_mask = train_frame["_trade_date"] < pd.Timestamp(cutoff)
        valid_mask = train_frame["_trade_month"].isin(block)
        folds.append(
            (
                np.flatnonzero(train_mask.to_numpy()),
                np.flatnonzero(valid_mask.to_numpy()),
            )
        )
    return PrecomputedLaggedMonthCV(folds)


def model_frame(data: pl.DataFrame) -> pd.DataFrame:
    """Build model-only columns; no transaction IDs, addresses, or coordinates."""
    prepared = data.with_columns(
        pl.when(pl.col("age_band") >= 0)
        .then(pl.col("age_years_raw").cast(pl.Float64))
        .otherwise(None)
        .alias("age_years"),
        (pl.col("age_band") < 0).cast(pl.Int8).alias("age_missing"),
        (
            (pl.col("trade_date").dt.year() - 2023) * 12
            + pl.col("trade_date").dt.month()
            - 1
        ).cast(pl.Int32).alias("month_index"),
        pl.col("trade_date").dt.month().cast(pl.Int8).alias("month_of_year"),
    ).sort(["trade_date", "source_season"])

    return pd.DataFrame(
        {
            "county": prepared.get_column("county").to_list(),
            "township": prepared.get_column("township").to_list(),
            "area_sqm": prepared.get_column("area_sqm").to_list(),
            "age_years": prepared.get_column("age_years").to_list(),
            "age_missing": prepared.get_column("age_missing").to_list(),
            "bedrooms": prepared.get_column("bedrooms").to_list(),
            "month_index": prepared.get_column("month_index").to_list(),
            "month_of_year": prepared.get_column("month_of_year").to_list(),
            "unit_price": prepared.get_column("unit_price").to_list(),
            "_trade_date": pd.to_datetime(prepared.get_column("trade_date").to_list()),
            "_trade_month": pd.to_datetime(prepared.get_column("trade_month").to_list()),
        }
    )


def model_only(frame: pd.DataFrame) -> pd.DataFrame:
    return frame[FEATURE_COLUMNS + ["unit_price"]].reset_index(drop=True)


def metrics(actual: np.ndarray, prediction: np.ndarray) -> dict[str, float | int]:
    error = prediction - actual
    absolute_error = np.abs(error)
    return {
        "n": int(len(actual)),
        "MAE_per_ping": float(absolute_error.mean() * PING_PER_SQM),
        "median_AE_per_ping": float(np.median(absolute_error) * PING_PER_SQM),
        "bias_per_ping": float(error.mean() * PING_PER_SQM),
    }


def main() -> None:
    data, unparsed_dates = prepare_data()
    test_months = sorted(data.get_column("trade_month").unique().to_list())[-TEST_MONTH_COUNT:]
    result_rows: list[dict[str, object]] = []
    all_actual: list[np.ndarray] = []
    all_prediction: list[np.ndarray] = []

    print("PyCaret 3.3.2 point-regression experiment; isolated Python 3.11 environment")
    print(f"Cohort: {data.height:,} rows; outer test months: {test_months[0]} to {test_months[-1]}")
    print(f"Unparsed otherwise-eligible transaction dates excluded: {unparsed_dates}")
    print(f"Models: {', '.join(MODEL_IDS)}; no experiment logger; single-process CPU.")
    print("Outer and inner CV folds both use a 3-month information gap.")

    for test_month in test_months:
        cutoff = shift_month(test_month, -PUBLICATION_LAG_MONTHS)
        train_raw = data.filter(pl.col("trade_date") < cutoff)
        test_raw = data.filter(pl.col("trade_month") == test_month)
        train_meta = model_frame(train_raw)
        test_meta = model_frame(test_raw)
        cv = make_cv(train_meta)
        train_pd = model_only(train_meta)
        test_pd = model_only(test_meta)

        experiment = RegressionExperiment()
        experiment.setup(
            data=train_pd,
            target="unit_price",
            test_data=test_pd,
            index=False,
            categorical_features=CATEGORICAL_FEATURES,
            numeric_features=NUMERIC_FEATURES,
            numeric_imputation="median",
            categorical_imputation="mode",
            fold_strategy=cv,
            session_id=SEED,
            n_jobs=1,
            data_split_shuffle=False,
            html=False,
            verbose=False,
            system_log=False,
            log_experiment=False,
            memory=False,
        )
        best = experiment.compare_models(
            include=MODEL_IDS,
            sort="MAE",
            n_select=1,
            turbo=True,
            errors="raise",
            verbose=False,
        )
        leaderboard = experiment.pull()
        best_name = str(leaderboard.index[0]) if len(leaderboard.index) else type(best).__name__
        cv_mae = float(leaderboard.iloc[0]["MAE"]) if "MAE" in leaderboard.columns else float("nan")

        holdout = experiment.predict_model(best, verbose=False)
        if "prediction_label" not in holdout.columns:
            raise RuntimeError(f"No prediction_label returned for {test_month}: {holdout.columns.tolist()}")
        actual = holdout["unit_price"].to_numpy(dtype=float)
        prediction = holdout["prediction_label"].to_numpy(dtype=float)
        all_actual.append(actual)
        all_prediction.append(prediction)
        ml_metrics = metrics(actual, prediction)
        result_rows.append(
            {
                "month": str(test_month),
                "model": best_name,
                "train_n": len(train_pd),
                "test_n": ml_metrics["n"],
                "cv_MAE_per_ping": cv_mae * PING_PER_SQM,
                **ml_metrics,
            }
        )
        print(
            f"{test_month}: selected={best_name}; train={len(train_pd):,}; "
            f"test={ml_metrics['n']:,}; CV_MAE={cv_mae * PING_PER_SQM:,.0f}; "
            f"test_MAE={ml_metrics['MAE_per_ping']:,.0f} TWD/ping"
        )

    ml_results = pd.DataFrame(result_rows)
    print("\nPyCaret monthly results:")
    print(ml_results.to_string(index=False, float_format=lambda value: f"{value:,.2f}"))
    pooled_metrics = metrics(np.concatenate(all_actual), np.concatenate(all_prediction))
    print("\nPooled PyCaret test metrics:")
    print(pd.DataFrame([pooled_metrics]).to_string(index=False, float_format=lambda value: f"{value:,.2f}"))

    # Recompute the empirical comparable-sales baseline on the same six monthly
    # holdouts, with the exact same month-specific 3-month information cutoff.
    baseline_predictions: list[pl.DataFrame] = []
    for test_month in test_months:
        test_raw = data.filter(pl.col("trade_month") == test_month)
        train_raw = data.filter(pl.col("trade_month") < test_month)
        baseline_predictions.append(
            comparable_predict_month(test_raw, train_raw, PROPERTY_TIERS, "comparable_property")
        )
    baseline = pl.concat(baseline_predictions, how="vertical").filter(pl.col("pred_p50").is_not_null())
    baseline_metrics = metrics(
        baseline.get_column("unit_price").to_numpy(),
        baseline.get_column("pred_p50").to_numpy(),
    )
    improvement = 1 - pooled_metrics["MAE_per_ping"] / baseline_metrics["MAE_per_ping"]
    print(
        f"\nComparable-sales property baseline on same holdout: "
        f"n={baseline_metrics['n']:,}, MAE={baseline_metrics['MAE_per_ping']:,.0f}, "
        f"median AE={baseline_metrics['median_AE_per_ping']:,.0f} TWD/ping."
    )
    print(f"PyCaret MAE change vs comparable baseline: {improvement:.1%} lower.")
    print("This is a point-estimate comparison only; PyCaret models do not provide calibrated P10/P90 here.")
    print(f"Minimum comparable count used by that baseline: {MIN_COMPARABLES}.")
    print(f"PyCaret diagnostic logs, if emitted, are confined to {PYCARET_TMP}.")


if __name__ == "__main__":
    main()
