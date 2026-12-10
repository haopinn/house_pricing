"""Pin valuation model: ridge on log price plus local ordinary kriging of location residuals.

Offline fit and evaluation (CLI): python -m scripts.pin_valuation_model --data DIRECTORY --output MODEL_JSON
The prediction functions here (features, predict_log, interval_log) are shared with the serving lane.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import polars as pl

from scripts import pin_mlflow
from scripts.prepare_lvr_parquet import sha256_file

SCHEMA_VERSION = 1
MARKETS = ("resale", "presale")
RADIUS_M = 1000.0
MIN_SITES, MAX_SITES = 20, 64
NEIGHBOUR_SITES = 10
COMPARABLE_MIN = 5
RIDGE_ALPHA = 10.0
FEATURES = ("log_area", "rooms", "month_index", "midrise", "age_years")
RANGE_GRID = tuple(float(v) for v in np.geomspace(100.0, 3000.0, 30))
BIN_EDGES = np.linspace(0.0, RADIUS_M, 11)
BLOCK_M = 2000.0
HOLDOUT_MOD = 5  # about 20% of 2 km blocks are held out for spatial and joined holdouts
TEST_DAYS, CAL_DAYS = 182, 91
MIN_FIT, MIN_EVAL, MIN_CAL, MIN_COMMON, COVERAGE_MIN_N = 100, 50, 50, 30, 50
COVERAGE = (0.75, 0.85)
QUANTILE = 0.8
STRATA = ("20-49", "50+")
BASELINES = ("comparables", "ridge", "neighbour10", "extra_trees")
METHODS = ("model",) + BASELINES


def krige(xy, residual, target, range_m, partial_sill, nugget) -> float:
    """Ordinary kriging with exponential covariance; nugget only on the diagonal. Raises ValueError to abstain."""
    points = np.asarray(xy, dtype=float).reshape(-1, 2)
    values = np.asarray(residual, dtype=float).reshape(-1)
    point = np.asarray(target, dtype=float).reshape(2)
    params = (range_m, partial_sill, nugget)
    if (len(points) < 2 or len(values) != len(points) or not np.isfinite(points).all()
            or not np.isfinite(values).all() or not np.isfinite(point).all()
            or not all(math.isfinite(p) for p in params) or range_m <= 0 or partial_sill <= 0 or nugget < 0):
        raise ValueError("invalid kriging input")
    n = len(points)
    distance = np.hypot(points[:, None, 0] - points[None, :, 0], points[:, None, 1] - points[None, :, 1])
    system = np.ones((n + 1, n + 1))
    system[:n, :n] = partial_sill * np.exp(-3.0 * distance / range_m)
    system[np.diag_indices(n)] = partial_sill + nugget
    system[n, n] = 0.0
    to_target = np.hypot(points[:, 0] - point[0], points[:, 1] - point[1])
    rhs = np.append(partial_sill * np.exp(-3.0 * to_target / range_m), 1.0)
    try:
        solution = np.linalg.solve(system, rhs)
    except np.linalg.LinAlgError:
        raise ValueError("singular kriging system") from None
    if not np.isfinite(solution).all():
        raise ValueError("non-finite kriging weights")
    return float(solution[:n] @ values)


def features(row: dict) -> np.ndarray | None:
    """Model inputs in FEATURES order; None when any input is missing or the area is not positive."""
    area, rooms, trade, age = row.get("area_ping"), row.get("rooms"), row.get("trade_date"), row.get("age_years")
    if row.get("market") == "presale":
        age = 0.0
    if None in (area, rooms, trade, age) or area <= 0:
        return None
    return np.array([math.log(area), float(rooms), float(trade.year * 12 + trade.month),
                     1.0 if row.get("building_type") == "midrise" else 0.0, float(age)])


def _ridge_fit(X: np.ndarray, y: np.ndarray) -> dict:
    mean, scale = X.mean(axis=0), X.std(axis=0)
    if not np.isfinite(scale).all():
        raise ValueError("invalid feature scale")
    scale[scale < 1e-9] = 1.0
    Z = (X - mean) / scale
    intercept = float(y.mean())
    coef = np.linalg.solve(Z.T @ Z + RIDGE_ALPHA * np.eye(Z.shape[1]), Z.T @ (y - intercept))
    return {"mean": mean.tolist(), "scale": scale.tolist(), "coef": coef.tolist(), "intercept": intercept}


def _ridge_log(ridge: dict, x: np.ndarray) -> float:
    z = (np.asarray(x, dtype=float) - np.asarray(ridge["mean"])) / np.asarray(ridge["scale"])
    return float(ridge["intercept"] + z @ np.asarray(ridge["coef"]))


def fit_variogram(xy, residual) -> tuple[dict | None, str | None]:
    """Exponential variogram gamma(h) = nugget + sill*(1 - exp(-3h/range)) by weighted LS over a fixed range grid."""
    points = np.asarray(xy, dtype=float).reshape(-1, 2)
    values = np.asarray(residual, dtype=float)
    if len(values) < MIN_SITES:
        return None, "insufficient_sites"
    # shortcut: sample up to 2,000 sites for variogram pairs, revisit if regional fits lose coverage.
    if len(values) > 2000:
        keep = np.random.default_rng(0).choice(len(values), 2000, replace=False)
        points, values = points[keep], values[keep]
    i, j = np.triu_indices(len(values), k=1)
    distance = np.hypot(points[i, 0] - points[j, 0], points[i, 1] - points[j, 1])
    keep = distance <= RADIUS_M
    i, j, distance = i[keep], j[keep], distance[keep]
    gamma = 0.5 * (values[i] - values[j]) ** 2
    bins_n = len(BIN_EDGES) - 1
    bins = np.clip(np.searchsorted(BIN_EDGES, distance, side="right") - 1, 0, bins_n - 1)
    counts = np.bincount(bins, minlength=bins_n).astype(float)
    sums = np.bincount(bins, weights=gamma, minlength=bins_n)
    used = counts > 0
    if used.sum() < 3 or counts.sum() < 30:
        return None, "insufficient_pairs"
    centers = ((BIN_EDGES[:-1] + BIN_EDGES[1:]) / 2)[used]
    empirical, weight = sums[used] / counts[used], counts[used]
    root = np.sqrt(weight)
    best = None
    for r in RANGE_GRID:
        basis = 1.0 - np.exp(-3.0 * centers / r)
        design = np.column_stack([np.ones_like(basis), basis])
        solution = np.linalg.lstsq(design * root[:, None], empirical * root, rcond=None)[0]
        denominator = float(np.sum(weight * basis * basis))
        sill_only = float(np.sum(weight * basis * empirical) / denominator) if denominator > 0 else 0.0
        for nugget, sill in (tuple(solution), (0.0, sill_only)):
            if not (math.isfinite(nugget) and math.isfinite(sill)) or nugget < 0 or sill <= 0:
                continue
            sse = float(np.sum(weight * (nugget + sill * basis - empirical) ** 2))
            if best is None or sse < best[0]:
                best = (sse, r, float(nugget), float(sill))
    if best is None or best[3] <= 1e-12:
        return None, "degenerate_variogram"
    if best[1] in (RANGE_GRID[0], RANGE_GRID[-1]):
        return None, "range_at_grid_boundary"
    return {"range_m": best[1], "partial_sill": best[3], "nugget": best[2]}, None


def fit_model(rows: list[dict]) -> tuple[dict | None, str | None]:
    """Ridge on log price, then a variogram from location-level residuals. Abstains with a reason string."""
    if len(rows) < MIN_FIT:
        return None, "insufficient_fit_rows"
    X = np.array([features(r) for r in rows])
    y = np.log([float(r["price_wan_ping"]) for r in rows])
    try:
        ridge = _ridge_fit(X, y)
    except (ValueError, np.linalg.LinAlgError):
        return None, "degenerate_ridge"
    residual = y - np.array([_ridge_log(ridge, x) for x in X])
    members = defaultdict(list)
    for row, value in zip(rows, residual):
        members[row["location_group"]].append((row["x"], row["y"], value))
    xy = [(sum(m[0] for m in items) / len(items), sum(m[1] for m in items) / len(items))
          for items in members.values()]
    site_residual = [float(np.median([m[2] for m in items])) for items in members.values()]
    variogram, reason = fit_variogram(xy, site_residual)
    if variogram is None:
        return None, reason
    return {"features": list(FEATURES), "ridge": ridge, "variogram": variogram, "radius_m": RADIUS_M,
            "min_sites": MIN_SITES, "max_sites": MAX_SITES}, None


def _sites(model: dict, neighbours: list[dict], tx: float, ty: float) -> list[tuple]:
    """Location groups within the model radius, sorted by (distance, key): (distance, key, x, y, median residual)."""
    members = defaultdict(list)
    for row in neighbours:
        price = row.get("price_wan_ping") or 0.0
        feats = features(row)
        x, y, key = row.get("x"), row.get("y"), row.get("location_group")
        if key is None or x is None or y is None or feats is None or price <= 0:
            continue
        if math.hypot(x - tx, y - ty) > model["radius_m"]:
            continue
        members[key].append((x, y, math.log(price) - _ridge_log(model["ridge"], feats)))
    sites = []
    for key, items in members.items():
        cx = sum(m[0] for m in items) / len(items)
        cy = sum(m[1] for m in items) / len(items)
        sites.append((math.hypot(cx - tx, cy - ty), key, cx, cy, float(np.median([m[2] for m in items]))))
    sites.sort(key=lambda s: (s[0], s[1]))
    return sites


def predict_log(model: dict, target: dict, neighbours: list[dict]) -> float:
    """Log price per ping: ridge plus kriged residual of the nearest location groups. Raises ValueError to abstain."""
    tx, ty = target.get("x"), target.get("y")
    if tx is None or ty is None:
        raise ValueError("target has no location")
    feats = features(target)
    if feats is None:
        raise ValueError("target lacks model features")
    sites = _sites(model, neighbours, tx, ty)
    if len(sites) < model["min_sites"]:
        raise ValueError("insufficient sites")
    nearest = sites[: model["max_sites"]]
    variogram = model["variogram"]
    correction = krige([(s[2], s[3]) for s in nearest], [s[4] for s in nearest], (tx, ty),
                       variogram["range_m"], variogram["partial_sill"], variogram["nugget"])
    return _ridge_log(model["ridge"], feats) + correction


def stratum_of(sites: int) -> str | None:
    if sites < MIN_SITES:
        return None
    return "20-49" if sites < 50 else "50+"


def interval_log(calibration: dict, log_prediction: float, sites: int) -> tuple[float, float] | None:
    """Calibrated log-price interval for a prediction, or None when the stratum is not calibrated."""
    stratum = stratum_of(sites)
    half = calibration.get(stratum) if stratum else None
    if half is None:
        return None
    return log_prediction - half, log_prediction + half


def _price(function, *args) -> float | None:
    try:
        return math.exp(function(*args))
    except ValueError:
        return None


def _neighbour10(model: dict, target: dict, near: list[dict]) -> float | None:
    sites = _sites(model, near, target["x"], target["y"])
    if len(sites) < NEIGHBOUR_SITES:
        return None
    base = _ridge_log(model["ridge"], features(target))
    return math.exp(base + float(np.median([s[4] for s in sites[:NEIGHBOUR_SITES]])))


def _extra_features(row: dict) -> np.ndarray:
    return np.r_[features(row), row["x"], row["y"]]


def _five_year_start(day: date) -> date:
    try:
        return day.replace(year=day.year - 5)
    except ValueError:
        return day.replace(year=day.year - 5, day=28)


def _predict_all(model: dict, pool: list[dict], targets: list[dict], extra=None) -> list[dict]:
    pool_xy = np.array([[r["x"], r["y"]] for r in pool], dtype=float).reshape(-1, 2)
    extra_predictions = extra.predict([_extra_features(r) for r in targets]) if extra is not None and targets else ()
    records = []
    for i, target in enumerate(targets):
        dist = np.hypot(pool_xy[:, 0] - target["x"], pool_xy[:, 1] - target["y"])
        cutoff = target["trade_date"]
        start = _five_year_start(cutoff)
        near = [pool[index] for index in np.flatnonzero(dist <= RADIUS_M)
                if pool[index]["building_type"] == target["building_type"]
                and start <= pool[index]["trade_date"] < cutoff and pool[index]["known_on"] < cutoff]
        comparables = float(np.median([r["price_wan_ping"] for r in near])) if len(near) >= COMPARABLE_MIN else None
        records.append({
            "actual": float(target["price_wan_ping"]),
            "sites": len(_sites(model, near, target["x"], target["y"])),
            "model": _price(predict_log, model, target, near),
            "comparables": comparables,
            "ridge": math.exp(_ridge_log(model["ridge"], features(target))),
            "neighbour10": _neighbour10(model, target, near),
            "extra_trees": math.exp(float(extra_predictions[i])) if extra is not None else None,
        })
    return records


def _score(recs: list[dict]) -> dict:
    common = [r for r in recs if all(r[m] is not None for m in METHODS)]
    mae = {m: (float(np.mean([abs(r[m] - r["actual"]) for r in common])) if common else None) for m in METHODS}
    return {"n_eval": len(recs), "n_common": len(common), "mae_wan_ping": mae}


def _holdout(fit: list[dict], evaluation: list[dict]) -> dict:
    evaluation_groups = {row["location_group"] for row in evaluation}
    fit = [row for row in fit if row["location_group"] not in evaluation_groups]
    model, reason = fit_model(fit)
    if model is None:
        return {"model": None, "reason": reason, "recs": [], "scores": None}
    try:
        from sklearn.ensemble import ExtraTreesRegressor
    except ImportError:
        return {"model": None, "reason": "extra_trees_dependency_unavailable", "recs": [], "scores": None}
    extra = ExtraTreesRegressor(n_estimators=100, random_state=0, n_jobs=1)
    extra.fit([_extra_features(row) for row in fit], np.log([row["price_wan_ping"] for row in fit]))
    recs = _predict_all(model, fit, evaluation, extra)
    return {"model": model, "fit": fit, "reason": None, "recs": recs, "scores": _score(recs)}


def _held_out(row: dict) -> bool:
    block = f"{math.floor(row['x'] / BLOCK_M)},{math.floor(row['y'] / BLOCK_M)}"
    return hashlib.sha256(block.encode()).digest()[0] % HOLDOUT_MOD == 0


def _win_failure(results: dict) -> str | None:
    for name, res in results.items():
        scores = res["scores"]
        if scores["n_common"] < MIN_COMMON:
            return f"{name}: too few comparable evaluation rows"
        mae = scores["mae_wan_ping"]
        for base in BASELINES:
            if not mae["model"] < mae[base]:
                return f"{name}: model does not beat {base}"
    return None


def _calibrate(cal_recs: list[dict], test_recs: list[dict]) -> tuple[dict | None, str | None, dict]:
    """80% absolute log-residual quantile per site stratum, checked out of sample on the test window."""
    checks: dict = {}
    calibration = {}
    for stratum in STRATA:
        errors = [abs(math.log(r["actual"]) - math.log(r["model"])) for r in cal_recs
                  if r["model"] is not None and stratum_of(r["sites"]) == stratum]
        if len(errors) < MIN_CAL:
            return None, f"{stratum}: too few calibration rows", checks
        calibration[stratum] = float(np.quantile(errors, QUANTILE))
    for stratum in STRATA:
        hits, widths = [], []
        for r in test_recs:
            if r["model"] is None or stratum_of(r["sites"]) != stratum:
                continue
            half = calibration[stratum]
            hits.append(abs(math.log(r["actual"]) - math.log(r["model"])) <= half)
            widths.append(r["model"] * (math.exp(half) - math.exp(-half)))
        coverage = float(np.mean(hits)) if hits else None
        checks[stratum] = {"calibration_half_width_log": calibration[stratum], "test_n": len(hits),
                           "coverage": coverage,
                           "median_width_wan_ping": float(np.median(widths)) if widths else None}
        if len(hits) < COVERAGE_MIN_N:
            return None, f"{stratum}: too few test rows for coverage", checks
        if not COVERAGE[0] <= coverage <= COVERAGE[1]:
            return None, f"{stratum}: coverage outside 75-85%", checks
    return calibration, None, checks


def _unavailable(reason: str, diagnostics: dict) -> dict:
    return {"status": "unavailable", "reason": reason, "diagnostics": diagnostics}


def _market(rows: list[dict], as_of: date) -> dict:
    test_start = as_of - timedelta(days=TEST_DAYS)
    cal_start = test_start - timedelta(days=CAL_DAYS)
    pre = [r for r in rows if r["trade_date"] < cal_start and r["known_on"] < cal_start]
    cal = [r for r in rows if cal_start <= r["trade_date"] < test_start]
    test = [r for r in rows if r["trade_date"] >= test_start]
    diagnostics = {"as_of": as_of.isoformat(), "calibration_start": cal_start.isoformat(),
                   "test_start": test_start.isoformat(), "usable_rows": len(rows), "fit_rows": len(pre),
                   "calibration_rows": len(cal), "test_rows": len(test)}
    if len(pre) < MIN_FIT or len(test) < MIN_EVAL:
        return _unavailable("insufficient_samples", diagnostics)
    held_groups = {r["location_group"] for r in rows if _held_out(r)}
    spatial_fit = [r for r in pre if r["location_group"] not in held_groups]
    spatial_cal = [r for r in cal if r["location_group"] in held_groups]
    spatial_test = [r for r in test if r["location_group"] in held_groups]
    splits = {"temporal": (pre, test), "spatial": (spatial_fit, spatial_cal),
              "joined": (spatial_fit, spatial_test)}
    results = {name: _holdout(fit, ev) for name, (fit, ev) in splits.items()}
    diagnostics["holdouts"] = {
        name: {"fit_rows": len(splits[name][0]), "eval_rows": len(splits[name][1]), "reason": res["reason"],
               **(res["scores"] or {})}
        for name, res in results.items()
    }
    reason = next((f"{name}: {res['reason']}" for name, res in results.items() if res["model"] is None), None)
    if reason is None:
        reason = _win_failure(results)
    if reason is not None:
        return _unavailable(reason, diagnostics)
    temporal = results["temporal"]
    blocked = {r["location_group"] for r in temporal["fit"] + test}
    cal_recs = _predict_all(temporal["model"], temporal["fit"], [
        r for r in cal if r["location_group"] not in blocked and r["known_on"] < test_start
    ])
    calibration, reason, checks = _calibrate(cal_recs, temporal["recs"])
    diagnostics["calibration"] = checks
    if reason is not None:
        return _unavailable(reason, diagnostics)
    final_model, reason = fit_model([r for r in rows if r["known_on"] < as_of])
    if final_model is None:
        return _unavailable(reason, diagnostics)
    return {"status": "published", "reason": None, "as_of": as_of.isoformat(), "model": final_model,
            "calibration": calibration, "diagnostics": diagnostics}


def _usable(frame: pl.DataFrame, market: str) -> list[dict]:
    rows = []
    for row in frame.filter(pl.col("market") == market).iter_rows(named=True):
        if None in (row["x"], row["y"], row["location_group"], row["trade_date"], row["known_on"],
                    row["price_wan_ping"], row["area_ping"], row["rooms"]):
            continue
        if row["price_wan_ping"] <= 0 or features(row) is None:
            continue
        rows.append(row)
    return rows


def build_payload(data_dir: Path) -> dict:
    manifest = json.loads((data_dir / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("unsupported pack schema_version")
    path = data_dir / "transactions.parquet"
    digest = sha256_file(path)
    if digest != manifest.get("transactions_sha256"):
        raise ValueError("transactions hash does not match the manifest")
    as_of = date.fromisoformat(manifest["as_of"])
    frame = pl.read_parquet(path).filter(
        pl.col("trade_date").is_between(_five_year_start(as_of), as_of)
        & (pl.col("known_on") <= as_of)
    )
    markets = {m: _market(_usable(frame, m), as_of) for m in MARKETS}
    return {"schema_version": SCHEMA_VERSION, "transactions_sha256": digest, "as_of": as_of.isoformat(),
            "radius_m": RADIUS_M, "markets": markets}


RUN_PARAMS = {"features": ",".join(FEATURES), "ridge_alpha": RIDGE_ALPHA, "quantile": QUANTILE,
              "coverage_low": COVERAGE[0], "coverage_high": COVERAGE[1], "block_m": BLOCK_M,
              "holdout_mod": HOLDOUT_MOD, "test_days": TEST_DAYS, "calibration_days": CAL_DAYS,
              "min_sites": MIN_SITES, "max_sites": MAX_SITES, "neighbour_sites": NEIGHBOUR_SITES}


def _log_run(action) -> None:
    """MLflow logging never changes the JSON result or the exit code."""
    try:
        action()
    except Exception as error:
        print(f"WARNING: MLflow run not logged ({type(error).__name__})", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True, help="pack directory from scripts.pin_valuation_data")
    parser.add_argument("--output", type=Path, required=True, help="new JSON file; existing files are not replaced")
    parser.add_argument("--no-mlflow", action="store_true",
                        help="do not log one MLflow run per market under data/mlflow")
    args = parser.parse_args(argv)
    try:
        payload = build_payload(args.data)
        text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n"
        mode = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        with os.fdopen(os.open(args.output, mode, 0o600), "w", encoding="utf-8") as handle:
            handle.write(text)
    except FileExistsError:
        print("ERROR: output already exists", file=sys.stderr)
        return 1
    except Exception as error:
        print(f"ERROR: pin model build failed ({type(error).__name__})", file=sys.stderr)
        if not args.no_mlflow:
            _log_run(lambda: pin_mlflow.record_failure(args.data, type(error).__name__, args.output.name))
        return 1
    if not args.no_mlflow:
        _log_run(lambda: pin_mlflow.record_payload(payload, output_name=args.output.name, params=RUN_PARAMS))
    print(json.dumps({m: {"status": v["status"], "reason": v["reason"]} for m, v in payload["markets"].items()},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
