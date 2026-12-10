"""Acceptance tests for app.analysis_query. Expected values are worked out by hand."""
import hashlib
import json
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import date

import polars as pl
import pytest
from pyproj import Transformer

from app.analysis_query import DealBook, analyze, load_book, locate_pin, open_connection, read_points
from scripts.moa_villages import load_boundary
from scripts.pin_valuation_data import BUILDING_TYPES, _resale_candidates
from test_p0b_data import P_NONE, P_V1, boundary, wgs
from test_p0b_service import live_world

TODAY = date(2026, 12, 10)
X, Y = 304000.0, 2771000.0
INVERSE = Transformer.from_crs(3826, 4326, always_xy=True)
PLACE = {"x": X, "y": Y, "county": "臺北市", "town": "信義區"}
ALL = ["apartment", "midrise", "highrise"]
SQM_PER_PING = 400 / 121


def deal(i, town, kind, day, total, price, age=10.0):
    return {"deal_id": i, "county": "臺北市", "town": town, "building_type": kind, "trade_date": day,
            "total_wan": float(total), "price_wan_ping": float(price), "area_ping": 30.0, "rooms": 3, "age_years": age}


DEALS = [
    deal(1, "信義區", "highrise", date(2026, 10, 1), 1200, 60),
    deal(2, "信義區", "highrise", date(2026, 9, 1), 1500, 80),
    deal(3, "信義區", "apartment", date(2026, 8, 1), 1800, 70),
    deal(4, "信義區", "midrise", date(2026, 7, 1), 2000, 100),
    deal(5, "信義區", "midrise", date(2026, 6, 1), 1000, 90),
    deal(6, "信義區", "highrise", date(2025, 12, 9), 900, 50),   # one day before the 12-month window
    deal(7, "大安區", "highrise", date(2026, 10, 1), 3000, 120),  # other district, inside 1 km
]
POINTS = [("r2", "9", X + 100, Y), ("r1", "2", X + 900, Y), ("r1", "3", X + 1001, Y),
          ("r1", "6", X + 100, Y), ("r1", "7", X + 500, Y)]


def book(deals=DEALS, extra_members=((1, "r2", "9"),)):
    """Deal i is row i of release r1. Deal 1 also appears as row 9 of release r2, and only that row has a point."""
    members = [(d["deal_id"], "r1", str(d["deal_id"])) for d in deals] + list(extra_members)
    return DealBook(
        deals=pl.DataFrame(deals),
        members=pl.DataFrame(members, schema=["deal_id", "release", "row_id"], orient="row"),
        dropped=pl.DataFrame([("臺北市", "信義區", date(2026, 5, 1)), ("臺北市", "信義區", date(2025, 1, 1)),
                              ("臺北市", "大安區", date(2026, 5, 1))],
                             schema=["county", "town", "trade_date"], orient="row"),
        releases=2, captured_on=date(2026, 11, 24))


def points(rows=POINTS):
    return pl.DataFrame(rows, schema={"release": pl.String, "row_id": pl.String, "x": pl.Float64, "y": pl.Float64},
                        orient="row")


def query(**changes):
    return {"analysis": "summary", "months": 12, "building_types": ALL, "radius_m": 1000, "budget_wan": None,
            "area_ping": None, "age_years": None, "rooms": None, **changes}


def run(**changes):
    return analyze(book(), points(), query(**changes), PLACE, TODAY)


def test_summary_matches_the_hand_worked_sample():
    result = run()
    assert result["window"] == {"start": "2025-12-10", "end": "2026-12-10"}
    nearby, district = result["scopes"]["nearby"], result["scopes"]["district"]
    assert nearby["n"] == 3 and nearby["median"] is None and nearby["flag"] == "樣本不足"
    assert nearby["label"] == "圖釘 1 公里內有座標的成交"
    assert district["n"] == 5 and district["located"] == 3 and district["label"] == "臺北市信義區"
    assert (district["p25"], district["median"], district["p75"]) == (70.0, 80.0, 90.0)
    assert district["flag"] == "樣本不足"          # 5 <= n < 20: median shown, still flagged
    assert result["coverage"] == pytest.approx(0.6)
    assert result["excluded_missing_age"] == 1     # 信義區 inside the window only
    assert result["latest_trade_date"] == "2026-10-01"
    json.dumps(result)                             # everything, including SQL parameters, is JSON


def test_evidence_sql_reproduces_the_displayed_numbers():
    result = run()
    entry = result["sql"][0]
    assert entry["name"] == "summary"
    with closing(open_connection(book(), points())) as con:
        rows = con.execute(entry["sql"], entry["params"]).fetchall()
    assert {row[0]: row[1] for row in rows} == {"nearby": 3, "district": 5}


def test_filters_change_the_population():
    assert run(building_types=["highrise"])["scopes"]["district"]["n"] == 2
    assert run(radius_m=500)["scopes"]["nearby"]["n"] == 2      # D1 at 100 m, D7 at exactly 500 m
    assert run(radius_m=500)["scopes"]["nearby"]["label"] == "圖釘 500 公尺內有座標的成交"
    assert run(months=13)["scopes"]["district"]["n"] == 6       # D6 enters


def test_trend_lists_every_quarter_for_both_scopes_and_withholds_thin_medians():
    chart = run(analysis="trend", months=60)["chart"]
    assert chart["kind"] == "line" and chart["title"] == "每季成交單價中位數" and chart["unit"] == "萬元/坪"
    assert chart["x"][0] == "2021-Q4" and chart["x"][-1] == "2026-Q4" and len(chart["x"]) == 21
    nearby, district = chart["series"]
    assert (nearby["scope"], nearby["name"]) == ("nearby", "圖釘 1 公里內有座標的成交")
    assert (district["scope"], district["name"]) == ("district", "臺北市信義區")
    by_quarter = dict(zip(chart["x"], district["n"]))
    assert by_quarter["2026-Q4"] == 1 and by_quarter["2026-Q3"] == 3 and by_quarter["2026-Q2"] == 1
    assert by_quarter["2025-Q4"] == 1 and by_quarter["2024-Q1"] == 0
    assert dict(zip(chart["x"], nearby["n"]))["2026-Q4"] == 2     # D1 and D7
    assert set(nearby["values"]) == set(district["values"]) == {None}


def test_trend_gives_a_median_to_quarters_with_enough_deals():
    many = [deal(i, "信義區", "highrise", date(2026, 8, 1), 1000 + i, 50 + i) for i in range(24)]
    located = points([("r1", str(i), X + i, Y) for i in range(24)])
    result = analyze(book(many, ()), located, query(analysis="trend"), PLACE, TODAY)
    for series in result["chart"]["series"]:
        values = dict(zip(result["chart"]["x"], series["values"]))
        assert values["2026-Q3"] == 61.5 and values["2026-Q2"] is None   # median of 50..73
    assert result["scopes"]["nearby"]["flag"] is None


def test_budget_share_is_inclusive_and_withheld_when_thin():
    result = run(analysis="budget", budget_wan=1500)
    assert result["scopes"]["district"]["share_within_budget"] == pytest.approx(0.6)
    assert result["scopes"]["nearby"]["share_within_budget"] is None   # n=3
    chart = result["chart"]
    assert chart["kind"] == "ecdf" and chart["scope"] == "district" and chart["budget_wan"] == 1500
    xs, fractions = zip(*chart["points"])
    assert xs[0] == 1000 and xs[-1] == 2000 and fractions[-1] == 1.0
    assert list(xs) == sorted(xs) and list(fractions) == sorted(fractions)


def test_place_without_deals_is_empty_not_an_error():
    for analysis in ("summary", "trend", "budget"):
        result = analyze(book(), points(), query(analysis=analysis, budget_wan=1500),
                         {"x": X + 50_000, "y": Y, "county": "新北市", "town": "烏來區"}, TODAY)
        assert result["scopes"]["nearby"]["n"] == result["scopes"]["district"]["n"] == 0
        assert result["coverage"] is None and result["chart"]["kind"] == "none"
        assert result["latest_trade_date"] is None


def source_row(row_id, record, **changes):
    return {"source_row_id": row_id, "source_area_description": "臺北市不動產買賣", "鄉鎮市區": "信義區",
            "交易標的": "房地(土地+建物)", "主要用途": "住家用", "建物型態": "住宅大樓(11層含以上有電梯)",
            "交易年月日": "1150801", "編號": record, "總價元": "20000000",
            "建物移轉總面積平方公尺": str(40 * SQM_PER_PING), "車位總價元": "0", "車位移轉總面積平方公尺": "0",
            "建築完成年月": "1050801", "建物現況格局-房": "3", **changes}


@pytest.fixture
def sources(tmp_path):
    batches = [
        [source_row("1", "R1"), source_row("2", "R2", **{"建物型態": "公寓(5樓含以下無電梯)", "鄉鎮市區": "大安區"}),
         source_row("3", "R3", **{"建築完成年月": ""}),
         source_row("4", "R4", **{"source_area_description": "桃園市不動產買賣"})],
        [source_row("1", "R1")],   # the same deal again in a later release
    ]
    mains, archives = [], []
    for i, rows in enumerate(batches):
        payload = f"archive {i}".encode()
        digest = hashlib.sha256(payload).hexdigest()
        archive = tmp_path / f"sha256-{digest}.zip"
        archive.write_bytes(payload)
        archive.with_suffix(".json").write_text(json.dumps(
            {"downloaded_at_utc": f"2026-11-2{i}T04:00:00+00:00", "sha256": digest}))
        main = tmp_path / f"sha256-{digest}" / "main.parquet"
        main.parent.mkdir()
        pl.DataFrame([{**r, "source_release_id": main.parent.name} for r in rows]).write_parquet(main)
        mains.append(main)
        archives.append(archive)
    return mains, archives


def test_load_book_dedupes_keeps_apartments_and_counts_missing_age(sources):
    mains, archives = sources
    loaded = load_book(mains, archives, TODAY)
    deals = loaded.deals.sort("building_type")
    assert deals["building_type"].to_list() == ["apartment", "highrise"]
    assert deals["town"].to_list() == ["大安區", "信義區"] and set(deals["county"]) == {"臺北市"}
    assert deals["total_wan"].to_list() == [2000.0, 2000.0]
    assert deals["price_wan_ping"].to_list() == pytest.approx([50.0, 50.0])
    assert loaded.members.height == 3              # R1 twice, R2 once
    assert loaded.dropped.height == 1 and loaded.dropped["town"].to_list() == ["信義區"]
    assert loaded.releases == 2 and loaded.captured_on == date(2026, 11, 21)
    result = analyze(loaded, points([]), query(), PLACE, TODAY)
    assert result["scopes"]["district"]["n"] == 1 and result["coverage"] == 0.0


def test_apartments_never_reach_existing_training_or_pin_data(sources):
    mains, _ = sources
    assert "apartment" not in BUILDING_TYPES.values()
    released = {path.parent.name: date(2026, 11, 20) for path in mains}
    rows = [r for path in mains for r in _resale_candidates(path, {}, released, TODAY, {"resale": Counter()})]
    assert {r["building_type"] for r in rows} <= {"highrise", "midrise", None}


def test_read_points_projects_matched_addresses_only(tmp_path):
    _, _, state = live_world(tmp_path)
    lon, lat = INVERSE.transform(X, Y)
    with closing(sqlite3.connect(state)) as db, db:
        db.execute("UPDATE locations SET longitude=?, latitude=?, checked_epoch=1765000000 WHERE status='matched'",
                   (lon, lat))
    frame, epoch = read_points(state)
    assert frame.columns == ["release", "row_id", "x", "y"] and frame.height == 4   # the fifth is pending
    assert frame["x"][0] == pytest.approx(X, abs=0.01) and frame["y"][0] == pytest.approx(Y, abs=0.01)
    assert epoch == 1765000000


def test_locate_pin_uses_village_boundaries(tmp_path, monkeypatch):
    prepared = load_boundary(boundary(tmp_path / "boundary"))
    place = locate_pin(prepared, *wgs(*P_V1))
    assert (place["county"], place["town"]) == ("臺北市", "中正區")
    assert place["x"] == pytest.approx(P_V1[0], abs=0.01) and place["y"] == pytest.approx(P_V1[1], abs=0.01)
    assert locate_pin(prepared, *wgs(*P_NONE)) is None
