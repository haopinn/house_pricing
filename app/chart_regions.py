"""Regional metrics for the pin chart's county comparison (scatter of county, county-and-neighbors or mainland towns).

Every number is computed by parameterised DuckDB SQL over the cleaned `deals` table, which includes deals without a
coordinate. Deals are never joined to the pin's address. Prices stay in 萬元/坪 until the output, where rent is
converted to 元/坪/月. The returned `sql` entries replay the numbers.
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any

import polars as pl

from app.analysis_query import CITIES_WITHOUT_DISTRICTS, MIN_SAMPLE_N, _months_before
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


def complete_years(mains, rents, today: date, months: int) -> tuple[int, int] | None:
    """(start_year, end_year) for the regional comparison, or None when fewer than two years are usable.

    Start is the earliest complete resale year inside the window. End is the latest year that is complete for
    resale and rent, where every rent release of that year has the needed columns. Only schemas are read.
    """
    start = _months_before(today, months)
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
            counts = {"n_start": cell["n_start"], "n_end": cell["n_end"], "n_rent": cell["n_rent"]}
            exclusions.append({"county": county, "town": town, "reason": reason, "counts": counts})
            continue
        # 萬元/坪 for prices and monthly rent; 1 萬 = 10,000 元; yield = annual rent (×12) / price, in percent.
        records.append({
            "county": county, "town": town,
            "price_cagr": 100 * ((cell["last"] / cell["first"]) ** (1 / (end_year - start_year)) - 1),
            "gross_rental_yield": 1200 * cell["rent"] / cell["last"],
            "price_wan_ping": cell["last"],
            "rent_per_ping": cell["rent"] * 10_000,
            "n_start": cell["n_start"], "n_end": cell["n_end"], "n_rent": cell["n_rent"],
            "selected": key == selected,
        })
    return records, exclusions, [sale_entry, rent_entry]
