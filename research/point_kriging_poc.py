"""Point-level vs district-level regression kriging: cross-sectional interpolation POC.

NOT point-in-time: training folds contain same-period and later trades, so the results
cannot replace a valuation baseline. Writes aggregate metrics only (no addresses,
coordinates or per-transaction predictions). Report: research/point_kriging_poc.md
"""
from __future__ import annotations

import argparse
import hashlib
import json
import platform
import sys
from datetime import date
from importlib.metadata import version
from pathlib import Path

import numpy as np
import pandas as pd
import polars as pl
from pyproj import Transformer
from scipy.optimize import least_squares
from scipy.spatial import cKDTree
from scipy.spatial.distance import pdist
from sklearn.model_selection import KFold

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import research.baseline_valuation_poc as base  # noqa: E402
import research.spatial_valuation_poc as region  # noqa: E402
from scripts.geocode_moa_locations import STATE  # noqa: E402
from scripts.p0b_data import _matched_geocodes  # noqa: E402

SEASON = "season=112S1"
START, END_EXCLUSIVE = date(2022, 8, 1), date(2023, 4, 1)
BINS_KM = np.array([0, .05, .1, .25, .5, 1, 2, 3, 5, 7.5, 10, 15, 20.])
MIN_PAIRS = 30
NEIGHBOURS = 64
FOLDS = 10
SEEDS = (0, 1, 2)
BOOTSTRAPS = 4000
PAIRS = (("ridge+pointOK", "ridge+districtOK"), ("ridgeD+pointOK", "ET_district+xy"),
         ("ET_district+xy+pointOK", "ET_district+xy"))


def load() -> tuple[pd.DataFrame, dict]:
    # The shared cohort builder drops source keys and starts at 2023; widen it for this run only.
    base.REQUIRED_COLUMNS[:0] = ["source_release_id", "source_row_id"]
    base.START_DATE, base.END_DATE_EXCLUSIVE = START, END_EXCLUSIVE
    raw, _ = base.prepare_data()
    raw = raw.filter(pl.col("county").is_in(list(region.REGION)) & (pl.col("source_season") == SEASON))
    releases = sorted(raw["source_release_id"].unique().to_list())
    totals = dict(raw.group_by("county").len().rows())
    geo = pl.DataFrame(_matched_geocodes(STATE, releases),
                       schema=["source_release_id", "source_row_id", "lon", "lat"], orient="row")
    raw = raw.join(geo, on=["source_release_id", "source_row_id"], how="inner").sort("source_row_id")
    raw = raw.with_columns(
        pl.when(pl.col("age_band") >= 0).then(pl.col("age_years_raw").cast(pl.Float64)).otherwise(None)
        .alias("age_years"),
        (pl.col("age_band") < 0).cast(pl.Int8).alias("age_missing"),
        ((pl.col("trade_date").dt.year() - 2023) * 12 + pl.col("trade_date").dt.month() - 1).alias("month_index"),
        pl.col("trade_date").dt.month().alias("month_of_year"))
    fingerprint = hashlib.sha256(
        raw.select("source_row_id", "unit_price", "lon", "lat").write_csv().encode()).hexdigest()
    df = pd.DataFrame(raw.select(["county", "township", "unit_price", "lon", "lat"] + region.FEATURES_NUMERIC)
                      .to_dict(as_series=False))
    df["district"] = [region.district_key(c, t) for c, t in zip(df.county, df.township)]
    x, y = Transformer.from_crs(4326, 3826, always_xy=True).transform(df.lon.values, df.lat.values)
    df["px"], df["py"] = x / 1000, y / 1000
    meta = {"releases": releases, "input_sha256": fingerprint, "rows": len(df),
            "unique_coordinates": len(df[["px", "py"]].drop_duplicates()),
            "located_of_total": {c: [int((df.county == c).sum()), n] for c, n in sorted(totals.items())}}
    return df, meta


def variogram(xy: np.ndarray, residual: np.ndarray) -> np.ndarray:
    """Fit gamma(h) = nugget + sill * (1 - exp(-h / range)); returns (nugget, sill, range_km)."""
    h, gamma = pdist(xy), .5 * pdist(residual[:, None], "sqeuclidean")
    bins, size = np.digitize(h, BINS_KM) - 1, len(BINS_KM) - 1
    inside = bins < size
    count = np.bincount(bins[inside], minlength=size)
    ok = count >= MIN_PAIRS
    mean_h = np.bincount(bins[inside], h[inside], size)[ok] / count[ok]
    mean_g = np.bincount(bins[inside], gamma[inside], size)[ok] / count[ok]
    scale, weight = mean_g.mean(), np.sqrt(count[ok] / count.max())
    return least_squares(
        lambda p: weight * (p[0] + p[1] * -np.expm1(-mean_h / p[2]) - mean_g) / scale,
        [.3 * scale, .7 * scale, 1.], bounds=([1e-6, 1e-6, .05], [10 * scale, 10 * scale, 40])).x


def krige(xy: np.ndarray, residual: np.ndarray, targets: np.ndarray, params) -> np.ndarray:
    """Local ordinary kriging on the nearest observations; the nugget separates co-located sales."""
    nugget, sill, range_km = params
    k = min(NEIGHBOURS, len(residual))
    _, index = cKDTree(xy).query(targets, k)
    out = np.empty(len(targets))
    for j, near in enumerate(index):
        q = xy[near]
        cov = sill * np.exp(-np.linalg.norm(q[:, None] - q[None], axis=2) / range_km)
        cov += np.eye(k) * (nugget + sill * 1e-10)
        system = np.ones((k + 1, k + 1))
        system[:k, :k], system[k, k] = cov / sill, 0
        rhs = np.r_[np.exp(-np.linalg.norm(q - targets[j], axis=1) / range_km), 1]
        out[j] = np.linalg.solve(system, rhs)[:k] @ residual[near]
    return out


def self_check() -> None:
    xy = np.random.default_rng(0).random((100, 2))
    assert np.allclose(krige(xy, np.full(100, 7.), xy[:5] + .01, (1., 1., 1.)), 7.)


def tree(extra: tuple[str, ...] = ()):
    model = region.make_model(True, tree=True)
    if extra:
        transformers = model.named_steps["preprocess"].transformers
        name, step, columns = transformers[0]
        transformers[0] = (name, step, list(columns) + list(extra))
    return model


def predict(train: pd.DataFrame, test: pd.DataFrame, supports: pd.DataFrame) -> tuple[dict, dict]:
    y = train.unit_price.values
    xy, targets = train[["px", "py"]].values, test[["px", "py"]].values
    out, fits = {}, {}
    for name, with_district in (("ridge", False), ("ridgeD", True)):
        model = region.make_model(with_district).fit(train, y)
        residual, trend = y - model.predict(train), model.predict(test)
        fits[name] = variogram(xy, residual)
        out[name] = trend
        out[f"{name}+pointOK"] = trend + krige(xy, residual, targets, fits[name])
        if with_district:
            continue
        out["ridge+knn10"] = trend + residual[cKDTree(xy).query(targets, 10)[1]].mean(1)
        frame = pd.DataFrame({"district": train.district.values, "month_index": 0, "residual": residual})
        means = region.district_residual_means(region.grouped_residuals(frame, supports))
        district_fit, _ = region.fit_exponential_variogram(means)
        fits["district"] = np.array([district_fit[k] for k in ("nugget", "partial_sill", "range_km")])
        correction = region.ordinary_kriging_corrections(means, supports, district_fit)
        out["ridge+districtOK"] = trend + test.district.map(correction).fillna(0).values
    out["ET_district"] = tree().fit(train, y).predict(test)
    coords = ("px", "py")
    out["ET_district+xy"] = tree(coords).fit(train, y).predict(test)
    # Forests nearly interpolate their training rows, so krige out-of-fold residuals.
    oof = np.empty(len(train))
    for fit, held in KFold(5, shuffle=True, random_state=1).split(train):
        oof[held] = y[held] - tree(coords).fit(train.iloc[fit], y[fit]).predict(train.iloc[held])
    out["ET_district+xy+pointOK"] = out["ET_district+xy"] + krige(xy, oof, targets, variogram(xy, oof))
    return out, fits


def evaluate(df: pd.DataFrame) -> dict:
    supports, _ = region.load_district_supports()

    def groups(keys) -> np.ndarray:
        return pd.factorize(pd.Series(list(keys)))[0]

    def block(km: float) -> np.ndarray:
        return groups(zip((df.px // km).astype(int), (df.py // km).astype(int)))

    schemes = {"random_rows": np.arange(len(df)),
               "unseen_coordinate": groups(zip(df.px.round(4), df.py.round(4))),
               "unseen_500m_block": block(.5), "unseen_2km_block": block(2)}
    boot_group = block(2)
    boot_size = boot_group.max() + 1
    results = {}
    for label, group in schemes.items():
        errors, fits = {}, []
        for seed in SEEDS:
            fold = np.random.default_rng(seed).integers(0, FOLDS, group.max() + 1)[group]
            predictions = {}
            for f in range(FOLDS):
                held = fold == f
                out, fit = predict(df[~held], df[held], supports)
                fits.append(fit)
                for name, values in out.items():
                    predictions.setdefault(name, np.full(len(df), np.nan))[held] = values
            for name, values in predictions.items():
                errors.setdefault(name, []).append((values - df.unit_price.values) * base.PING_PER_SQM)
        errors = {name: np.array(e) for name, e in errors.items()}
        models = {name: {"mae": float(np.abs(e).mean()), "median_ae": float(np.median(np.abs(e))),
                         "bias": float(e.mean())} for name, e in errors.items()}
        differences = {}
        for a, b in PAIRS:
            delta = np.abs(errors[a]).mean(0) - np.abs(errors[b]).mean(0)
            sums = np.bincount(boot_group, delta, boot_size)
            count = np.bincount(boot_group, minlength=boot_size)
            draw = np.random.default_rng(0).integers(0, boot_size, (BOOTSTRAPS, boot_size))
            sample = sums[draw].sum(1) / count[draw].sum(1)
            differences[f"{a} - {b}"] = {"mae_diff": float(delta.mean()),
                                         "ci95": [float(np.quantile(sample, q)) for q in (.025, .975)]}
        variograms = {}
        for name in ("ridge", "ridgeD", "district"):
            p = np.array([f[name] for f in fits])
            variograms[name] = {"nugget_share_median": float(np.median(p[:, 0] / (p[:, 0] + p[:, 1]))),
                                "range_km_median": float(np.median(p[:, 2])),
                                "range_km_min": float(p[:, 2].min()), "range_km_max": float(p[:, 2].max())}
        results[label] = {"models": models, "differences": differences, "variograms": variograms}
        print(f"done: {label}", flush=True)
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summary-json", type=Path, required=True, help="Write aggregate-only metrics here")
    args = parser.parse_args()
    self_check()
    df, meta = load()
    packages = ("numpy", "pandas", "scipy", "scikit-learn", "shapely", "duckdb", "pyproj", "polars")
    summary = {"data": meta, "environment": {"python": platform.python_version(),
                                             **{p: version(p) for p in packages}},
               "results": evaluate(df)}
    args.summary_json.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Wrote {args.summary_json}")


if __name__ == "__main__":
    main()
