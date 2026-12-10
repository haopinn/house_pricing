"""Gradient-boosted trees on log price per ping: scikit-learn trains offline, prediction needs only numpy and polars.

Offline fit (CLI-free): train, export and fit. The exported dict is plain JSON; predict_log walks it with evaluate_trees.
Evaluation protocol (CLI): python -m scripts.tree_model evaluate|verify --output NEW.json
Publishing (CLI): python -m scripts.tree_model publish --verification FILE --output NEW_MODEL.json
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import polars as pl

from scripts import hedonic_model
from scripts.hedonic_model import BUILDING_TYPES
from scripts.pin_valuation_data import COUNTIES, _archive_index, raw_archives

PRIOR_WEIGHT = 20  # pseudo-rows at the overall mean in the town level
BIG = sys.float_info.max  # stands in for +infinity thresholds, which JSON cannot hold

# (origin, last test day). SELECT chooses the arm; CONFIRM is looked at once, for the chosen arm and Ridge.
SELECT = ((date(2025, 1, 1), date(2025, 7, 1)), (date(2025, 7, 1), date(2025, 12, 29)))
CONFIRM = (date(2026, 1, 1), date(2026, 6, 10))
CHOSEN = "tree_coords"  # the arm that CONFIRM selected
VERIFY = (date(2026, 6, 11), date(2026, 12, 10))  # deals after CONFIRM, looked at once for the final check
ARMS = {"tree": (False, False), "tree_presale": (False, True), "tree_coords": (True, False),
        "tree_presale_coords": (True, True)}  # arm -> (coords, presale)
MIN_TEST = 500
SANE_PRICE = (2.0, 500.0)  # 萬元/坪; outside is a typing error, such as an area of 0.003 ping
AVAILABLE_DAYS = 90
CAL_DAYS = 91
BLOCK_M = 2000.0
FOLDS = 5
QUANTILE = 0.8
MIN_COUNTY_CAL = 100
MIN_COUNTY_TEST = 100
SEASON = re.compile(r"season=(\d+)S([1-4])")  # ROC year and quarter, e.g. season=114S3
QUARTER_END = {1: (3, 31), 2: (6, 30), 3: (9, 30), 4: (12, 31)}
TREE_NOT_BELOW_RIDGE = "時間留出：樹模型誤差未低於 Ridge"
COVERAGE_OFF = "80% 區間覆蓋率不在 75–85%"


def train(X: np.ndarray, y: np.ndarray):
    from sklearn.ensemble import HistGradientBoostingRegressor

    model = HistGradientBoostingRegressor(max_iter=400, learning_rate=0.08, min_samples_leaf=40,
                                          early_stopping=False, random_state=0)
    return model.fit(X, y)


def export(estimator) -> dict:
    baseline = float(np.asarray(estimator._baseline_prediction).ravel()[0])
    trees = []
    for predictors in estimator._predictors:  # shortcut: reads scikit-learn's private tree nodes, switch to LightGBM's dump_model if an upgrade breaks test_tree_model
        nodes = predictors[0].nodes
        leaf = nodes["is_leaf"].astype(bool)
        trees.append({
            "feature": np.where(leaf, -1, nodes["feature_idx"]).astype(int).tolist(),
            "threshold": np.where(leaf, 0.0, np.minimum(nodes["num_threshold"].astype(float), BIG)).tolist(),
            "nan_left": np.where(leaf, False, nodes["missing_go_to_left"].astype(bool)).tolist(),
            "left": np.where(leaf, 0, nodes["left"]).astype(int).tolist(),
            "right": np.where(leaf, 0, nodes["right"]).astype(int).tolist(),
            "value": nodes["value"].astype(float).tolist(),
        })
    return {"baseline": baseline, "trees": trees}


def evaluate_trees(exported: dict, X) -> np.ndarray:
    X = np.asarray(X, dtype=float)
    out = np.full(len(X), exported["baseline"], dtype=float)
    for tree in exported["trees"]:
        feature = np.asarray(tree["feature"], dtype=int)
        threshold = np.asarray(tree["threshold"], dtype=float)
        nan_left = np.asarray(tree["nan_left"], dtype=bool)
        left, right = np.asarray(tree["left"], dtype=int), np.asarray(tree["right"], dtype=int)
        value = np.asarray(tree["value"], dtype=float)
        node = np.zeros(len(X), dtype=int)
        while True:
            rows = np.flatnonzero(feature[node] >= 0)
            if rows.size == 0:
                break
            at = node[rows]
            x = X[rows, feature[at]]
            go_left = np.where(np.isnan(x), nan_left[at], x <= threshold[at])
            node[rows] = np.where(go_left, left[at], right[at])
        out += value[node]
    return out


def _key(frame: pl.DataFrame) -> list[str]:
    return [f"{c}{t}" for c, t in zip(frame["county"].to_list(), frame["town"].to_list())]


def _matrix(frame: pl.DataFrame, towns: dict, coords: bool, presale: bool) -> np.ndarray:
    trade, kind = frame["trade_date"], frame["building_type"].to_list()
    columns = [
        np.log(frame["area_ping"].cast(pl.Float64).to_numpy()),
        frame["rooms"].cast(pl.Float64).to_numpy(),
        (trade.dt.year() * 12 + trade.dt.month()).cast(pl.Float64).to_numpy(),
        np.array([k == "midrise" for k in kind], dtype=float),
        np.array([k == "apartment" for k in kind], dtype=float),
        frame["age_years"].cast(pl.Float64).fill_null(math.nan).to_numpy(),
        np.array([towns[k] for k in _key(frame)], dtype=float),
    ]
    if coords:
        columns += [frame[c].cast(pl.Float64).fill_null(math.nan).to_numpy() for c in ("x", "y")]
    if presale:
        columns.append(frame["presale"].fill_null(False).cast(pl.Float64).to_numpy())
    return np.column_stack(columns)


def fit(frame: pl.DataFrame, *, coords: bool = False, presale: bool = False) -> dict:
    usable = frame.filter(pl.col("price_wan_ping").is_not_null() & (pl.col("price_wan_ping") > 0)
                          & pl.col("area_ping").is_not_null() & (pl.col("area_ping") > 0)
                          & pl.col("rooms").is_not_null() & pl.col("trade_date").is_not_null())
    if not presale:
        usable = usable.filter(~pl.col("presale").fill_null(False))
    # Town levels use existing (non-presale) homes only; towns seen only in presale rows get the overall mean.
    ref = usable.filter(~pl.col("presale").fill_null(False))
    log_ref = np.log(ref["price_wan_ping"].to_numpy())
    mean = float(log_ref.mean())
    sums, counts = defaultdict(float), defaultdict(int)
    for key, value in zip(_key(ref), log_ref):
        sums[key] += float(value)
        counts[key] += 1
    towns = {key: (sums[key] + PRIOR_WEIGHT * mean) / (counts[key] + PRIOR_WEIGHT) if key in counts else mean
             for key in sorted(set(_key(usable)))}
    X = _matrix(usable, towns, coords, presale)
    y = np.log(usable["price_wan_ping"].to_numpy())
    estimator = train(X, y)
    return {"coords": coords, "presale": presale, "towns": towns, **export(estimator)}


def predict_log(model: dict, frame: pl.DataFrame) -> np.ndarray:
    if frame.height == 0:
        return np.zeros(0)
    if any(key not in model["towns"] for key in _key(frame)):
        raise ValueError("unknown town")
    if any(kind not in BUILDING_TYPES for kind in frame["building_type"].to_list()):
        raise ValueError("unknown building type")
    if frame["trade_date"].null_count() or frame["rooms"].null_count():
        raise ValueError("target lacks trade_date or rooms")
    area = frame["area_ping"]
    if area.null_count() or (area.drop_nulls() <= 0).any():
        raise ValueError("area must be positive")
    return evaluate_trees(model, _matrix(frame, model["towns"], model["coords"], model["presale"]))


def release_days(archives) -> dict[str, date]:
    """Day each release became public: the last day of its season, or the capture day for the newest package."""
    days = {}
    for release, (path, captured) in _archive_index(archives).items():
        season = next((m for m in map(SEASON.fullmatch, path.parts) if m), None)
        if season is not None:
            days[release] = date(int(season[1]) + 1911, *QUARTER_END[int(season[2])])
        elif captured is not None:
            days[release] = captured
    return days


def evaluation_frame(book, points: pl.DataFrame, days: dict[str, date]) -> pl.DataFrame:
    located = (book.members.join(points.select("release", "row_id", "x", "y"), on=["release", "row_id"])
               .sort(["release", "row_id"])
               .unique(subset="deal_id", keep="first", maintain_order=True)
               .select("deal_id", "x", "y"))
    released = pl.DataFrame([{"release": r, "released_on": d} for r, d in days.items()],
                            schema={"release": pl.String, "released_on": pl.Date})
    first_release = book.members.join(released, on="release").group_by("deal_id").agg(pl.col("released_on").min())
    return (book.deals.join(located, on="deal_id", how="left")
            .join(first_release, on="deal_id", how="left")
            .with_columns(available_on=pl.max_horizontal(pl.col("trade_date").dt.offset_by(f"{AVAILABLE_DAYS}d"),
                                                         pl.col("released_on")))
            .drop("released_on"))


def split(frame: pl.DataFrame, origin: date, end: date) -> tuple[pl.DataFrame, pl.DataFrame, pl.DataFrame]:
    """(fit, calibration, test). Only existing homes with an age are calibrated and tested."""
    cut = origin - timedelta(days=CAL_DAYS)
    existing = ~pl.col("presale").fill_null(False) & pl.col("age_years").is_not_null()
    fit_rows = frame.filter(pl.col("available_on") <= cut)
    calibration = frame.filter((pl.col("available_on") > cut) & (pl.col("available_on") <= origin) & existing)
    test = frame.filter((pl.col("trade_date") >= origin) & (pl.col("trade_date") <= end) & existing)
    return fit_rows, calibration, test


def _fold(frame: pl.DataFrame) -> np.ndarray:
    bx = np.floor(frame["x"].to_numpy() / BLOCK_M).astype(np.int64)
    by = np.floor(frame["y"].to_numpy() / BLOCK_M).astype(np.int64)
    return (bx * 7919 + by * 104729) % FOLDS


def block_folds(train: pl.DataFrame, test: pl.DataFrame):
    """Yield (training, held-out) for each 2 km square fold; a square never sits on both sides."""
    train_fold, test_fold = _fold(train), _fold(test)
    for k in range(FOLDS):
        yield train.filter(pl.Series(train_fold != k)), test.filter(pl.Series(test_fold == k))


def half_widths(residuals, counties) -> dict:
    absolute = np.abs(np.asarray(residuals, dtype=float))
    names = np.asarray(counties, dtype=object)
    per_county = {}
    for county in sorted(set(counties)):
        mask = names == county
        if mask.sum() >= MIN_COUNTY_CAL:
            per_county[county] = float(np.quantile(absolute[mask], QUANTILE))
    return {"default": float(np.quantile(absolute, QUANTILE)), "counties": per_county}


def paired_interval(diff, towns) -> tuple[float, float]:
    """95% bootstrap interval of the mean difference, resampling whole towns."""
    diff = np.asarray(diff, dtype=float)
    names, town = np.unique(np.asarray(towns, dtype=str), return_inverse=True)
    sums = np.bincount(town, weights=diff, minlength=len(names))
    counts = np.bincount(town, minlength=len(names)).astype(float)
    picks = np.random.default_rng(0).integers(0, len(names), size=(1000, len(names)))
    means = sums[picks].sum(axis=1) / counts[picks].sum(axis=1)
    low, high = np.percentile(means, [2.5, 97.5])
    return float(low), float(high)


def choose(errors: dict[str, list[float]]) -> str:
    return min(errors, key=lambda arm: float(np.mean(errors[arm])))


def verdict(ridge: float, tree: float, coverage: float) -> list[str]:
    """Reasons, in Traditional Chinese, why the final check fails. Empty when it passes."""
    checks = [(tree < ridge, TREE_NOT_BELOW_RIDGE), (0.75 <= coverage <= 0.85, COVERAGE_OFF)]
    return [reason for passed, reason in checks if not passed]


def gate(confirm: dict) -> list[str]:
    """Reasons, in Traditional Chinese, why the tree must not replace Ridge. Empty when it may."""
    temporal, spatial = confirm["temporal"], confirm["spatial"]
    checks = [
        (temporal["tree"] < temporal["ridge"], TREE_NOT_BELOW_RIDGE),
        (temporal["interval"][1] < 0, "時間留出：誤差差距的 95% 區間上界未低於 0"),
        (spatial["tree"] < spatial["ridge"], "空間區塊留出：樹模型誤差未低於 Ridge"),
        (confirm["spatiotemporal"]["tree"] < confirm["spatiotemporal"]["ridge"], "時空留出：樹模型誤差未低於 Ridge"),
        (confirm["taipei"]["tree"] < confirm["taipei"]["ridge"], "雙北：樹模型誤差未低於 Ridge"),
        (0.75 <= confirm["coverage"] <= 0.85, COVERAGE_OFF),
    ]
    return [reason for passed, reason in checks if not passed]


def _ridge_rows(frame: pl.DataFrame) -> pl.DataFrame:
    return frame.filter(~pl.col("presale").fill_null(False) & pl.col("age_years").is_not_null())


def _towns_of(frame: pl.DataFrame) -> set[str]:
    return set(_key(_ridge_rows(frame)))


def _ridge_prices(train: pl.DataFrame, test: pl.DataFrame) -> np.ndarray:
    model = hedonic_model.fit(_ridge_rows(train).to_dicts())
    X = hedonic_model._design(test.to_dicts(), model["towns"])
    return np.exp(hedonic_model._linear(model["ridge"], X))


def _located(frame: pl.DataFrame) -> pl.DataFrame:
    return frame.filter(pl.col("x").is_not_null())


def _mean(values) -> float:
    return float(np.mean(values))


def _mae(actual, predicted) -> float:
    return float(np.mean(np.abs(actual - predicted)))


def _usable(frame: pl.DataFrame) -> pl.DataFrame:
    return frame.filter(pl.col("rooms").is_not_null() & pl.col("area_ping").is_not_null() & (pl.col("area_ping") > 0)
                        & pl.col("price_wan_ping").is_between(*SANE_PRICE))


def _window(frame: pl.DataFrame, origin: date, end: date) -> tuple[pl.DataFrame, pl.DataFrame, pl.DataFrame]:
    """(fit, calibration, test) of one window, limited to towns in the Ridge rows. Checks the test count before any fit."""
    fit_rows, calibration, test = split(frame, origin, end)
    in_ridge = pl.concat_str(["county", "town"]).is_in(sorted(_towns_of(fit_rows)))
    calibration, test = calibration.filter(in_ridge), test.filter(in_ridge)
    if _located(test).height < MIN_TEST:
        raise ValueError("too few located test deals")
    return fit_rows, calibration, test


def _block_cv(train: pl.DataFrame, test: pl.DataFrame, coords: bool, presale: bool) -> dict:
    ridge_errors, tree_errors = [], []
    for training, held in block_folds(train, test):
        towns = sorted(_towns_of(training))
        if not towns:
            continue
        held = held.filter(pl.concat_str(["county", "town"]).is_in(towns))
        if held.height == 0:
            continue
        actual = held["price_wan_ping"].to_numpy()
        model = fit(training, coords=coords, presale=presale)
        tree_errors.append(np.abs(actual - np.exp(predict_log(model, held))))
        ridge_errors.append(np.abs(actual - _ridge_prices(training, held)))
    if not ridge_errors:
        raise ValueError("no block fold has both training and held-out deals")
    return {"n": int(sum(len(e) for e in ridge_errors)), "ridge": _mean(np.concatenate(ridge_errors)),
            "tree": _mean(np.concatenate(tree_errors))}


def compare(frame: pl.DataFrame, arm: str, origin: date, end: date) -> dict:
    """One arm against Ridge on one window: temporal, Taipei, interval coverage and counties."""
    coords, presale = ARMS[arm]
    fit_rows, calibration, test = _window(frame, origin, end)
    calibration = _located(calibration)  # intervals are calibrated on located deals, like the located test
    if calibration.height == 0:
        raise ValueError("too few located calibration deals")
    model = fit(fit_rows, coords=coords, presale=presale)
    actual = test["price_wan_ping"].to_numpy()
    loc = test["x"].is_not_null().to_numpy()
    county_of = test["county"].to_numpy()
    keys = np.asarray(_key(test), dtype=str)
    tree_log = predict_log(model, test)
    tree_err = np.abs(actual - np.exp(tree_log))
    ridge_err = np.abs(actual - _ridge_prices(fit_rows, test))

    temporal = {"n": int(loc.sum()), "ridge": _mean(ridge_err[loc]), "tree": _mean(tree_err[loc]),
                "interval": list(paired_interval(tree_err[loc] - ridge_err[loc], keys[loc])),
                "all": {"n": test.height, "ridge": _mean(ridge_err), "tree": _mean(tree_err)}}

    fit_taipei = fit_rows.filter(pl.col("county").is_in(COUNTIES))
    taipei = loc & np.isin(county_of, COUNTIES) & np.isin(keys, np.array(sorted(_towns_of(fit_taipei)), dtype=str))
    taipei_test = test.filter(pl.Series(taipei))
    taipei_ridge = np.abs(taipei_test["price_wan_ping"].to_numpy() - _ridge_prices(fit_taipei, taipei_test))
    taipei_block = {"n": int(taipei.sum()), "ridge": _mean(taipei_ridge), "tree": _mean(tree_err[taipei])}

    residual = np.log(calibration["price_wan_ping"].to_numpy()) - predict_log(model, calibration)
    widths = half_widths(residual, calibration["county"].to_list())
    width = np.array([widths["counties"].get(c, widths["default"]) for c in county_of], dtype=float)
    covered = np.abs(np.log(actual) - tree_log) <= width
    coverage = _mean(covered[loc])

    counties = []
    for name in sorted(set(county_of[loc])):
        mask = loc & (county_of == name)
        counties.append({"county": name, "n": int(mask.sum()), "ridge": _mean(ridge_err[mask]),
                         "tree": _mean(tree_err[mask]), "coverage": _mean(covered[mask]),
                         "thin": bool(mask.sum() < MIN_COUNTY_TEST)})
    return {"temporal": temporal, "taipei": taipei_block, "coverage": coverage, "counties": counties}


def evaluate(frame: pl.DataFrame) -> dict:
    frame = _usable(frame)
    parts = {window: _window(frame, *window) for window in (*SELECT, CONFIRM)}  # every window checked before any fit

    selection, selection_ridge = {arm: [] for arm in ARMS}, []
    for window in SELECT:
        fit_rows, _calibration, test = parts[window]
        located = _located(test)
        actual = located["price_wan_ping"].to_numpy()
        for arm, (coords, presale) in ARMS.items():
            model = fit(fit_rows, coords=coords, presale=presale)
            selection[arm].append(_mae(actual, np.exp(predict_log(model, located))))
        selection_ridge.append(_mae(actual, _ridge_prices(fit_rows, located)))
    chosen = choose(selection)

    confirm = compare(frame, chosen, *CONFIRM)
    coords, presale = ARMS[chosen]
    fit_rows, _calibration, test = parts[CONFIRM]
    located_test = _located(test)
    confirm["spatial"] = _block_cv(_located(frame).filter(pl.col("trade_date") <= CONFIRM[1]), located_test,
                                   coords, presale)
    confirm["spatiotemporal"] = _block_cv(_located(fit_rows), located_test, coords, presale)
    failures = gate(confirm)
    return {"chosen": chosen, "selection": selection, "selection_ridge": selection_ridge, "confirm": confirm,
            "failures": failures, "passed": not failures}


def verify(frame: pl.DataFrame) -> dict:
    """The chosen arm against Ridge on the deals after CONFIRM, with the verdict. Nothing is published here."""
    result = compare(_usable(frame), CHOSEN, *VERIFY)
    result["failures"] = verdict(result["temporal"]["ridge"], result["temporal"]["tree"], result["coverage"])
    result["passed"] = not result["failures"]
    return result


def _require_passed(verification) -> None:
    if not isinstance(verification, dict) or verification.get("passed") is not True:
        raise ValueError("verification did not pass; nothing is published")


def publish(frame: pl.DataFrame, verification: dict, as_of: date) -> dict:
    """The experimental payload for hedonic_model.load_hedonic. Uses only deals public on as_of."""
    _require_passed(verification)
    frame = _usable(frame)
    coords, presale = ARMS[CHOSEN]
    fit_rows, calibration, _test = split(frame, as_of, as_of)  # calibration: the 91 days up to as_of
    calibration_model = fit(fit_rows, coords=coords, presale=presale)
    calibration = _located(calibration).filter(
        pl.concat_str(["county", "town"]).is_in(sorted(calibration_model["towns"])))
    if calibration.height == 0:
        raise ValueError("too few located calibration deals")
    residual = np.log(calibration["price_wan_ping"].to_numpy()) - predict_log(calibration_model, calibration)
    half = half_widths(residual, calibration["county"].to_list())

    known = frame.filter(pl.col("available_on") <= as_of)
    model = fit(known, coords=coords, presale=presale)
    homes = known.filter(~pl.col("presale").fill_null(False) & pl.col("age_years").is_not_null())
    if homes.height > 50_000:  # the bootstrap is slow
        homes = homes.sample(50_000, seed=0)
    temporal = verification["temporal"]
    payload = {"schema_version": hedonic_model.SCHEMA_VERSION, "kind": hedonic_model.TREE_KIND,
               "status": "experimental", "reason": None, "as_of": as_of.isoformat(), "model": model,
               "half_width_log": half,
               "metrics": {"mae": temporal["tree"], "ridge_mae": temporal["ridge"], "n_test": temporal["n"],
                           "coverage": verification["coverage"],
                           "counties": {c["county"]: c["tree"] for c in verification["counties"] if not c["thin"]}},
               "effects": hedonic_model.effects(homes.to_dicts())}
    payload["version"] = hedonic_model._version(payload)
    return payload


def _load_frame(today: date) -> pl.DataFrame:
    # Imported here: app.analysis_query imports this module.
    from app.analysis_query import load_book, read_points
    from scripts.geocode_moa_locations import STATE, release_paths

    book = load_book(release_paths(), raw_archives(), today)
    return evaluation_frame(book, read_points(STATE)[0], release_days(raw_archives()))


def _write_json(result: dict, output: Path) -> None:
    text = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n"
    with os.fdopen(os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as handle:
        handle.write(text)
    print(text, end="")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    new_file = "new JSON file; existing files are not replaced"
    run = commands.add_parser("evaluate", help="write the evaluation protocol result to a new JSON file")
    run.add_argument("--output", type=Path, required=True, help=new_file)
    check = commands.add_parser("verify", help="write the final check of the chosen arm against Ridge")
    check.add_argument("--output", type=Path, required=True, help=new_file)
    ship = commands.add_parser("publish", help="write the experimental model after a passed verify")
    ship.add_argument("--verification", type=Path, required=True, help="JSON file written by verify")
    ship.add_argument("--output", type=Path, required=True, help=new_file)
    args = parser.parse_args(argv)
    if args.output.exists():
        print("ERROR: output already exists", file=sys.stderr)
        return 1
    verification = None
    if args.command == "publish":
        try:
            verification = json.loads(args.verification.read_text(encoding="utf-8"))
            _require_passed(verification)
        except (OSError, ValueError):
            print("ERROR: verification is missing, unreadable or did not pass", file=sys.stderr)
            return 1
    # Imported here: scripts.p0b_data is only needed for the valuation date.
    from scripts.p0b_data import taipei_today

    today = taipei_today()
    try:
        if args.command == "publish":
            payload = publish(_load_frame(today), verification, today)
            hedonic_model.save(payload, args.output)
            print(json.dumps({"version": payload["version"], "metrics": payload["metrics"],
                              "half_width_log": payload["half_width_log"]}, ensure_ascii=False, indent=2))
            return 0
        result = (verify if args.command == "verify" else evaluate)(_load_frame(today))
        result["as_of"] = today.isoformat()
        _write_json(result, args.output)
    except ValueError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    except FileExistsError:
        print("ERROR: output already exists", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
