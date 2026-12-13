"""Pin investigation over a scoped live read, with an optional calibrated model."""
from __future__ import annotations

import hashlib
import json
import math
import re
import time
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Literal

import numpy as np
import polars as pl
from pydantic import BaseModel, ConfigDict, Field, model_validator
from pyproj import Transformer

from scripts.pin_mlflow import load_champions, record_pin
from scripts.pin_valuation_data import live_transactions
from scripts.pin_valuation_model import MARKETS, RADIUS_M, features, interval_log, predict_log

SCHEMA_VERSION = 1
CELL_M = 100.0
MIN_LOCATIONS = 20
MIN_BAND_SITES = 10
DRAWS = 400
SEED = 20261206
RING_POINTS = 64
COLUMNS = ("market", "building_type", "trade_date", "known_on", "area_ping", "rooms", "age_years",
           "price_wan_ping", "x", "y", "location_group")
TO_3826 = Transformer.from_crs(4326, 3826, always_xy=True)
TO_4326 = Transformer.from_crs(3826, 4326, always_xy=True)


class PinRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    longitude: float = Field(ge=-180, le=180, allow_inf_nan=False)
    latitude: float = Field(ge=-90, le=90, allow_inf_nan=False)
    market: Literal["resale", "presale"]
    building_type: Literal["highrise", "midrise"]
    area_ping: float = Field(gt=0, allow_inf_nan=False)
    rooms: int = Field(ge=0)
    age_years: float | None = Field(default=None, ge=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def market_specific_fields(self):
        if self.market == "resale" and self.age_years is None:
            raise ValueError("resale requires age_years")
        if self.market == "presale" and self.age_years is not None:
            raise ValueError("presale must not include age_years")
        return self


@dataclass(frozen=True)
class ApprovedModels:
    revision: str
    as_of: date
    markets: dict[str, dict]


def load_models(path: Path | None) -> ApprovedModels | None:
    """Read the approved parameters only. The training dataset stays offline."""
    if path is None:
        return None
    try:
        payload = path.read_bytes()
        model = json.loads(payload)
        if model.get("schema_version") != SCHEMA_VERSION or not re.fullmatch(
            r"[a-f0-9]{64}", model.get("transactions_sha256", "")
        ):
            return None
        approved = {}
        for market in MARKETS:
            entry = model["markets"].get(market)
            if (isinstance(entry, dict) and entry.get("status") == "published"
                    and isinstance(entry.get("model"), dict) and isinstance(entry.get("calibration"), dict)):
                approved[market] = entry
        return ApprovedModels(hashlib.sha256(payload).hexdigest(), date.fromisoformat(model["as_of"]), approved)
    except (OSError, ValueError, AttributeError, TypeError, KeyError):
        return None


def load_registry() -> ApprovedModels:
    """Champion per market from the local MLflow registry. A market without a qualified champion abstains."""
    champions = load_champions()
    approved: dict[str, dict] = {}
    identities = []
    for market, champion in champions.items():
        payload = champion["payload"]
        approved[market] = {"status": "published", "as_of": payload["as_of"], "model": payload["model"],
                            "calibration": payload["calibration"], "version": champion["version"],
                            "payload_sha256": champion["payload_sha256"]}
        identities.append(f"{market}:{champion['version']}:{champion['payload_sha256']}")
    revision = hashlib.sha256("\n".join(sorted(identities)).encode()).hexdigest()
    as_of = min((date.fromisoformat(entry["as_of"]) for entry in approved.values()), default=date.min)
    return ApprovedModels(revision, as_of, approved)


def window_start(today: date) -> date:
    """Same calendar date five years earlier; 29 February rolls back to 28 February."""
    try:
        return today.replace(year=today.year - 5)
    except ValueError:
        return today.replace(year=today.year - 5, day=28)


def _display(value: float) -> float:
    """Round only for display: one decimal, half up."""
    return float(Decimal(repr(float(value))).quantize(Decimal("0.1"), ROUND_HALF_UP))


def _band(groups: list[list[float]], seed: int) -> tuple[float, float]:
    """95% percentile bootstrap of the median over location groups, resampled with replacement."""
    rng = np.random.default_rng(seed)
    sizes = np.array([len(g) for g in groups])
    flat = np.concatenate([np.asarray(g, dtype=float) for g in groups])
    site_of_row = np.repeat(np.arange(len(groups)), sizes)
    picks = rng.integers(0, len(groups), size=(DRAWS, len(groups)))
    medians = np.empty(DRAWS)
    for draw in range(DRAWS):
        multiplicity = np.bincount(picks[draw], minlength=len(groups))[site_of_row]
        medians[draw] = np.median(np.repeat(flat, multiplicity))
    lower, upper = np.percentile(medians, [2.5, 97.5])
    return float(lower), float(upper)


def _quarter(label: str, rows: list[dict], seed: int) -> dict:
    groups: dict[str, list[float]] = {}
    for row in rows:
        groups.setdefault(row["location_group"], []).append(float(row["price_wan_ping"]))
    median = float(np.median([r["price_wan_ping"] for r in rows])) if rows else None
    lower = upper = None
    if len(groups) >= MIN_BAND_SITES:
        lower, upper = (_display(v) for v in _band(list(groups.values()), seed))
    return {"quarter": label, "n": len(rows), "sites": len(groups),
            "median": _display(median) if median is not None else None, "lower": lower, "upper": upper}


def _quarters(start: date, today: date, rows: list[dict]) -> list[dict]:
    by_label: dict[str, list[dict]] = {}
    for row in rows:
        by_label.setdefault(_label(row["trade_date"]), []).append(row)
    labels = []
    year, quarter = start.year, (start.month - 1) // 3 + 1
    end = (today.year, (today.month - 1) // 3 + 1)
    while (year, quarter) <= end:
        labels.append(f"{year}-Q{quarter}")
        year, quarter = (year + 1, 1) if quarter == 4 else (year, quarter + 1)
    return [_quarter(label, by_label.get(label, []), SEED) for label in labels]


def _mean_band(sums: np.ndarray, counts: np.ndarray, seed: int) -> tuple[float, float]:
    """Resample locations and weight each sampled location by its transaction count."""
    rng = np.random.default_rng(seed)
    picks = rng.integers(0, len(sums), size=(DRAWS, len(sums)))
    means = sums[picks].sum(axis=1) / counts[picks].sum(axis=1)
    lower, upper = np.percentile(means, [2.5, 97.5])
    return float(lower), float(upper)


def _year(year: int, rows: list[dict], partial: bool, band: bool) -> dict:
    totals: dict[object, list[float]] = {}  # location group -> [price sum, row count]
    for row in rows:
        total = totals.setdefault(row["location_group"], [0.0, 0])
        total[0] += float(row["price_wan_ping"])
        total[1] += 1
    n = len(rows)
    mean = sum(total[0] for total in totals.values()) / n if n else None
    lower = upper = None
    if band and len(totals) >= MIN_BAND_SITES:
        sums, counts = (np.array(column, dtype=float) for column in zip(*totals.values()))
        lower, upper = (_display(v) for v in _mean_band(sums, counts, SEED))
    return {"year": year, "n": n, "sites": len(totals), "mean": _display(mean) if mean is not None else None,
            "lower": lower, "upper": upper, "partial": partial}


def _years(start: date, today: date, rows: list[dict], band: bool) -> list[dict]:
    """Calendar years from the window's first year to today's year. A year is partial when the window does not
    cover all of it, which can only happen at the two endpoints. Years with no deals stay in as gaps."""
    by_year: dict[int, list[dict]] = {}
    for row in rows:
        by_year.setdefault(row["trade_date"].year, []).append(row)
    years = []
    for year in range(start.year, today.year + 1):
        partial = date(year, 1, 1) < start or date(year, 12, 31) > today
        years.append(_year(year, by_year.get(year, []), partial, band))
    return years


def _label(day: date) -> str:
    return f"{day.year}-Q{(day.month - 1) // 3 + 1}"


def _points(rows: list[dict]) -> dict:
    cells: dict[tuple[int, int], int] = {}
    for row in rows:
        key = (math.floor(row["x"] / CELL_M), math.floor(row["y"] / CELL_M))
        cells[key] = cells.get(key, 0) + 1
    features = []
    for (i, j), n in sorted(cells.items()):
        lon, lat = TO_4326.transform((i + 0.5) * CELL_M, (j + 0.5) * CELL_M)
        features.append({"type": "Feature", "geometry": {"type": "Point", "coordinates": [lon, lat]},
                         "properties": {"n": n}})
    return {"type": "FeatureCollection", "features": features}


def _range(x0: float, y0: float) -> dict:
    ring = []
    for k in range(RING_POINTS):
        angle = 2 * math.pi * k / RING_POINTS
        ring.append(list(TO_4326.transform(x0 + RADIUS_M * math.cos(angle), y0 + RADIUS_M * math.sin(angle))))
    ring.append(ring[0])
    return {"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {"radius_m": int(RADIUS_M)},
         "geometry": {"type": "Polygon", "coordinates": [ring]}}]}


def overview(rows: list[dict], x0: float, y0: float, today: date, presale: list[dict]) -> dict:
    """History around a pin without an estimate. Rows: trade_date, price_wan_ping, x, y, location_group.
    Yearly arithmetic means over the rolling five-year window; resale carries a 95% band, presale does not.
    `presale` has the same shape and is reported apart, so the counts above stay existing homes only."""
    start = window_start(today)
    return {"n": len(rows), "sites": len({row["location_group"] for row in rows}),
            "latest_trade_date": max((row["trade_date"] for row in rows)).isoformat() if rows else None,
            "points": _points(rows), "range": _range(x0, y0), "years": _years(start, today, rows, band=True),
            "presale": {"n": len(presale), "years": _years(start, today, presale, band=False)}}


def _estimate(models: ApprovedModels, request: PinRequest, rows: list[dict], x0: float, y0: float,
              today: date) -> dict | None:
    model = models.markets.get(request.market)
    if model is None or date.fromisoformat(model.get("as_of", models.as_of.isoformat())) > today:
        return None
    try:
        target = {"x": x0, "y": y0, "market": request.market, "area_ping": request.area_ping, "rooms": request.rooms,
                  "trade_date": today, "age_years": request.age_years, "building_type": request.building_type}
        log_prediction = float(predict_log(model["model"], target, rows))
        model_sites = len({row["location_group"] for row in rows if features(row) is not None})
        band = interval_log(model["calibration"], log_prediction, model_sites)
        if band is None or not band[0] <= log_prediction <= band[1]:
            return None
        value, lower, upper = (_display(math.exp(v)) for v in (log_prediction, *band))
        if not (0 < lower <= value <= upper and math.isfinite(upper)):
            return None
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return None
    return {"value": value, "lower": lower, "upper": upper, "level": 0.8}


def investigate(frame: pl.DataFrame | None, request: PinRequest, today: date,
                models: ApprovedModels | None = None) -> dict:
    """Structured answer for one pin. Every valid pin gets a status, including out-of-scope ones."""
    start = window_start(today)
    x0, y0 = (float(v) for v in TO_3826.transform(request.longitude, request.latitude))
    is_projectable = math.isfinite(x0) and math.isfinite(y0)
    body = {"revision": None, "model_revision": models.revision if models else None,
            "as_of": today.isoformat(), "latest_trade_date": None,
            "window_start": start.isoformat(), "radius_m": int(RADIUS_M), "n": 0, "sites": 0,
            "status": "data_unavailable", "points": _points([]),
            "range": _range(x0, y0) if is_projectable else _points([]),
            "quarters": [], "estimate": None}
    if frame is None:
        return body
    candidates = frame.filter(
        (pl.col("market") == request.market) & (pl.col("building_type") == request.building_type)
        & pl.col("x").is_not_null() & pl.col("y").is_not_null() & pl.col("location_group").is_not_null())
    scoped = candidates.filter(
        (pl.col("trade_date") >= start) & (pl.col("trade_date") <= today) & (pl.col("known_on") <= today)
        & (pl.col("price_wan_ping") > 0)
        & (((pl.col("x") - x0) ** 2 + (pl.col("y") - y0) ** 2) <= RADIUS_M ** 2))
    evidence = f"{today}:{request.market}:{request.building_type}\n" + scoped.write_csv()
    body["revision"] = hashlib.sha256(evidence.encode()).hexdigest()
    if candidates.height == 0:
        body["status"] = "points_unavailable"
        return body
    rows = scoped.select(COLUMNS).to_dicts()
    sites = len({row["location_group"] for row in rows})
    if rows:
        body["latest_trade_date"] = max(row["trade_date"] for row in rows).isoformat()
    body.update(n=len(rows), sites=sites, points=_points(rows),
                quarters=_quarters(start, today, rows))
    if sites < MIN_LOCATIONS:
        body["status"] = "insufficient_samples"
        return body
    estimate = None
    if models is not None:
        estimate = _estimate(models, request, rows, x0, y0, today)
    body["estimate"] = estimate
    body["status"] = "ok" if estimate is not None else "model_unavailable"
    return body


def _observe(models: ApprovedModels | None, request: PinRequest, today: date, result: dict, seconds: float) -> None:
    """Aggregate only: market, version label, status, interval width and duration. Never raises."""
    try:
        entry = models.markets.get(request.market) if models is not None else None
        version = "none" if models is None else str(entry.get("version", "file")) if entry else "none"
        estimate = result.get("estimate")
        width = estimate["upper"] - estimate["lower"] if estimate else 0.0
        record_pin(request.market, version, result["status"], width, seconds * 1000.0, today)
    except Exception:  # noqa: BLE001
        return


def live_pin_query(mains, archives, state: Path, *, presale_points: Path | None = None,
                   model_path: Path | None = None, registry: bool = False):
    read = live_transactions(mains, archives, state, presale_points)
    models = load_registry() if registry else load_models(model_path)

    def answer(request: PinRequest, today: date) -> dict:
        x, y = TO_3826.transform(request.longitude, request.latitude)
        if not (math.isfinite(x) and math.isfinite(y)):
            return investigate(None, request, today, models)
        bounds = TO_4326.transform_bounds(x - RADIUS_M, y - RADIUS_M, x + RADIUS_M, y + RADIUS_M)
        return investigate(read(request.market, today, bounds), request, today, models)

    def query(request: PinRequest, today: date) -> dict:
        started = time.perf_counter()
        try:
            result = answer(request, today)
        except Exception:
            _observe(models, request, today, {"status": "error"}, time.perf_counter() - started)
            raise
        _observe(models, request, today, result, time.perf_counter() - started)
        return result

    return query
