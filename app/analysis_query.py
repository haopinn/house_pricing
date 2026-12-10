"""Deterministic resale analytics around a pin in 臺北市 and 新北市.

Numbers come only from SQL run in an in-memory DuckDB over Polars frames. No model calls, no printing.
Every result carries the SQL and parameters that produced it, so the displayed numbers can be reproduced.
"""
from __future__ import annotations

import calendar
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

import duckdb
import polars as pl

from scripts.moa_villages import Boundary
from scripts.pin_valuation_data import (
    BBOX,
    BUILDING_TYPES,
    COUNTIES,
    TAIPEI,
    _TO_3826,
    _archive_index,
    _matched_links,
    _resale_candidates,
    _select,
)

TYPES = {**BUILDING_TYPES, "公寓(5樓含以下無電梯)": "apartment"}
MIN_MEDIAN_N = 5
MIN_SAMPLE_N = 20
FRACTIONS = [round(i / 50, 2) for i in range(51)]  # 0.0, 0.02, ..., 1.0

DEAL_SCHEMA = {
    "deal_id": pl.Int64, "county": pl.String, "town": pl.String, "building_type": pl.String,
    "trade_date": pl.Date, "total_wan": pl.Float64, "price_wan_ping": pl.Float64,
    "area_ping": pl.Float64, "rooms": pl.Int64, "age_years": pl.Float64,
}
MEMBER_SCHEMA = {"deal_id": pl.Int64, "release": pl.String, "row_id": pl.String}
DROPPED_SCHEMA = {"county": pl.String, "town": pl.String, "trade_date": pl.Date}
POINT_SCHEMA = {"release": pl.String, "row_id": pl.String, "x": pl.Float64, "y": pl.Float64}


@dataclass(frozen=True)
class DealBook:
    deals: pl.DataFrame    # deal_id, county, town, building_type, trade_date, total_wan, price_wan_ping, area_ping, rooms, age_years
    members: pl.DataFrame  # deal_id, release, row_id: every release occurrence of the deal
    dropped: pl.DataFrame  # county, town, trade_date: deals left out only because the completion date is missing
    releases: int          # number of input releases
    captured_on: date | None  # latest archive capture date


def load_book(mains, archives, today: date) -> DealBook:
    index = _archive_index(archives)
    released = {release: captured for release, (_path, captured) in index.items()}
    stats = {"resale": Counter()}
    rows: list[dict] = []
    for path in mains:
        rows += _resale_candidates(Path(path), {}, released, today, stats, types=TYPES)
    _select(rows)

    deal_rows = sorted((r for r in rows if r["reason"] is None), key=lambda r: (r["county"], r["record_id"]))
    deal_ids = {(r["county"], r["record_id"]): i for i, r in enumerate(deal_rows, start=1)}
    deals = [{"deal_id": i, "county": r["county"], "town": r["town"], "building_type": r["building_type"],
              "trade_date": r["trade_date"], "total_wan": r["total_wan"], "price_wan_ping": r["price_wan_ping"],
              "area_ping": r["area_ping"], "rooms": r["rooms"], "age_years": r["age_years"]}
             for i, r in enumerate(deal_rows, start=1)]

    members = []
    dropped: dict[tuple[str, str], dict] = {}
    for r in rows:
        key = (r["county"], r["record_id"])
        if key in deal_ids:
            if r["reason"] in (None, "duplicate"):
                members.append({"deal_id": deal_ids[key], "release": r["release"], "row_id": r["row_id"]})
        elif r["reason"] == "invalid_age" and key not in dropped:
            dropped[key] = {"county": r["county"], "town": r["town"], "trade_date": r["trade_date"]}

    captured = [c for _path, c in index.values() if c is not None]
    return DealBook(
        deals=pl.DataFrame(deals, schema=DEAL_SCHEMA),
        members=pl.DataFrame(members, schema=MEMBER_SCHEMA),
        dropped=pl.DataFrame(list(dropped.values()), schema=DROPPED_SCHEMA),
        releases=len(index),
        captured_on=max(captured) if captured else None,
    )


def read_points(state: Path) -> tuple[pl.DataFrame, float | None]:
    """Matched address points inside BBOX, projected to EPSG:3826 in one vectorised call."""
    west, south, east, north = BBOX
    kept = []
    for (release, row_id), (longitude, latitude, epoch, _key) in _matched_links(state).items():
        if longitude is None or latitude is None or not (west <= longitude <= east and south <= latitude <= north):
            continue
        kept.append((release, row_id, float(longitude), float(latitude), epoch))
    if not kept:
        return pl.DataFrame(schema=POINT_SCHEMA), None
    xs, ys = _TO_3826.transform([k[2] for k in kept], [k[3] for k in kept])
    frame = pl.DataFrame({"release": [k[0] for k in kept], "row_id": [k[1] for k in kept],
                          "x": [float(v) for v in xs], "y": [float(v) for v in ys]}, schema=POINT_SCHEMA)
    epochs = [float(k[4]) for k in kept if k[4] is not None]
    return frame, (max(epochs) if epochs else None)


def locate_pin(boundary: Boundary, longitude: float, latitude: float) -> dict | None:
    [(village, status)] = boundary.assigner.assign_pairs([(longitude, latitude)])
    if status != "assigned" or village is None:
        return None
    match = boundary.table.filter(pl.col("village_code") == village)
    if match.height == 0:
        return None
    county, town = match.select("county", "town").row(0)
    if county not in COUNTIES:
        return None
    x, y = _TO_3826.transform(longitude, latitude)
    return {"x": float(x), "y": float(y), "county": county, "town": town}


def open_connection(book: DealBook, points: pl.DataFrame) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.register("deals", book.deals)
    con.register("members", book.members)
    con.register("dropped", book.dropped)
    con.register("points", points)
    # A deal can have several release occurrences; only the first positioned one supplies its point.
    con.execute("""
        CREATE VIEW located_deals AS
        SELECT d.*, f.x, f.y
        FROM deals AS d
        LEFT JOIN (
            SELECT deal_id, x, y
            FROM (
                SELECT m.deal_id, p.x, p.y,
                       row_number() OVER (PARTITION BY m.deal_id ORDER BY m.release, m.row_id) AS rank_in_deal
                FROM members AS m
                JOIN points AS p ON p.release = m.release AND p.row_id = m.row_id
            )
            WHERE rank_in_deal = 1
        ) AS f ON f.deal_id = d.deal_id
    """)
    return con


# Both scopes in one CTE. Nearby ignores district; district includes deals without a point.
SCOPED = """WITH scoped AS (
    SELECT 'nearby' AS scope, trade_date, total_wan, price_wan_ping, TRUE AS located
    FROM located_deals
    WHERE x IS NOT NULL
      AND power(x - $px, 2) + power(y - $py, 2) <= power($radius_m, 2)
      AND trade_date BETWEEN CAST($start AS DATE) AND CAST($end AS DATE)
      AND list_contains($types, building_type)
    UNION ALL
    SELECT 'district', trade_date, total_wan, price_wan_ping, x IS NOT NULL
    FROM located_deals
    WHERE county = $county AND town = $town
      AND trade_date BETWEEN CAST($start AS DATE) AND CAST($end AS DATE)
      AND list_contains($types, building_type)
)"""

SUMMARY = f"""SELECT s.scope,
    count(k.scope) AS n,
    count(k.scope) FILTER (WHERE k.located) AS located,
    CASE WHEN count(k.scope) >= {MIN_MEDIAN_N} THEN round(quantile_cont(k.price_wan_ping, 0.25), 1) END AS p25,
    CASE WHEN count(k.scope) >= {MIN_MEDIAN_N} THEN round(quantile_cont(k.price_wan_ping, 0.5), 1) END AS median,
    CASE WHEN count(k.scope) >= {MIN_MEDIAN_N} THEN round(quantile_cont(k.price_wan_ping, 0.75), 1) END AS p75,
    max(k.trade_date) AS latest_trade_date
FROM (VALUES ('nearby'), ('district')) AS s(scope)
LEFT JOIN scoped AS k ON k.scope = s.scope
GROUP BY s.scope"""

TREND = f"""SELECT scope,
    CAST(year(trade_date) AS VARCHAR) || '-Q' || CAST(quarter(trade_date) AS VARCHAR) AS label,
    count(*) AS n,
    CASE WHEN count(*) >= {MIN_MEDIAN_N} THEN round(quantile_cont(price_wan_ping, 0.5), 1) END AS median
FROM scoped
GROUP BY scope, label"""

BUDGET = f"""SELECT scope, count(*) AS n,
    CASE WHEN count(*) >= {MIN_MEDIAN_N}
         THEN round(avg(CASE WHEN total_wan <= $budget_wan THEN 1.0 ELSE 0.0 END), 3) END AS share,
    quantile_cont(total_wan, [{", ".join(repr(f) for f in FRACTIONS)}]) AS quantiles
FROM scoped
GROUP BY scope"""


def _months_before(day: date, months: int) -> date:
    year, month0 = divmod(day.year * 12 + day.month - 1 - months, 12)
    month = month0 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def _nearby_label(radius_m: int) -> str:
    distance = f"{radius_m // 1000} 公里" if radius_m % 1000 == 0 else f"{radius_m} 公尺"
    return f"圖釘 {distance}內有座標的成交"


def _quarters(start: date, end: date) -> list[str]:
    year, quarter = start.year, (start.month - 1) // 3 + 1
    last = (end.year, (end.month - 1) // 3 + 1)
    labels = []
    while (year, quarter) <= last:
        labels.append(f"{year}-Q{quarter}")
        quarter += 1
        if quarter == 5:
            year, quarter = year + 1, 1
    return labels


def _run(con, name: str, select: str, params: dict) -> tuple[list[tuple], dict]:
    sql = f"{SCOPED}\n{select}"
    return con.execute(sql, params).fetchall(), {"name": name, "sql": sql, "params": params}


def _summary(con, base, query, scopes, chart_scope) -> tuple[dict, list[dict]]:
    return {"kind": "none"}, []


def _trend(con, base, query, scopes, chart_scope) -> tuple[dict, list[dict]]:
    rows, entry = _run(con, "trend", TREND, dict(base))
    found = {(scope, label): (n, median) for scope, label, n, median in rows}
    quarters = _quarters(date.fromisoformat(base["start"]), date.fromisoformat(base["end"]))
    series = []
    for scope in ("nearby", "district"):  # nearby first; a scope with no deals is left out
        if scopes[scope]["n"] == 0:
            continue
        cells = [found.get((scope, q), (0, None)) for q in quarters]
        series.append({"scope": scope, "name": scopes[scope]["label"],
                       "values": [median for _n, median in cells], "n": [n for n, _median in cells]})
    if not series:
        return {"kind": "none"}, [entry]
    chart = {"kind": "line", "title": "每季成交單價中位數", "unit": "萬元/坪", "x": quarters, "series": series}
    return chart, [entry]


def _budget(con, base, query, scopes, chart_scope) -> tuple[dict, list[dict]]:
    if query.get("budget_wan") is None:
        raise ValueError("budget analysis needs budget_wan")
    rows, entry = _run(con, "budget", BUDGET, {**base, "budget_wan": float(query["budget_wan"])})
    found = {scope: (share, quantiles) for scope, _n, share, quantiles in rows}
    for name, scope in scopes.items():
        scope["share_within_budget"] = found.get(name, (None, None))[0]
    if scopes[chart_scope]["n"] == 0:
        return {"kind": "none"}, [entry]
    quantiles = found[chart_scope][1]
    chart = {"kind": "ecdf", "scope": chart_scope,
             "title": f"{scopes[chart_scope]['label']} 成交總價分布",
             "unit": "萬元", "budget_wan": query["budget_wan"],
             "share": scopes[chart_scope]["share_within_budget"],
             "points": [[value, fraction] for value, fraction in zip(quantiles, FRACTIONS)]}
    return chart, [entry]


ANALYSES = {"summary": _summary, "trend": _trend, "budget": _budget}


def analyze(book: DealBook, points: pl.DataFrame, query: dict, place: dict, today: date) -> dict:
    analysis = query["analysis"]
    if analysis not in ANALYSES:
        raise ValueError(f"unknown analysis: {analysis}")
    start = _months_before(today, int(query["months"]))
    radius = int(query["radius_m"])
    base = {"start": start.isoformat(), "end": today.isoformat(), "types": list(query["building_types"]),
            "px": float(place["x"]), "py": float(place["y"]), "radius_m": radius,
            "county": place["county"], "town": place["town"]}
    labels = {"nearby": _nearby_label(radius), "district": f"{place['county']}{place['town']}"}

    with closing(open_connection(book, points)) as con:
        rows, summary_entry = _run(con, "summary", SUMMARY, dict(base))
        scopes: dict[str, dict[str, Any]] = {}
        latest: list[date] = []
        for scope, n, located, p25, median, p75, last in rows:
            scopes[scope] = {"label": labels[scope], "n": n, "located": located, "p25": p25, "median": median,
                             "p75": p75, "flag": "樣本不足" if n < MIN_SAMPLE_N else None}
            if last is not None:
                latest.append(last)
        chart_scope = "nearby" if scopes["nearby"]["n"] >= MIN_SAMPLE_N else "district"
        chart, extra = ANALYSES[analysis](con, base, query, scopes, chart_scope)

    district = scopes["district"]
    excluded = book.dropped.filter(
        (pl.col("county") == place["county"]) & (pl.col("town") == place["town"])
        & (pl.col("trade_date") >= start) & (pl.col("trade_date") <= today)
    ).height
    return {
        "analysis": analysis,
        "window": {"start": start.isoformat(), "end": today.isoformat()},
        "scopes": scopes,
        "coverage": district["located"] / district["n"] if district["n"] else None,
        "excluded_missing_age": excluded,
        "latest_trade_date": max(latest).isoformat() if latest else None,
        "chart": chart,
        "sql": [summary_entry, *extra],
    }


class LiveAnalysis:
    """Per-request analysis over pinned releases and the live MOA points. One DealBook per `today`."""

    def __init__(self, mains, archives, state, boundary):
        self._mains = list(mains)
        self._archives = list(archives)
        self._state = Path(state)
        self._boundary = boundary
        self._books: dict[date, DealBook] = {}

    def _book(self, today: date) -> DealBook:
        if today not in self._books:
            self._books = {today: load_book(self._mains, self._archives, today)}
        return self._books[today]

    def __call__(self, query: dict, longitude: float, latitude: float, today: date) -> dict | None:
        place = locate_pin(self._boundary, longitude, latitude)
        if place is None:
            return None
        book = self._book(today)
        points, epoch = read_points(self._state)
        result = analyze(book, points, query, place, today)
        result.update(
            place={"county": place["county"], "town": place["town"], "longitude": longitude,
                   "latitude": latitude, "x": place["x"], "y": place["y"], "radius_m": int(query["radius_m"])},
            releases=book.releases,
            captured_on=book.captured_on.isoformat() if book.captured_on else None,
            points_checked_at=_checked_at(epoch),
        )
        return result


def _checked_at(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return f"{datetime.fromtimestamp(epoch, TAIPEI):%Y-%m-%d %H:%M}"
