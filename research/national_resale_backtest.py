"""Offline nationwide resale comparison: 2022 training pool, 2023 targets, aggregate JSON only.

CLI: python -m research.national_resale_backtest --data SNAPSHOT_DIRECTORY --output NEW_JSON
Reads one research.national_resale_data snapshot (manifest.json + transactions.parquet), never writes into it,
and never serves data. The output holds aggregates and timings only: no coordinates, addresses, or row-level
predictions. Models: Ridge and Extra Trees on the whole country, plus local residual estimators (spatial,
space-time, ordinary kriging) built on the same 64-or-fewer neighbouring location groups.
"""
from __future__ import annotations

import argparse
import bisect
import json
import math
import os
import sys
import tempfile
import time
from collections import Counter, defaultdict
from itertools import groupby
from operator import itemgetter
from pathlib import Path

import numpy as np
import polars as pl
from scipy.spatial import cKDTree
from sklearn.ensemble import ExtraTreesRegressor

from research.national_resale_data import (
    AVAILABLE_DAYS, COLUMN_TYPES, DATASET, END, MARKET, SCHEMA_VERSION, START,
)
from research.national_resale_model import FEATURES, _ridge_fit, _ridge_log, features, fit_variogram, krige
from scripts.prepare_lvr_parquet import sha256_file

ARTIFACT_VERSION = 1
TRAIN_YEAR, TEST_YEAR = 2022, 2023
BUILDING_TYPES = ("highrise", "midrise")
MIN_POOL = 100  # visible training rows needed before Ridge or Extra Trees is fitted
MIN_LOCAL_SITES = 5  # raw local estimates need at least this many sites
THRESHOLDS = (5, 10, 20)
RADIUS_M = 1000.0
MAX_SITES = 64
DISTANCE_HALF_LIFE_M = 500.0
DAYS_HALF_LIFE = 90.0
TO_NTD_PER_PING = 10_000.0  # price_wan_ping is in 萬元 per ping
MODELS = ("ridge", "spatial_weighted", "space_time_weighted", "kriging", "extra_trees")
LOCAL = ("spatial_weighted", "space_time_weighted", "kriging")
SITE_BUCKETS = (("0-4", 0, 4), ("5-9", 5, 9), ("10-19", 10, 19), ("20+", 20, math.inf))
FEATURE_COLUMNS = ["market", "area_ping", "rooms", "trade_date", "age_years", "building_type"]
TARGET_COLUMNS = FEATURE_COLUMNS + ["county", "record_key", "price_wan_ping", "x", "y"]


class BacktestError(ValueError):
    """Fail-closed input problem. The message never contains row data."""


# --- snapshot loading -------------------------------------------------------------------------------------------

def _validate(frame: pl.DataFrame) -> None:
    if dict(frame.schema) != COLUMN_TYPES:
        raise BacktestError("unexpected transactions schema")
    if frame.height == 0 or any(frame.null_count().row(0)):
        raise BacktestError("transactions are empty or contain nulls")
    if frame["record_key"].n_unique() != frame.height:
        raise BacktestError("record_key is not unique")
    finite = ["area_ping", "price_wan_ping", "x", "y", "age_years"]
    checks = frame.select(
        pl.col("trade_date").is_between(START, END)
        & pl.col("trade_date").dt.year().is_in([TRAIN_YEAR, TEST_YEAR])
        & (pl.col("market") == MARKET)
        & (pl.col("area_ping") > 0) & (pl.col("price_wan_ping") > 0)
        & (pl.col("rooms") >= 0) & (pl.col("age_years") >= 0)
        & pl.all_horizontal([pl.col(name).is_finite() for name in finite])
        & pl.col("building_type").is_in(BUILDING_TYPES)
    ).to_series().to_numpy()
    lag_days = (frame["available_on"].to_numpy().astype("datetime64[D]")
                - frame["trade_date"].to_numpy().astype("datetime64[D]")).astype(np.int64)
    if not (checks.all() and (lag_days == AVAILABLE_DAYS).all()):
        raise BacktestError("transactions fail column, window, feature, or availability checks")


def load_snapshot(data: Path) -> tuple[pl.DataFrame, dict]:
    """Verify manifest schema, transactions checksum, row count, and row contract; return the frame and digests."""
    manifest_path = data / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if (manifest.get("schema_version") != SCHEMA_VERSION or manifest.get("dataset") != DATASET
            or manifest.get("market") != MARKET):
        raise BacktestError("unsupported snapshot manifest")
    path = data / "transactions.parquet"
    digest = sha256_file(path)
    if digest != manifest.get("transactions_sha256"):
        raise BacktestError("transactions checksum does not match the manifest")
    frame = pl.read_parquet(path)
    if frame.height != manifest.get("rows"):
        raise BacktestError("row count does not match the manifest")
    _validate(frame)
    return frame, {"transactions_sha256": digest, "manifest_sha256": sha256_file(manifest_path),
                   "rows": frame.height}


# --- fitting ----------------------------------------------------------------------------------------------------

def _most_recent(groups: np.ndarray, ords: np.ndarray, positions: np.ndarray) -> np.ndarray:
    """Indices (into the inputs) of the most recent row per group; ties keep the earliest position."""
    order = np.lexsort((positions, -ords, groups))
    sorted_groups = groups[order]
    first = np.ones(len(order), dtype=bool)
    first[1:] = sorted_groups[1:] != sorted_groups[:-1]
    return order[first]


class _Pool:
    """2022 rows in availability order. Each visible pool is a prefix of this order, so a fit uses the first k rows."""

    def __init__(self, train: pl.DataFrame):
        self.available = train["available_on"].to_list()
        self.ords = np.array([d.toordinal() for d in train["trade_date"].to_list()], dtype=np.int64)
        self.X = np.array([features(r) for r in train.select(FEATURE_COLUMNS).to_dicts()],
                          dtype=float).reshape(-1, len(FEATURES))
        self.y = np.log(train["price_wan_ping"].to_numpy().astype(float))
        self.xs = train["x"].to_numpy().astype(float)
        self.ys = train["y"].to_numpy().astype(float)
        self.midrise = train["building_type"].to_numpy() == "midrise"
        self.groups = np.unique(train["location_group"].to_numpy(), return_inverse=True)[1].reshape(-1)
        # Search accelerator over the full 2022 geometry; _neighbours drops indices >= visible size before use.
        self.tree = cKDTree(np.column_stack([self.xs, self.ys]))

    def fit(self, k: int) -> dict:
        """Ridge, site variogram, neighbour tree and Extra Trees on the first k visible rows."""
        fit = {"ridge": None, "reason": None, "variogram": None, "variogram_reason": None, "extra": None,
               "tree": self.tree, "visible": k, "resid": None, "xs": self.xs[:k], "ys": self.ys[:k],
               "ords": self.ords[:k], "groups": self.groups[:k], "midrise": self.midrise[:k]}
        if k < MIN_POOL:
            fit["reason"] = "insufficient_pool"
            return fit
        X, y = self.X[:k], self.y[:k]
        try:
            ridge = _ridge_fit(X, y)
        except (ValueError, np.linalg.LinAlgError):
            fit["reason"] = "degenerate_ridge"
            return fit
        mean, scale, coef = (np.asarray(ridge[key]) for key in ("mean", "scale", "coef"))
        resid = y - (ridge["intercept"] + ((X - mean) / scale) @ coef)  # same formula as _ridge_log, vectorised
        # One residual per distinct visible site: the most recent visible row of each location group.
        latest = _most_recent(fit["groups"], fit["ords"], np.arange(k))
        fit["variogram"], fit["variogram_reason"] = fit_variogram(
            np.column_stack([fit["xs"][latest], fit["ys"][latest]]), resid[latest])
        extra = ExtraTreesRegressor(n_estimators=100, random_state=0, n_jobs=1)
        extra.fit(np.column_stack([X, fit["xs"], fit["ys"]]), y)
        fit.update(ridge=ridge, resid=resid, extra=extra)
        return fit


def _neighbours(fit: dict, target: dict) -> tuple[np.ndarray, np.ndarray]:
    """Up to MAX_SITES location groups: same building type, within RADIUS_M, most recent row each, nearest first."""
    x, y = target["x"], target["y"]
    cand = np.asarray(fit["tree"].query_ball_point((x, y), RADIUS_M), dtype=np.intp)
    cand = cand[cand < fit["visible"]]  # drop sites not yet visible before any indexing into fit fields
    cand = cand[fit["midrise"][cand] == (target["building_type"] == "midrise")]
    distance = np.hypot(fit["xs"][cand] - x, fit["ys"][cand] - y)
    inside = distance <= RADIUS_M
    cand, distance = cand[inside], distance[inside]
    keep = _most_recent(fit["groups"][cand], fit["ords"][cand], cand)
    cand, distance = cand[keep], distance[keep]
    order = np.lexsort((cand, distance))[:MAX_SITES]
    return cand[order], distance[order]


# --- prediction -------------------------------------------------------------------------------------------------

def _ntd(log_price_wan: float) -> float | None:
    """Price per ping in NTD from a log price in 萬元; None when the result is not finite."""
    try:
        value = math.exp(log_price_wan) * TO_NTD_PER_PING
    except OverflowError:
        return None
    return value if math.isfinite(value) else None


def _weighted_mean(values: np.ndarray, weights: np.ndarray) -> float:
    return float(np.sum(weights * values) / np.sum(weights))


def _kriging(fit: dict, target: dict, sites: np.ndarray, residual: np.ndarray,
             base: float) -> tuple[float | None, str | None]:
    if fit["variogram"] is None:
        return None, f"variogram_{fit['variogram_reason']}"
    v = fit["variogram"]
    xy = np.column_stack([fit["xs"][sites], fit["ys"][sites]])
    try:
        correction = krige(xy, residual, (target["x"], target["y"]), v["range_m"], v["partial_sill"], v["nugget"])
    except ValueError:
        return None, "krige_error"
    value = _ntd(base + correction)
    return (value, None) if value is not None else (None, "nonfinite")


def _record(fit: dict, target: dict, extra_log: float | None) -> dict:
    """Internal prediction for one 2023 target. The actual price is carried only for scoring."""
    record = {"county": target["county"], "trade_date": target["trade_date"],
              "actual": target["price_wan_ping"] * TO_NTD_PER_PING, "sites": 0, "ridge": None,
              "spatial_weighted": None, "space_time_weighted": None, "kriging": None,
              "extra_trees": None if extra_log is None else _ntd(extra_log), "kriging_reason": None}
    if fit["ridge"] is None:
        record["kriging_reason"] = "no_ridge"
        return record
    base = _ridge_log(fit["ridge"], features(target))
    record["ridge"] = _ntd(base)
    sites, distance = _neighbours(fit, target)
    record["sites"] = len(sites)
    if len(sites) < MIN_LOCAL_SITES:
        record["kriging_reason"] = "insufficient_sites"
        return record
    residual = fit["resid"][sites]
    spatial = 2.0 ** (-distance / DISTANCE_HALF_LIFE_M)
    days = target["trade_date"].toordinal() - fit["ords"][sites]
    spacetime = spatial * 2.0 ** (-days / DAYS_HALF_LIFE)
    record["spatial_weighted"] = _ntd(base + _weighted_mean(residual, spatial))
    record["space_time_weighted"] = _ntd(base + _weighted_mean(residual, spacetime))
    record["kriging"], record["kriging_reason"] = _kriging(fit, target, sites, residual, base)
    return record


def _extra_predictions(fit: dict, segment: list[dict]) -> list[float | None]:
    if fit["extra"] is None or not segment:
        return [None] * len(segment)
    matrix = np.array([np.r_[features(t), t["x"], t["y"]] for t in segment], dtype=float)
    return fit["extra"].predict(matrix).tolist()


def _predict(frame: pl.DataFrame) -> tuple[list[dict], dict]:
    """Walk 2023 targets in date order; refit only when the visible 2022 pool grows. Returns records and fit stats."""
    train = frame.filter(pl.col("trade_date").dt.year() == TRAIN_YEAR).sort(["available_on", "record_key"])
    test = (frame.filter(pl.col("trade_date").dt.year() == TEST_YEAR)
            .sort(["trade_date", "record_key"]).unique("record_key", keep="first", maintain_order=True))
    pool = _Pool(train)
    targets = test.select(TARGET_COLUMNS).to_dicts()
    # Visible pool size for a target: training rows with available_on <= its trade_date (exact day, inclusive).
    cutoffs = [(bisect.bisect_right(pool.available, t["trade_date"]), t) for t in targets]
    records: list[dict] = []
    stats = {"refits": 0, "ridge_fitted": 0, "fit_abstained": Counter(), "variogram_fitted": 0,
             "variogram_abstained": Counter()}
    sizes = []
    for visible, group in groupby(cutoffs, key=itemgetter(0)):
        segment = [target for _, target in group]
        fit = pool.fit(visible)
        sizes.append(visible)
        stats["refits"] += 1
        if fit["ridge"] is None:
            stats["fit_abstained"][fit["reason"]] += 1
        else:
            stats["ridge_fitted"] += 1
            if fit["variogram"] is None:
                stats["variogram_abstained"][fit["variogram_reason"]] += 1
            else:
                stats["variogram_fitted"] += 1
        for target, extra_log in zip(segment, _extra_predictions(fit, segment)):
            records.append(_record(fit, target, extra_log))
    stats["pool_rows_range"] = [min(sizes), max(sizes)] if sizes else [0, 0]
    stats["fit_abstained"] = dict(sorted(stats["fit_abstained"].items()))
    stats["variogram_abstained"] = dict(sorted(stats["variogram_abstained"].items()))
    return records, stats


def predict_rows(frame: pl.DataFrame) -> list[dict]:
    """One internal prediction dict per distinct 2023 target, in trade-date order."""
    return _predict(frame)[0]


# --- scoring ----------------------------------------------------------------------------------------------------

def _ratio(num: int, den: int) -> float | None:
    return num / den if den else None


def _mae(pairs: list[tuple[float, float]]) -> float | None:
    return float(np.mean([abs(prediction - actual) for prediction, actual in pairs])) if pairs else None


def _masked(record: dict, min_sites: int) -> dict:
    """Local estimates survive only at or above min_sites; everything else passes through unchanged."""
    local_ok = record["sites"] >= min_sites
    row = {key: record[key] for key in ("actual", "sites", "ridge", "extra_trees")}
    for name in LOCAL:
        row[name] = record[name] if local_ok else None
    if record["kriging"] is not None and not local_ok:
        row["kriging_reason"] = "below_threshold"
    else:
        row["kriging_reason"] = record["kriging_reason"]
    return row


def score_rows(records: list[dict], min_sites: int = MIN_LOCAL_SITES) -> dict:
    """Coverage and MAE for one site threshold. Empty denominators give None."""
    rows = [_masked(r, min_sites) for r in records]
    common = [r for r in rows if all(r[name] is not None for name in MODELS)]
    models = {}
    for name in MODELS:
        own = [r for r in rows if r[name] is not None]
        models[name] = {"n": len(own), "coverage": _ratio(len(own), len(rows)),
                        "own_mae": _mae([(r[name], r["actual"]) for r in own]),
                        "common_mae": _mae([(r[name], r["actual"]) for r in common])}
    pair = [r for r in rows if r["spatial_weighted"] is not None and r["space_time_weighted"] is not None]
    spatial = _mae([(r["spatial_weighted"], r["actual"]) for r in pair])
    space_time = _mae([(r["space_time_weighted"], r["actual"]) for r in pair])
    applicable = [r for r in rows if r["space_time_weighted"] is not None or r["ridge"] is not None]
    local_used = sum(r["space_time_weighted"] is not None for r in applicable)
    fallback = [(r["space_time_weighted"] if r["space_time_weighted"] is not None else r["ridge"], r["actual"])
                for r in applicable]
    kriging_reasons = Counter(r["kriging_reason"] for r in rows
                              if r["kriging"] is None and r["kriging_reason"] is not None)
    return {
        "n_test": len(rows),
        "common_n": len(common),
        "site_coverage": _ratio(sum(r["sites"] >= min_sites for r in rows), len(rows)),
        "models": models,
        "weighted_pair": {
            "n": len(pair), "spatial_mae": spatial, "space_time_mae": space_time,
            "mae_delta": None if spatial is None else space_time - spatial,
            "ridge_mae": _mae([(r["ridge"], r["actual"]) for r in pair]),
        },
        "ridge_fallback": {
            "n": len(applicable), "mae": _mae(fallback), "local_count": local_used,
            "ridge_only_count": len(applicable) - local_used,
            "ridge_mae_same_rows": _mae([(r["ridge"], r["actual"]) for r in applicable]),
        },
        "kriging_reasons": dict(sorted(kriging_reasons.items())),
    }


def _grouped(records: list[dict], key, min_sites: int) -> dict:
    groups = defaultdict(list)
    for record in records:
        groups[key(record)].append(record)
    return {name: score_rows(groups[name], min_sites) for name in sorted(groups)}


def summarise(records: list[dict]) -> dict:
    """The same score_rows for overall, county, month, and site-count buckets, at each threshold."""
    out = {}
    for min_sites in THRESHOLDS:
        out[str(min_sites)] = {
            "overall": score_rows(records, min_sites),
            "by_county": _grouped(records, lambda r: r["county"], min_sites),
            "by_month": _grouped(records, lambda r: f"{r['trade_date']:%Y-%m}", min_sites),
            "by_sites": {label: score_rows([r for r in records if lo <= r["sites"] <= hi], min_sites)
                         for label, lo, hi in SITE_BUCKETS},
        }
    return out


# --- run and CLI ------------------------------------------------------------------------------------------------

def _span(frame: pl.DataFrame) -> dict:
    return {"rows": frame.height, "trade_date_min": frame["trade_date"].min().isoformat(),
            "trade_date_max": frame["trade_date"].max().isoformat()}


def run(data: Path) -> dict:
    frame, snapshot = load_snapshot(data)
    train = frame.filter(pl.col("trade_date").dt.year() == TRAIN_YEAR)
    test = frame.filter(pl.col("trade_date").dt.year() == TEST_YEAR)
    if train.height == 0 or test.height == 0:
        raise BacktestError("empty 2022 training or 2023 test window")
    started = time.perf_counter()
    records, fits = _predict(frame)
    predicted = time.perf_counter()
    thresholds = summarise(records)
    return {
        "artifact_version": ARTIFACT_VERSION,
        "dataset": DATASET,
        "snapshot": snapshot,
        "protocol": {
            "train_year": TRAIN_YEAR,
            "test_year": TEST_YEAR,
            "visibility": f"available_on = trade_date + {AVAILABLE_DAYS} days; visible when available_on <= target trade_date",
            "refit": "one model set per visible 2022 pool size; 2023 labels never used for fitting",
            "ridge": {"target": "log price_wan_ping", "features": list(FEATURES), "min_pool_rows": MIN_POOL},
            "extra_trees": {"n_estimators": 100, "random_state": 0, "n_jobs": 1,
                            "features": list(FEATURES) + ["x", "y"]},
            "local": {"radius_m": RADIUS_M, "max_sites": MAX_SITES, "min_sites": MIN_LOCAL_SITES,
                      "distance_half_life_m": DISTANCE_HALF_LIFE_M, "days_half_life": DAYS_HALF_LIFE,
                      "variogram": "fit_variogram on the most recent visible residual per location group"},
            "thresholds": list(THRESHOLDS),
        },
        "train": _span(train),
        "test": _span(test),
        "fits": fits,
        "thresholds": thresholds,
        "timing_seconds": {"predict": round(predicted - started, 3),
                           "summarise": round(time.perf_counter() - predicted, 3)},
    }


def _write_new(path: Path, text: str) -> None:
    """Create path without replacing anything: os.link fails if another writer got there first."""
    fd, staging = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.link(staging, path)
    finally:
        os.unlink(staging)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True,
                        help="snapshot directory from research.national_resale_data")
    parser.add_argument("--output", type=Path, required=True, help="new JSON file; an existing file is never replaced")
    args = parser.parse_args(argv)
    try:
        # is_symlink catches dangling links, which exists() reports as absent.
        if args.output.exists() or args.output.is_symlink():
            print("ERROR: output already exists", file=sys.stderr)
            return 1
        result = run(args.data)
        text = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n"
        _write_new(args.output, text)
    except FileExistsError:
        print("ERROR: output already exists", file=sys.stderr)
        return 1
    except BacktestError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    except Exception as error:
        print(f"ERROR: national resale backtest failed ({type(error).__name__})", file=sys.stderr)
        return 1
    overall = result["thresholds"]["5"]["overall"]
    print(json.dumps({"n_test": overall["n_test"], "common_n": overall["common_n"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
