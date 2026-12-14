"""Investment scatter metrics for 500 m cells near the pin or administrative districts.

Cells use located deals inside the circle. Districts include sales and rents without coordinates.
Both use 萬元/坪 internally and report rent in 元/坪/月. Each result carries its parameterised SQL.
"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any

import polars as pl

from app.analysis_query import CITIES_WITHOUT_DISTRICTS, MIN_SAMPLE_N, period_start
from scripts.moa_villages import Boundary
from scripts.pin_valuation_data import ALL_COUNTIES, RENT_LEASE, RENT_REQUIRED

SCOPES = ("county", "county_and_neighbors", "mainland")
SEASON = re.compile(r"(?:^|/)season=(\d{3})S([1-4])/")  # ROC year + quarter, e.g. season=112S1 is 2023 Q1
ROC_OFFSET = 1911

# Sales: resale only, both endpoint years, and every deal's county/town (new-city rows use the city name as town).
# Nonpositive prices are counted, then left out of the medians.
SALES = """WITH sales AS (
    SELECT county,
           CASE WHEN list_contains($cities, county) THEN county ELSE town END AS town,
           trade_date, price_wan_ping
    FROM deals
    WHERE kind = 'resale' AND list_contains($counties, county) AND list_contains($types, building_type)
)
SELECT county, town,
    count(*) FILTER (WHERE year(trade_date) = $start_year AND price_wan_ping > 0) AS n_start,
    quantile_cont(price_wan_ping, 0.5) FILTER (WHERE year(trade_date) = $start_year AND price_wan_ping > 0) AS first_median,
    count(*) FILTER (WHERE year(trade_date) = $end_year AND price_wan_ping > 0) AS n_end,
    quantile_cont(price_wan_ping, 0.5) FILTER (WHERE year(trade_date) = $end_year AND price_wan_ping > 0) AS last_median,
    count(*) FILTER (WHERE year(trade_date) IN ($start_year, $end_year) AND price_wan_ping <= 0) AS nonpositive
FROM sales
GROUP BY county, town"""

# Rents: kind 'rent' in 萬元/坪 per month, end year only.
RENTS = """WITH rents AS (
    SELECT county,
           CASE WHEN list_contains($cities, county) THEN county ELSE town END AS town,
           trade_date, price_wan_ping
    FROM deals
    WHERE kind = 'rent' AND list_contains($counties, county) AND list_contains($types, building_type)
)
SELECT county, town,
    count(*) FILTER (WHERE year(trade_date) = $end_year AND price_wan_ping > 0) AS n_rent,
    quantile_cont(price_wan_ping, 0.5) FILTER (WHERE year(trade_date) = $end_year AND price_wan_ping > 0) AS rent_median,
    count(*) FILTER (WHERE year(trade_date) = $end_year AND price_wan_ping <= 0) AS nonpositive
FROM rents
GROUP BY county, town"""


# Grid: located resale at both endpoint years and located rent at the end year, inside the circle, grouped by
# stable 500 m squares. Administrative boundaries are ignored. Nonpositive prices are counted, not medianed.
GRID_CELL_M = 500
GRID = f"""WITH pinned AS (
    SELECT CAST(floor(x / {GRID_CELL_M}) AS BIGINT) AS cx,
           CAST(floor(y / {GRID_CELL_M}) AS BIGINT) AS cy,
           kind, price_wan_ping, trade_date
    FROM located_deals
    WHERE x IS NOT NULL
      AND power(x - $px, 2) + power(y - $py, 2) <= power($radius_m, 2)
      AND list_contains($types, building_type)
      AND ((kind = 'resale' AND year(trade_date) IN ($start_year, $end_year))
           OR (kind = 'rent' AND year(trade_date) = $end_year))
)
SELECT cx, cy,
    count(*) FILTER (WHERE kind = 'resale' AND year(trade_date) = $start_year AND price_wan_ping > 0) AS n_start,
    quantile_cont(price_wan_ping, 0.5) FILTER (WHERE kind = 'resale' AND year(trade_date) = $start_year AND price_wan_ping > 0) AS first_median,
    count(*) FILTER (WHERE kind = 'resale' AND year(trade_date) = $end_year AND price_wan_ping > 0) AS n_end,
    quantile_cont(price_wan_ping, 0.5) FILTER (WHERE kind = 'resale' AND year(trade_date) = $end_year AND price_wan_ping > 0) AS last_median,
    count(*) FILTER (WHERE kind = 'rent' AND price_wan_ping > 0) AS n_rent,
    quantile_cont(price_wan_ping, 0.5) FILTER (WHERE kind = 'rent' AND price_wan_ping > 0) AS rent_median,
    count(*) FILTER (WHERE price_wan_ping <= 0) AS nonpositive
FROM pinned
GROUP BY cx, cy
ORDER BY cx, cy"""


# ---------- complete years for the chart window ----------

def _season(path: str | Path) -> tuple[int, int] | None:
    """(AD year, quarter) from a path like .../season=112S1/sha256-.../main.parquet; None for anything else."""
    match = SEASON.search(Path(path).as_posix())
    if match is None:
        return None
    return int(match.group(1)) + ROC_OFFSET, int(match.group(2))


def _complete(paths) -> dict[int, list[str]]:
    """Years that have all four quarters, mapped to their release paths."""
    by_year: dict[int, dict[int, list[str]]] = defaultdict(lambda: defaultdict(list))
    for path in paths:
        season = _season(path)
        if season is not None:
            year, quarter = season
            by_year[year][quarter].append(str(path))
    return {year: [p for group in quarters.values() for p in group]
            for year, quarters in by_year.items() if set(quarters) == {1, 2, 3, 4}}


def _columns_ok(path: str) -> bool:
    """True when the release has every rent column the metrics read."""
    try:
        fields = pl.read_parquet_schema(path)
    except (OSError, pl.exceptions.PolarsError):
        return False
    return set(RENT_REQUIRED + RENT_LEASE) <= set(fields)


def complete_years(mains, rents, today: date, months: int | str) -> tuple[int, int] | None:
    """(start_year, end_year) for the regional comparison, or None when fewer than two years are usable.

    Start is the earliest complete resale year inside the window. End is the latest year that is complete for
    resale and rent, where every rent release of that year has the needed columns. Only schemas are read.
    """
    start = period_start(today, months)
    resale = {year for year in _complete(mains) if start <= date(year, 1, 1) and year < today.year}
    if not resale:
        return None
    rent_releases = _complete(rents)
    ends = [year for year in resale if year in rent_releases and all(_columns_ok(p) for p in rent_releases[year])]
    if not ends:
        return None
    first, last = min(resale), max(ends)
    return (first, last) if last > first else None


# ---------- regions ----------

_ADJACENCY: dict[str, dict[str, frozenset[str]]] = {}  # boundary SHA -> county -> neighbouring counties


def _adjacency(villages: list[dict]) -> dict[str, frozenset[str]]:
    """Counties whose unioned, unsimplified village polygons share a boundary segment of positive length."""
    from shapely import STRtree, union_all

    by_county: dict[str, list] = defaultdict(list)
    for village in villages:
        by_county[village["county"]].append(village["metric"])
    names = sorted(by_county)
    shapes = [union_all(by_county[name]) for name in names]
    neighbours: dict[str, set[str]] = {name: set() for name in names}
    pairs = STRtree(shapes).query(shapes, predicate="intersects")
    for i, j in zip(pairs[0], pairs[1]):
        if i < j and shapes[i].boundary.intersection(shapes[j].boundary).length > 0:
            neighbours[names[i]].add(names[j])
            neighbours[names[j]].add(names[i])
    return {name: frozenset(found) for name, found in neighbours.items()}


def county_neighbors(boundary: Boundary, county: str) -> frozenset[str]:
    """Adjacent counties from the verified boundary, cached per boundary SHA. Corner contact does not count."""
    if boundary.sha not in _ADJACENCY:
        _ADJACENCY[boundary.sha] = _adjacency(boundary.villages)
    return _ADJACENCY[boundary.sha].get(county, frozenset())


def _scope_counties(scope: str, county: str, boundary: Boundary | None) -> tuple[str, ...]:
    if scope == "mainland":
        return ALL_COUNTIES
    if scope == "county":
        return (county,)
    neighbours = county_neighbors(boundary, county) if boundary is not None else frozenset()
    return tuple(name for name in ALL_COUNTIES if name == county or name in neighbours)


def _town_key(county: str, town: str) -> str:
    return county if county in CITIES_WITHOUT_DISTRICTS else town


def _run(con, name: str, sql: str, params: dict[str, Any]) -> tuple[list[tuple], dict]:
    return con.execute(sql, params).fetchall(), {"name": name, "sql": sql, "params": params}


def _merge(sale_rows: list[tuple], rent_rows: list[tuple]) -> dict[tuple[str, str], dict]:
    stats: dict[tuple[str, str], dict] = {}

    def cell(key: tuple[str, str]) -> dict:
        return stats.setdefault(key, {"n_start": 0, "first": None, "n_end": 0, "last": None,
                                      "n_rent": 0, "rent": None, "nonpositive": 0})

    for county, town, n_start, first, n_end, last, nonpositive in sale_rows:
        cell((county, town)).update(n_start=n_start, first=first, n_end=n_end, last=last)
        cell((county, town))["nonpositive"] += nonpositive
    for county, town, n_rent, rent, nonpositive in rent_rows:
        cell((county, town)).update(n_rent=n_rent, rent=rent)
        cell((county, town))["nonpositive"] += nonpositive
    return stats


def _reason(stats: dict) -> str | None:
    counts = (stats["n_start"], stats["n_end"], stats["n_rent"])
    if sum(counts) == 0:
        return "no_data"
    if stats["nonpositive"]:
        return "nonpositive_price"
    if min(counts) < MIN_SAMPLE_N:
        return "insufficient_sample"
    return None


def _counts(cell: dict) -> dict:
    return {"n_start": cell["n_start"], "n_end": cell["n_end"], "n_rent": cell["n_rent"]}


def _figures(cell: dict, start_year: int, end_year: int, selected: bool) -> dict:
    # 萬元/坪 for prices and monthly rent; 1 萬 = 10,000 元; yield = annual rent (×12) / price, in percent.
    return {
        "price_cagr": 100 * ((cell["last"] / cell["first"]) ** (1 / (end_year - start_year)) - 1),
        "gross_rental_yield": 1200 * cell["rent"] / cell["last"],
        "price_wan_ping": cell["last"],
        "rent_per_ping": cell["rent"] * 10_000,
        **_counts(cell), "selected": selected,
    }


def district_metrics(con, query: dict, place: dict, scope: str, start_year: int, end_year: int,
                     boundary: Boundary | None) -> tuple[list[dict], list[dict], list[dict]]:
    """Return (records, exclusions, sql_entries) for every county-town region in the scope.

    Records hold the four pin-chart fields for regions with enough data. Exclusions give the reason and counts.
    Years are complete calendar years; the same years and building types apply to every region.
    """
    if scope not in SCOPES:
        raise ValueError(f"不支援的比較範圍「{scope}」。")
    if end_year <= start_year:
        raise ValueError("結束年必須晚於起始年。")
    common = {"counties": list(_scope_counties(scope, place["county"], boundary)),
              "cities": list(CITIES_WITHOUT_DISTRICTS), "types": list(query["building_types"])}
    sale_rows, sale_entry = _run(con, "district_sales", SALES,
                                 {**common, "start_year": start_year, "end_year": end_year})
    rent_rows, rent_entry = _run(con, "district_rents", RENTS, {**common, "end_year": end_year})
    stats = _merge(sale_rows, rent_rows)
    selected = (place["county"], _town_key(place["county"], place["town"]))

    records, exclusions = [], []
    if boundary is not None:
        # A town with no matching transactions will never appear in either GROUP BY.
        towns = {(v["county"], _town_key(v["county"], v["town"])) for v in boundary.villages
                 if v.get("town") and v["county"] in common["counties"]}
        for county, town in sorted(towns - stats.keys()):
            exclusions.append({"county": county, "town": town, "reason": "no_data",
                               "counts": {"n_start": 0, "n_end": 0, "n_rent": 0}})
    for key in sorted(stats):
        county, town = key
        cell = stats[key]
        reason = _reason(cell)
        if reason is not None:
            exclusions.append({"county": county, "town": town, "reason": reason, "counts": _counts(cell)})
            continue
        records.append({"county": county, "town": town,
                        **_figures(cell, start_year, end_year, key == selected)})
    return records, exclusions, [sale_entry, rent_entry]


def _grid_label(dx: int, dy: int) -> str:
    """Traditional Chinese name of a cell from the pin's cell: 圖釘所在格, or 東 1 格、南 2 格 (east, north, ...)."""
    if dx == 0 and dy == 0:
        return "圖釘所在格"
    parts = []
    if dx:
        parts.append(f"{'東' if dx > 0 else '西'} {abs(dx)} 格")
    if dy:
        parts.append(f"{'北' if dy > 0 else '南'} {abs(dy)} 格")
    return "、".join(parts)


def grid_metrics(con, query: dict, place: dict, start_year: int, end_year: int) -> tuple[list[dict], list[dict], list[dict]]:
    """Return (records, exclusions, sql_entries) for every observed 500 m cell inside the pin's circle.

    Cells ignore administrative boundaries and carry no county, town or coordinates; each is named by its offset
    from the pin's cell. Thresholds, units and formulas are the same as district_metrics.
    """
    if end_year <= start_year:
        raise ValueError("結束年必須晚於起始年。")
    px, py = float(place["x"]), float(place["y"])
    params = {"px": px, "py": py, "radius_m": float(query["radius_m"]), "types": list(query["building_types"]),
              "start_year": start_year, "end_year": end_year}
    rows, entry = _run(con, "grid_deals", GRID, params)
    pin = (math.floor(px / GRID_CELL_M), math.floor(py / GRID_CELL_M))
    records, exclusions = [], []
    for cx, cy, n_start, first, n_end, last, n_rent, rent, nonpositive in rows:
        cell = {"n_start": n_start, "first": first, "n_end": n_end, "last": last,
                "n_rent": n_rent, "rent": rent, "nonpositive": nonpositive}
        label = _grid_label(cx - pin[0], cy - pin[1])
        reason = _reason(cell)
        if reason is not None:
            exclusions.append({"label": label, "reason": reason, "counts": _counts(cell)})
            continue
        records.append({"label": label, **_figures(cell, start_year, end_year, (cx, cy) == pin)})
    return records, exclusions, [entry]
