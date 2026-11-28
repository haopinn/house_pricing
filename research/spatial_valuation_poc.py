"""Region-level kernel / ordinary-kriging residual POC for Taipei metro.

No transaction coordinates are available. The spatial support locations here
are centroids of dissolved administrative-area polygons, used ONLY to model
aggregated district residuals. They must never be interpreted as property
locations or used to produce a within-district price surface.

Run from the project root after creating the isolated environment described in
spatial_valuation_poc.md::

    OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 \
      /tmp/house-pricing-spatial-poc/bin/python research/spatial_valuation_poc.py

The script never writes addresses, transaction-level predictions, or geometry.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import date
import hashlib
import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd
import polars as pl
from scipy.optimize import least_squares
from scipy.spatial.distance import cdist, pdist, squareform
from shapely import from_wkb, union_all
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import ExtraTreesRegressor
from sklearn.impute import SimpleImputer
from sklearn.linear_model import Ridge
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from research.baseline_valuation_poc import (  # noqa: E402
    DATA_ROOT,
    PING_PER_SQM,
    PUBLICATION_LAG_MONTHS,
    prepare_data,
    shift_month,
)

BOUNDARY_DIR = ROOT / "data/reference/nlsc/village_boundaries/1150817-39a62d1208a8"
BOUNDARY_PATH = BOUNDARY_DIR / "villages-epsg3826.parquet"
REGION = ("臺北市", "新北市")
OUTER_MONTHS = tuple(date(2026, month, 1) for month in range(3, 9))
CALIBRATION_MONTHS = 6
# Fixed before this test; these are not optimized on the final holdouts.
SPATIAL_BANDWIDTH_KM = 10.0
TIME_BANDWIDTH_MONTHS = 6.0
KERNEL_MAX_DISTANCE_KM = 30.0
MIN_GROUP_ROWS = 5
MIN_KERNEL_ROWS = 20
VARIOGRAM_BINS_KM = np.array([0, 5, 10, 20, 40, 80, 160], dtype=float)
FEATURES_NUMERIC = ["area_sqm", "age_years", "age_missing", "bedrooms", "month_index", "month_of_year"]
SEED = 20261124


def check_single_snapshots(data_root: Path = DATA_ROOT) -> dict[str, str]:
    """Fail closed if a season has multiple snapshots or duplicate season IDs."""
    paths = sorted(data_root.glob("season=*/sha256-*/main.parquet"))
    if not paths:
        raise FileNotFoundError(f"No historical main.parquet under {data_root}")
    by_season: dict[str, list[Path]] = {}
    for path in paths:
        by_season.setdefault(path.parent.parent.name, []).append(path)
    ambiguous = {season: len(files) for season, files in by_season.items() if len(files) != 1}
    if ambiguous:
        raise ValueError(f"Select exactly one snapshot per season before modeling: {ambiguous}")
    return {season: files[0].parent.name for season, files in by_season.items()}


def district_key(county: str, town: str) -> str:
    """Match official county + township names, not name alone."""
    return f"{county.strip().replace('台', '臺')}|{town.strip().replace('台', '臺')}"


def load_district_supports() -> tuple[pd.DataFrame, str]:
    """Dissolve NLSC villages into boroughs and use centroids only as area support."""
    manifest = json.loads((BOUNDARY_DIR / "manifest.json").read_text())
    if manifest["crs"] != "EPSG:3826":
        raise ValueError(f"Expected EPSG:3826, got {manifest['crs']}")
    digest = hashlib.sha256(BOUNDARY_PATH.read_bytes()).hexdigest()
    expected = manifest["files"][BOUNDARY_PATH.name]["sha256"]
    if digest != expected:
        raise ValueError("Boundary GeoParquet hash does not match the recorded snapshot")
    villages = (
        pl.scan_parquet(BOUNDARY_PATH)
        .filter(pl.col("COUNTYNAME").is_in(REGION))
        .select(["COUNTYNAME", "TOWNNAME", "TOWNCODE", "geometry"])
        .collect()
    )
    grouped: dict[str, dict[str, object]] = {}
    for county, town, code, geometry in villages.iter_rows():
        if not all((county, town, code, geometry)):
            raise ValueError("Null administrative key or geometry in selected boundary layer")
        key = district_key(county, town)
        group = grouped.setdefault(key, {"code": code, "geometries": []})
        if group["code"] != code:
            raise ValueError(f"Ambiguous NLSC district name: {key}")
        group["geometries"].append(from_wkb(geometry))
    rows = []
    for key, group in grouped.items():
        geometry = union_all(group["geometries"])
        if geometry.is_empty or not geometry.is_valid:
            raise ValueError(f"Invalid dissolved administrative geometry: {key}")
        point = geometry.centroid
        rows.append({"district": key, "x_km": point.x / 1000, "y_km": point.y / 1000})
    supports = pd.DataFrame(rows).sort_values("district").reset_index(drop=True)
    if supports["district"].duplicated().any():
        raise ValueError("District boundary keys are not unique")
    return supports, digest


def prepare_region() -> tuple[pd.DataFrame, dict[str, object]]:
    snapshots = check_single_snapshots()
    raw, bad_dates = prepare_data()
    raw = raw.filter(pl.col("county").is_in(list(REGION)))
    raw = raw.with_columns(
        pl.when(pl.col("age_band") >= 0)
        .then(pl.col("age_years_raw").cast(pl.Float64))
        .otherwise(None)
        .alias("age_years"),
        (pl.col("age_band") < 0).cast(pl.Int8).alias("age_missing"),
        ((pl.col("trade_date").dt.year() - 2023) * 12 + pl.col("trade_date").dt.month() - 1)
        .cast(pl.Int32)
        .alias("month_index"),
        pl.col("trade_date").dt.month().cast(pl.Int8).alias("month_of_year"),
    )
    cols = ["county", "township", "trade_date", "trade_month", "unit_price"] + FEATURES_NUMERIC
    df = pd.DataFrame(raw.select(cols).to_dict(as_series=False))
    df["trade_date"] = pd.to_datetime(df["trade_date"])
    df["trade_month"] = pd.to_datetime(df["trade_month"])
    df["district"] = [district_key(c, t) for c, t in zip(df["county"], df["township"])]
    df = df.sort_values(["trade_date", "district"], kind="mergesort").reset_index(drop=True)
    return df, {"snapshots": snapshots, "unparsed_eligible_dates_national": int(bad_dates)}


def cutoff_for(month: date | pd.Timestamp) -> pd.Timestamp:
    month_start = pd.Timestamp(month).date().replace(day=1)
    return pd.Timestamp(shift_month(month_start, -PUBLICATION_LAG_MONTHS))


def historical_rows(frame: pd.DataFrame, month: date | pd.Timestamp) -> pd.DataFrame:
    return frame.loc[frame["trade_date"] < cutoff_for(month)].copy()


def make_model(include_district: bool = False, tree: bool = False) -> Pipeline:
    cats = ["county", "district"] if include_district else ["county"]
    numeric_steps = [("impute", SimpleImputer(strategy="median", add_indicator=False))]
    if not tree:
        numeric_steps.append(("scale", StandardScaler()))
    preprocessor = ColumnTransformer(
        [
            ("numeric", Pipeline(numeric_steps), FEATURES_NUMERIC),
            ("location", OneHotEncoder(handle_unknown="ignore"), cats),
        ],
        remainder="drop",
    )
    estimator = (
        ExtraTreesRegressor(n_estimators=100, random_state=SEED, n_jobs=1)
        if tree
        else Ridge(alpha=10.0)
    )
    return Pipeline([("preprocess", preprocessor), ("model", estimator)])


def chronological_residuals(frame: pd.DataFrame, cutoff: pd.Timestamp) -> pd.DataFrame:
    """Get residuals for preceding 6 eligible months using strictly prior fits.

    Each validation month M uses only transactions strictly before M - 3 months.
    All calibration labels are earlier than the outer information cutoff.
    """
    rows = []
    cutoff_month = cutoff.date().replace(day=1)
    for offset in range(CALIBRATION_MONTHS, 0, -1):
        month = pd.Timestamp(shift_month(cutoff_month, -offset))
        future_month = pd.Timestamp(shift_month(month.date(), 1))
        valid = frame.loc[(frame["trade_date"] >= month) & (frame["trade_date"] < future_month)]
        train = historical_rows(frame, month)
        if valid.empty or train.empty:
            continue
        if not (train["trade_date"].max() < cutoff_for(month) and valid["trade_date"].max() < cutoff):
            raise AssertionError("Calibration crossed a time boundary")
        model = make_model()
        model.fit(train, train["unit_price"])
        rows.append(pd.DataFrame({
            "district": valid["district"].to_numpy(),
            "month_index": valid["month_index"].to_numpy(),
            "residual": valid["unit_price"].to_numpy() - model.predict(valid),
        }))
    if not rows:
        raise ValueError("No valid out-of-fold residuals are available")
    return pd.concat(rows, ignore_index=True)


def grouped_residuals(residuals: pd.DataFrame, supports: pd.DataFrame) -> pd.DataFrame:
    """One district-month mean and count per aggregate; no transaction points."""
    grouped = (
        residuals.groupby(["district", "month_index"], as_index=False)
        .agg(residual=("residual", "mean"), n=("residual", "size"))
        .query("n >= @MIN_GROUP_ROWS")
    )
    merged = grouped.merge(supports, on="district", how="inner", validate="many_to_one")
    if merged.empty:
        raise ValueError("No eligible district-month residual groups with boundary support")
    return merged


def kernel_corrections(
    groups: pd.DataFrame,
    supports: pd.DataFrame,
    month_index: int,
    time_weighted: bool,
) -> tuple[pd.Series, dict[str, object]]:
    """Nadaraya-Watson over district-month residual aggregates with bounded support."""
    distances = cdist(supports[["x_km", "y_km"]], groups[["x_km", "y_km"]])
    age = month_index - groups["month_index"].to_numpy()
    if (age <= 0).any():
        raise AssertionError("Kernel includes same-month or future residuals")
    weights = np.exp(-distances / SPATIAL_BANDWIDTH_KM) * groups["n"].to_numpy()[None, :]
    weights[distances > KERNEL_MAX_DISTANCE_KM] = 0.0
    if time_weighted:
        weights *= np.exp(-age / TIME_BANDWIDTH_MONTHS)[None, :]
    row_count = ((distances <= KERNEL_MAX_DISTANCE_KM) * groups["n"].to_numpy()[None, :]).sum(axis=1)
    denominator = weights.sum(axis=1)
    valid = (denominator > 0) & (row_count >= MIN_KERNEL_ROWS)
    prediction = np.full(len(supports), np.nan)
    prediction[valid] = (weights[valid] @ groups["residual"].to_numpy()) / denominator[valid]
    effective = np.zeros(len(supports))
    denom_sq = np.square(weights).sum(axis=1)
    np.divide(denominator**2, denom_sq, out=effective, where=denom_sq > 0)
    return pd.Series(prediction, index=supports["district"]), {
        "districts_with_kernel": int(valid.sum()),
        "districts_without_kernel": int((~valid).sum()),
        "median_effective_district_month_groups": float(np.median(effective[valid])) if valid.any() else None,
    }


def district_residual_means(groups: pd.DataFrame) -> pd.DataFrame:
    """Aggregate six months to one residual per district for spatial kriging."""
    out = groups.assign(weighted=groups["residual"] * groups["n"])
    out = out.groupby("district", as_index=False).agg(
        weighted=("weighted", "sum"), n=("n", "sum"), x_km=("x_km", "first"), y_km=("y_km", "first")
    )
    out["residual"] = out["weighted"] / out["n"]
    return out.drop(columns="weighted")


def fit_exponential_variogram(means: pd.DataFrame) -> tuple[dict[str, float], list[dict[str, object]]]:
    """Fit γ(h)=nugget+sill*(1-exp(-h/range)) to binned district means."""
    if len(means) < 5:
        raise ValueError("At least five district residual means required for variogram")
    distances = pdist(means[["x_km", "y_km"]].to_numpy(dtype=float))
    semivariance = 0.5 * np.square(pdist(means[["residual"]].to_numpy(dtype=float)))
    records = []
    for left, right in zip(VARIOGRAM_BINS_KM[:-1], VARIOGRAM_BINS_KM[1:]):
        mask = (distances >= left) & (distances < right)
        records.append({
            "km": f"{left:g}-{right:g}",
            "pairs": int(mask.sum()),
            "mean_distance": float(distances[mask].mean()) if mask.any() else None,
            "semivariance": float(semivariance[mask].mean()) if mask.any() else None,
        })
    populated = [r for r in records if r["pairs"] >= 3]
    if len(populated) < 3:
        raise ValueError("Fewer than three variogram bins contain at least three pairs")
    h = np.array([r["mean_distance"] for r in populated])
    gamma = np.array([r["semivariance"] for r in populated])
    scale = max(float(np.mean(gamma)), 1.0)
    weights = np.sqrt(np.array([r["pairs"] for r in populated], dtype=float))
    weights /= weights.max()

    def residual(params):
        nugget, sill, range_km = params
        fitted = nugget + sill * (-np.expm1(-h / range_km))
        return weights * (fitted - gamma) / scale

    fitted = least_squares(
        residual,
        x0=[scale * 0.2, scale * 0.8, 15.0],
        bounds=([1e-6, 1e-6, 1.0], [scale * 10 + 1, scale * 10 + 1, 160.0]),
        max_nfev=1000,
    )
    if not fitted.success or not np.isfinite(fitted.x).all():
        raise ValueError(f"Variogram optimization failed: {fitted.message}")
    nugget, sill, range_km = (float(x) for x in fitted.x)
    return {"nugget": nugget, "partial_sill": sill, "range_km": range_km}, records


def ordinary_kriging_corrections(
    means: pd.DataFrame, supports: pd.DataFrame, params: dict[str, float]
) -> pd.Series:
    """Ordinary kriging of district mean residuals with fitted exponential covariance."""
    xy = means[["x_km", "y_km"]].to_numpy(dtype=float)
    targets = supports[["x_km", "y_km"]].to_numpy(dtype=float)
    sill, nugget, range_km = params["partial_sill"], params["nugget"], params["range_km"]
    covariance = sill * np.exp(-squareform(pdist(xy)) / range_km)
    covariance.flat[:: len(means) + 1] += nugget + max(sill, 1.0) * 1e-10
    # Ordinary kriging enforces weights summing to one via the final row/column.
    matrix = np.empty((len(means) + 1, len(means) + 1))
    matrix[:-1, :-1] = covariance
    matrix[-1, :-1] = 1
    matrix[:-1, -1] = 1
    matrix[-1, -1] = 0
    rhs = np.vstack([sill * np.exp(-cdist(xy, targets) / range_km), np.ones(len(targets))])
    solution = np.linalg.solve(matrix, rhs)
    if not np.isfinite(solution).all() or not np.allclose(solution[:-1].sum(axis=0), 1.0):
        raise ValueError("Ordinary kriging produced invalid weights")
    prediction = means["residual"].to_numpy() @ solution[:-1]
    # Do not silently extrapolate to a district with no nearby residual support.
    # Distances are between district supports, not distances to any property.
    distances = cdist(targets, xy)
    nearby_count = ((distances <= KERNEL_MAX_DISTANCE_KM) * means["n"].to_numpy()[None, :]).sum(axis=1)
    prediction[nearby_count < MIN_KERNEL_ROWS] = np.nan
    return pd.Series(prediction, index=supports["district"])


def metric_dict(actual: np.ndarray, predicted: np.ndarray) -> dict[str, float | int]:
    error = (np.asarray(predicted) - np.asarray(actual)) * PING_PER_SQM
    return {
        "n": int(len(error)),
        "mae_ping": float(np.abs(error).mean()),
        "median_ae_ping": float(np.median(np.abs(error))),
        "bias_ping": float(error.mean()),
    }


def run_experiment() -> dict[str, object]:
    frame, source = prepare_region()
    supports, boundary_sha = load_district_supports()
    support_keys = set(supports["district"])
    within_domain = frame["district"].isin(support_keys)
    domain_unmatched = frame.loc[~within_domain, "district"].value_counts().to_dict()
    # Do not silently discard unmapped records. Every model predicts all outer
    # test rows; unsupported spatial corrections fall back to the same hedonic.
    monthly = []
    accumulated: dict[str, list[tuple[np.ndarray, np.ndarray]]] = {}
    support_test_counts = {"total": 0, "matched": 0, "kernel_fallback": 0, "kriging_fallback": 0}
    for month in OUTER_MONTHS:
        test = frame.loc[frame["trade_month"] == pd.Timestamp(month)].copy()
        train = historical_rows(frame, month)
        if test.empty or train.empty:
            raise ValueError(f"Empty train/test for {month}")
        cutoff = cutoff_for(month)
        calibration = chronological_residuals(train, cutoff)
        groups = grouped_residuals(calibration, supports)
        means = district_residual_means(groups)
        variogram, bins = fit_exponential_variogram(means)
        month_index = (month.year - 2023) * 12 + month.month - 1
        kernel_space, kernel_info = kernel_corrections(groups, supports, month_index, False)
        kernel_time, time_info = kernel_corrections(groups, supports, month_index, True)
        kriging = ordinary_kriging_corrections(means, supports, variogram)

        base = make_model()
        base.fit(train, train["unit_price"])
        base_pred = base.predict(test)
        ridge_district = make_model(include_district=True)
        ridge_district.fit(train, train["unit_price"])
        trees = make_model(include_district=True, tree=True)
        trees.fit(train, train["unit_price"])
        predictions = {
            "hedonic_ridge": base_pred,
            "ridge_district": ridge_district.predict(test),
            "extra_trees_district": trees.predict(test),
            "hedonic_kernel_space": base_pred + test["district"].map(kernel_space).fillna(0).to_numpy(),
            "hedonic_kernel_spacetime": base_pred + test["district"].map(kernel_time).fillna(0).to_numpy(),
            "hedonic_ordinary_kriging": base_pred + test["district"].map(kriging).fillna(0).to_numpy(),
        }
        actual = test["unit_price"].to_numpy()
        for name, prediction in predictions.items():
            if not np.isfinite(prediction).all():
                raise ValueError(f"Non-finite prediction for {name} at {month}")
            accumulated.setdefault(name, []).append((actual, prediction))
        mapped = test["district"].isin(support_keys)
        kernel_fallback = test["district"].map(kernel_time).isna()
        kriging_fallback = test["district"].map(kriging).isna()
        support_test_counts["total"] += len(test)
        support_test_counts["matched"] += int(mapped.sum())
        support_test_counts["kernel_fallback"] += int(kernel_fallback.sum())
        support_test_counts["kriging_fallback"] += int(kriging_fallback.sum())
        monthly.append({
            "month": month.isoformat(),
            "train_rows": len(train),
            "test_rows": len(test),
            "eligible_before": cutoff.date().isoformat(),
            "calibration_rows": len(calibration),
            "calibration_district_months": len(groups),
            "calibration_districts": len(means),
            "kernel_space_support": kernel_info,
            "kernel_spacetime_support": time_info,
            "variogram": variogram,
            "variogram_bins": bins,
            "metrics": {key: metric_dict(actual, value) for key, value in predictions.items()},
        })
        print(f"{month}: train={len(train)} test={len(test)} residuals={len(calibration)} "
              f"districts={len(means)} range={variogram['range_km']:.1f}km "
              + " ".join(f"{key}={metric_dict(actual, value)['mae_ping']:.0f}" for key, value in predictions.items()),
              flush=True)
    overall = {}
    for name, pieces in accumulated.items():
        actual = np.concatenate([part[0] for part in pieces])
        prediction = np.concatenate([part[1] for part in pieces])
        overall[name] = metric_dict(actual, prediction)
    return {
        "configuration": {
            "region": list(REGION), "cohort_rows": len(frame), "test_months": [d.isoformat() for d in OUTER_MONTHS],
            "lag_months": PUBLICATION_LAG_MONTHS, "calibration_months": CALIBRATION_MONTHS,
            "spatial_bandwidth_km": SPATIAL_BANDWIDTH_KM, "time_bandwidth_months": TIME_BANDWIDTH_MONTHS,
            "kernel_max_distance_km": KERNEL_MAX_DISTANCE_KM, "min_group_rows": MIN_GROUP_ROWS,
            "min_kernel_rows": MIN_KERNEL_ROWS, "spatial_support": "dissolved administrative polygon centroids, not transaction locations",
            "boundary_sha256": boundary_sha, "source": source,
        },
        "boundary_coverage": {"total_districts": len(supports), "cohort_unmatched": domain_unmatched, **support_test_counts},
        "overall": overall,
        "months": monthly,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summary-json", type=Path, help="Write aggregate-only metrics to a specified file")
    args = parser.parse_args()
    result = run_experiment()
    print("\nPooled metrics (TWD/ping; lower MAE is better):")
    for name, metrics in result["overall"].items():
        print(f"  {name:28s} n={metrics['n']:5d} MAE={metrics['mae_ping']:10,.0f} "
              f"median_AE={metrics['median_ae_ping']:10,.0f} bias={metrics['bias_ping']:10,.0f}")
    print("Boundary/support coverage:", result["boundary_coverage"])
    if args.summary_json:
        args.summary_json.parent.mkdir(parents=True, exist_ok=True)
        args.summary_json.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
        print(f"Wrote aggregate-only summary: {args.summary_json}")


if __name__ == "__main__":
    main()
