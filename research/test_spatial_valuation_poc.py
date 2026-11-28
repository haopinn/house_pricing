"""Focused synthetic tests; run with the isolated spatial POC environment."""
from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

from research import spatial_valuation_poc as poc


class SpatialPocTests(unittest.TestCase):
    def test_snapshot_selection_refuses_ambiguous_season(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for snapshot in ("sha256-one", "sha256-two"):
                target = root / "season=113S1" / snapshot / "main.parquet"
                target.parent.mkdir(parents=True)
                target.touch()
            with self.assertRaisesRegex(ValueError, "exactly one snapshot"):
                poc.check_single_snapshots(root)

    def test_outer_and_calibration_cutoffs_are_strict(self):
        months = pd.date_range("2023-01-01", "2025-09-01", freq="MS")
        frame = pd.DataFrame({
            "trade_date": months,
            "district": ["A"] * len(months),
            "month_index": np.arange(len(months)),
            "unit_price": np.arange(len(months), dtype=float) + 100,
        })
        seen_training_dates = []

        class SpyModel:
            def fit(self, x, y):
                seen_training_dates.append(x["trade_date"].copy())
                return self

            def predict(self, x):
                return np.full(len(x), 100.0)

        outer = date(2025, 9, 1)
        eligible = poc.historical_rows(frame, outer)
        self.assertEqual(eligible["trade_date"].max(), pd.Timestamp("2025-05-01"))
        cutoff = poc.cutoff_for(outer)
        with patch.object(poc, "make_model", return_value=SpyModel()):
            residuals = poc.chronological_residuals(eligible, cutoff)
        self.assertEqual(len(residuals), 6)
        for offset, fit_dates in zip(range(6, 0, -1), seen_training_dates):
            valid_month = poc.shift_month(cutoff.date(), -offset)
            self.assertTrue((fit_dates < poc.cutoff_for(valid_month)).all())

    def test_kernel_constant_field_and_far_away_fallback(self):
        groups = pd.DataFrame({
            "district": ["a", "b"],
            "month_index": [10, 11],
            "residual": [100.0, 100.0],
            "n": [15, 15],
            "x_km": [0.0, 5.0],
            "y_km": [0.0, 0.0],
        })
        supports = pd.DataFrame({
            "district": ["near", "far"],
            "x_km": [2.0, 100.0],
            "y_km": [0.0, 0.0],
        })
        for time_weighted in (False, True):
            result, info = poc.kernel_corrections(groups, supports, 15, time_weighted)
            self.assertAlmostEqual(result["near"], 100.0)
            self.assertTrue(np.isnan(result["far"]))
            self.assertEqual(info["districts_without_kernel"], 1)
        for time_weighted in (False, True):
            with self.assertRaisesRegex(AssertionError, "future"):
                poc.kernel_corrections(groups, supports, 10, time_weighted)

    def test_ordinary_kriging_constant_field_and_support_fallback(self):
        means = pd.DataFrame({
            "district": ["a", "b", "c"],
            "residual": [100.0, 100.0, 100.0],
            "n": [10, 10, 10],
            "x_km": [0.0, 5.0, 10.0],
            "y_km": [0.0, 2.0, 0.0],
        })
        targets = pd.DataFrame({
            "district": ["near", "far"],
            "x_km": [2.0, 100.0],
            "y_km": [0.0, 0.0],
        })
        params = {"nugget": 10.0, "partial_sill": 50.0, "range_km": 8.0}
        result = poc.ordinary_kriging_corrections(means, targets, params)
        self.assertAlmostEqual(result["near"], 100.0)
        self.assertTrue(np.isnan(result["far"]))

    def test_variogram_has_pair_counts_and_positive_parameters(self):
        rng = np.random.default_rng(42)
        means = pd.DataFrame({
            "x_km": np.arange(15, dtype=float) * 3,
            "y_km": np.zeros(15),
            "residual": rng.normal(size=15) * 100 + np.arange(15) * 10,
        })
        params, bins = poc.fit_exponential_variogram(means)
        self.assertEqual(sum(b["pairs"] for b in bins), 15 * 14 // 2)
        self.assertTrue(all(value > 0 for value in params.values()))
        self.assertTrue(1 <= params["range_km"] <= 160)

    def test_regression_pipeline_never_uses_target_as_feature(self):
        frame = pd.DataFrame({
            "county": ["A"] * 8,
            "district": ["A|x", "A|y"] * 4,
            "area_sqm": [20, 40, 30, 50, 60, 70, 50, 40],
            "age_years": [10, 5, 20, 30, 5, 10, None, 20],
            "age_missing": [0, 0, 0, 0, 0, 0, 1, 0],
            "bedrooms": [1, 2, 1, 3, 3, 4, 2, 2],
            "month_index": list(range(8)),
            "month_of_year": list(range(1, 9)),
            "unit_price": np.arange(8) * 1000.0,
        })
        for include_district in (False, True):
            model = poc.make_model(include_district=include_district)
            model.fit(frame, frame["unit_price"])
            other = frame.copy()
            other["unit_price"] += 1e12
            np.testing.assert_allclose(model.predict(frame), model.predict(other))

    def test_kernel_uses_aggregated_district_months_only(self):
        residuals = pd.DataFrame({
            "district": ["A"] * 5 + ["B"] * 4,
            "month_index": [1] * 9,
            "residual": [2.0] * 5 + [500.0] * 4,
        })
        supports = pd.DataFrame({"district": ["A", "B"], "x_km": [0, 1], "y_km": [0, 0]})
        grouped = poc.grouped_residuals(residuals, supports)
        self.assertEqual(len(grouped), 1)
        self.assertEqual(grouped.iloc[0]["district"], "A")
        self.assertEqual(grouped.iloc[0]["n"], 5)
        self.assertEqual(grouped.iloc[0]["residual"], 2)


if __name__ == "__main__":
    unittest.main()
