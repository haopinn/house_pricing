"""The deals behind one dot on the map: shown on hover and on double-click."""
import sqlite3
from contextlib import closing

import polars as pl
import pytest
from fastapi.testclient import TestClient

import app.p0b as p0b
from scripts.moa_villages import load_boundary
from test_p0b_data import P_V1, P_V2, wgs
from test_p0b_service import ORIGIN, clock, live_world  # noqa: F401

DETAILS = {"土地位置建物門牌": "測試路1號", "總價元": "20000000", "建物移轉總面積平方公尺": str(40 * 400 / 121),
           "土地移轉總面積平方公尺": "33.0579", "建物型態": "公寓(5樓含以下無電梯)", "移轉層次": "三層", "總樓層數": "五層",
           "建物現況格局-房": "3", "建物現況格局-廳": "2", "建物現況格局-衛": "1", "建築完成年月": "0831016",
           "主要用途": "住家用", "主要建材": "鋼筋混凝土造", "電梯": "無", "有無管理組織": "無", "備註": ""}


@pytest.fixture
def world(tmp_path, clock):  # noqa: F811
    boundary_path, main_path, state = live_world(tmp_path)
    frame = pl.read_parquet(main_path).with_columns(*(pl.lit(v).alias(k) for k, v in DETAILS.items()))
    # Row 2 is the newest deal; row 3 carries a remark.
    frame = frame.with_columns(
        pl.when(pl.col("source_row_id") == "2").then(pl.lit("1141101")).otherwise(pl.col("交易年月日")).alias("交易年月日"),
        pl.when(pl.col("source_row_id") == "3").then(pl.lit("親友間交易")).otherwise(pl.lit("")).alias("備註"))
    frame.write_parquet(main_path)
    prepared = load_boundary(boundary_path)
    source = p0b.live_source(prepared, [main_path], state)
    with TestClient(p0b.create_app(source, prepared, deals=p0b.deal_lookup(source, [main_path])),
                    base_url=ORIGIN["Origin"]) as session:
        yield session, state, prepared


def at(session, lon, lat):
    return session.post("/api/deals", headers=ORIGIN, json={"longitude": lon, "latitude": lat})


def test_every_deal_at_the_dot_newest_first(world):
    session, _, _ = world
    lon, lat = wgs(*P_V1)
    body = at(session, lon + 1e-6, lat - 1e-6).json()     # a rendered dot is rounded to its map tile
    assert body["n"] == 4 and len(body["deals"]) == 4 and body["revision"]
    assert [d["date"] for d in body["deals"]] == ["2025-11-01", "2024-10-15", "2024-10-15", "2024-10-15"]
    newest = body["deals"][0]
    assert newest["total"] == "2,000 萬元" and newest["unit"] == "66.1 萬元/坪"    # 200,000 元/m²
    items = dict(newest["items"])
    assert items == {"門牌": "測試路1號", "建物面積": "40 坪", "土地面積": "10 坪", "屋型": "公寓(5樓含以下無電梯)",
                     "樓層": "三層（共五層）", "格局": "3房2廳1衛", "屋齡": "31 年（1994-10-16 完工）", "用途": "住家用",
                     "建材": "鋼筋混凝土造", "電梯": "無", "管理組織": "無"}
    assert [dict(d["items"]).get("備註") for d in body["deals"]].count("親友間交易") == 1


def test_only_the_nearest_dot_and_only_committed_rows(world):
    session, state, _ = world
    lon, lat = wgs(*P_V1)
    with closing(sqlite3.connect(state)) as db, db:      # the fifth deal lands 20 m away: a different dot
        db.execute("UPDATE locations SET status='matched', longitude=?, latitude=? WHERE location_key='k5'",
                   wgs(P_V1[0] + 20, P_V1[1]))
    assert at(session, lon, lat).json()["n"] == 4
    assert at(session, *wgs(P_V1[0] + 19, P_V1[1])).json()["n"] == 1
    assert at(session, *wgs(*P_V2)).json() ["n"] == 0     # nothing within reach


def test_missing_details_are_left_out_not_guessed():
    view = p0b.deal_view({"price": 100000.0, "交易年月日": "1131015", "總價元": "", "建築完成年月": "",
                          "建物現況格局-房": "0", "建物現況格局-廳": "0", "建物現況格局-衛": "0"})
    assert view == {"date": "2024-10-15", "total": None, "unit": "33.1 萬元/坪", "items": []}


def test_deals_endpoint_rejects_bad_requests_and_hides_failures(world, tmp_path):
    session, state, prepared = world
    lon, lat = wgs(*P_V1)
    assert session.post("/api/deals", json={"longitude": lon, "latitude": lat}).status_code == 403
    for bad in ({"longitude": 191, "latitude": lat}, {"longitude": lon}, {"longitude": lon, "latitude": lat, "x": 1}):
        assert session.post("/api/deals", headers=ORIGIN, json=bad).status_code == 422
    missing = p0b.live_source(prepared, [tmp_path / "releases" / "rel1" / "main.parquet"], tmp_path / "absent.sqlite3")

    def broken(*_):
        raise RuntimeError("/secret/path")

    for deals in (None, broken, p0b.deal_lookup(missing, [])):
        with TestClient(p0b.create_app(missing, prepared, deals=deals), base_url=ORIGIN["Origin"]) as other:
            response = at(other, lon, lat)
            assert response.status_code == 503 and "secret" not in response.text and str(tmp_path) not in response.text
