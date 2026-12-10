import hashlib
import json
import math
import sqlite3
from contextlib import closing
from datetime import date
from zipfile import ZipFile

import numpy as np
import polars as pl
import pytest
from fastapi.testclient import TestClient
from pyproj import Transformer

import app.p0b as p0b
from app.pin_investigation import investigate, live_pin_query, load_models
from scripts.moa_villages import load_boundary
from scripts.pin_valuation_data import COLUMN_TYPES
from test_parquet_dbt_pipeline import write_csv
from test_p0b_service import A, ORIGIN, live_world

TODAY = date(2026, 12, 6)
X, Y = 304000, 2771000
INVERSE = Transformer.from_crs(3826, 4326, always_xy=True)


def transaction(i, **kwargs):
    return {
        "market": "resale", "county": "臺北市", "record_id": f"ID{i}",
        "trade_date": date(2026, 10, 1), "known_on": date(2026, 11, 1),
        "building_type": "highrise", "area_ping": 40.0, "rooms": 3,
        "age_years": 2.0, "price_wan_ping": 50.0, "x": float(X + i * 8),
        "y": float(Y), "location_group": f"site{i}", "source_release_id": "synthetic",
        **kwargs,
    }


def payload(**changes):
    longitude, latitude = INVERSE.transform(X, Y)
    return {"longitude": longitude, "latitude": latitude, "market": "resale",
            "building_type": "highrise", "area_ping": 40.0, "rooms": 3, "age_years": 2.0, **changes}


@pytest.fixture
def pin_frame():
    return pl.DataFrame([
        *(transaction(i) for i in range(20)),
        transaction(20, x=float(X + 999.9)),
        transaction(21, x=float(X + 1000.1)),
        transaction(22, trade_date=date(2021, 12, 5), known_on=date(2022, 2, 1)),
        transaction(23, trade_date=date(2021, 12, 6), known_on=date(2022, 2, 1)),
        transaction(24, known_on=date(2026, 12, 7)),
        transaction(25, market="presale", age_years=None, x=None, y=None, location_group=None),
        transaction(26, building_type="midrise"),
    ], schema=COLUMN_TYPES)


@pytest.fixture
def client(tmp_path, monkeypatch, pin_frame):
    monkeypatch.setattr(p0b, "taipei_today", lambda: TODAY)
    boundary_path, main_path, state = live_world(tmp_path)
    boundary = load_boundary(boundary_path)
    app = p0b.create_app(p0b.live_source(boundary, [main_path], state), boundary,
                         pin_query=lambda request, day: investigate(pin_frame, request, day))
    with TestClient(app, base_url=ORIGIN["Origin"]) as session:
        yield session


def test_pin_scope_prices_history_and_empty_presale(client):
    response = client.post("/api/pin-investigation", json=payload(), headers=ORIGIN)
    assert response.status_code == 200
    result = response.json()
    assert result["as_of"] == "2026-12-06"
    assert result["window_start"] == "2021-12-06"
    assert result["radius_m"] == 1000
    assert result["n"] == 22
    assert sum(feature["properties"]["n"] for feature in result["points"]["features"]) == 22
    assert result["estimate"] is None and result["status"] == "model_unavailable"
    quarters = {row["quarter"]: row for row in result["quarters"]}
    assert quarters["2026-Q4"] == {"quarter": "2026-Q4", "n": 21, "sites": 21,
                                   "median": 50.0, "lower": 50.0, "upper": 50.0}
    assert quarters["2021-Q4"]["n"] == 1 and quarters["2021-Q4"]["lower"] is None
    assert quarters["2025-Q3"]["n"] == 0 and quarters["2025-Q3"]["median"] is None

    response = client.post("/api/pin-investigation",
                           json=payload(market="presale", age_years=None), headers=ORIGIN)
    assert response.status_code == 200
    assert response.json()["status"] == "points_unavailable" and response.json()["n"] == 0
    assert client.get(f"/api/scope?village_code={A}").status_code == 200


def test_pin_checks_origin_and_market_specific_inputs(client):
    assert client.post("/api/pin-investigation", json=payload(),
                       headers={"Origin": "http://example.test"}).status_code == 403
    for changes in ({"longitude": 191}, {"area_ping": 0}, {"age_years": None}, {"market": "presale"}):
        assert client.post("/api/pin-investigation", json=payload(**changes), headers=ORIGIN).status_code == 422


def test_pin_uses_only_approved_model_parameters(tmp_path, monkeypatch):
    monkeypatch.setattr(p0b, "taipei_today", lambda: TODAY)
    boundary_path, main_path, state = live_world(tmp_path)
    boundary = load_boundary(boundary_path)
    frame = pl.DataFrame([
        *(transaction(i) for i in range(24)),
        *(transaction(i, market="presale", age_years=None, price_wan_ping=60.0) for i in range(24)),
    ], schema=COLUMN_TYPES)
    model_file = tmp_path / "model.json"
    markets = {}
    for market, price in (("resale", 50), ("presale", 60)):
        markets[market] = {
            "status": "published", "calibration": {"20-49": math.log(1.25)},
            "model": {"ridge": {"mean": [0] * 5, "scale": [1] * 5, "coef": [0] * 5, "intercept": math.log(price)},
                      "variogram": {"range_m": 350, "partial_sill": .2, "nugget": .01},
                      "radius_m": 1000, "min_sites": 20, "max_sites": 64},
        }
    model_payload = {"schema_version": 1, "as_of": TODAY.isoformat(),
                     "transactions_sha256": "a" * 64, "markets": markets}
    model_file.write_text(json.dumps(model_payload))
    approved = load_models(model_file)
    assert approved is not None
    with TestClient(p0b.create_app(p0b.live_source(boundary, [main_path], state), boundary,
                                   pin_query=lambda request, day: investigate(frame, request, day, approved)),
                    base_url=ORIGIN["Origin"]) as session:
        for body, expected in (
            (payload(), {"value": 50.0, "lower": 40.0, "upper": 62.5, "level": .8}),
            (payload(market="presale", age_years=None), {"value": 60.0, "lower": 48.0, "upper": 75.0, "level": .8}),
        ):
            result = session.post("/api/pin-investigation", json=body, headers=ORIGIN).json()
            assert result["status"] == "ok" and result["estimate"] == expected
    model_file.write_text(json.dumps({**model_payload, "transactions_sha256": "wrong"}))
    assert load_models(model_file) is None
    with TestClient(p0b.create_app(p0b.live_source(boundary, [main_path], state), boundary,
                                   pin_query=lambda request, day: investigate(frame, request, day)),
                    base_url=ORIGIN["Origin"]) as session:
        result = session.post("/api/pin-investigation", json=payload(), headers=ORIGIN).json()
        assert result["status"] == "model_unavailable" and result["estimate"] is None and result["n"] == 24


def test_unit_price_and_kriging_constant_residual():
    from scripts.pin_valuation_data import unit_price_wan_ping
    from scripts.pin_valuation_model import krige

    sqm_per_ping = 400 / 121
    assert unit_price_wan_ping(22_000_000, 50 * sqm_per_ping, 2_000_000, 10 * sqm_per_ping) == pytest.approx(50)
    assert unit_price_wan_ping(20_000_000, 40 * sqm_per_ping, 0, 0) == pytest.approx(50)
    assert unit_price_wan_ping(22_000_000, 50 * sqm_per_ping, 2_000_000, None) is None
    rng = np.random.default_rng(23)
    xy = rng.uniform(-500, 500, size=(24, 2))
    assert krige(xy, np.full(len(xy), 0.25), np.zeros(2), 350.0, 0.2, 0.01) == pytest.approx(0.25)


@pytest.fixture
def price_sources(tmp_path):
    boundary_path, mains, state = live_world(tmp_path)
    presale = {
        "鄉鎮市區": "中正區", "交易標的": "房地(土地+建物)+車位",
        "交易年月日": "1150701", "主要用途": "住家用", "建物型態": "住宅大樓(11層含以上有電梯)",
        "建物移轉總面積平方公尺": str(50 * 400 / 121), "建物現況格局-房": "3",
        "建築完成年月": "", "總價元": "22000000", "車位總價元": "2000000",
        "車位移轉總面積平方公尺": str(10 * 400 / 121), "編號": "FIRST", "解約情形": "",
    }
    # Include the fields expected from the original resale Parquet without changing the geocode keys.
    frame = pl.read_parquet(mains).with_columns(
        *(pl.lit(value).alias(key) for key, value in presale.items()
          if key not in ("編號", "交易年月日", "鄉鎮市區", "建築完成年月", "解約情形")),
        pl.lit("1110101").alias("建築完成年月"),
    )
    archive = tmp_path / "official.zip"
    with ZipFile(archive, "w") as bundle:
        bundle.writestr("manifest.csv", write_csv(
            [["name", "schema", "description"], ["a_lvr_land_b.csv", "schema-main-sale.csv", "臺北市預售屋買賣"],
             ["a_lvr_land_b_land.csv", "schema-land.csv", "臺北市土地預售屋買賣"],
             ["a_lvr_land_b_park.csv", "schema-park.csv", "臺北市停車場預售屋買賣"]]
        ))
        bundle.writestr("schema-main-sale.csv", write_csv(
            [["name", "title"], *[[column, column] for column in presale]]
        ))
        bundle.writestr("a_lvr_land_b.csv", write_csv([
            list(presale), list(presale),
            list(presale.values()), list(presale.values()),
            list({**presale, "編號": "CANCELLED", "解約情形": "解約"}.values()),
            list({**presale, "編號": "OTHER"}.values()),
        ]))
        for table, detail in (
            ("land", {"編號": "FIRST", "土地位置": "", "地號": "00010000"}),
            ("park", {"編號": "FIRST", "車位價格": "2000000", "車位面積平方公尺": "33.06"}),
        ):
            bundle.writestr(f"schema-{table}.csv", write_csv(
                [["name", "title"], *[[column, column] for column in detail]]
            ))
            bundle.writestr(f"a_lvr_land_b_{table}.csv", write_csv([list(detail), list(detail), list(detail.values())]))
    archive_hash = hashlib.sha256(archive.read_bytes()).hexdigest()
    release = f"sha256-{archive_hash}"
    archive = archive.rename(tmp_path / f"{release}.zip")
    sidecar = {"downloaded_at_utc": "2026-11-01T00:00:00+00:00", "sha256": archive_hash}
    archive.with_suffix(".json").write_text(json.dumps(sidecar), encoding="utf-8")
    longitude, latitude = INVERSE.transform(X, Y)
    main_path = tmp_path / release / "main.parquet"
    main_path.parent.mkdir()
    frame.with_columns(pl.lit(release).alias("source_release_id")).write_parquet(main_path)
    with closing(sqlite3.connect(state)) as db, db:
        db.execute("UPDATE source_links SET source_release_id = ?", (release,))
        db.execute("UPDATE locations SET longitude=?, latitude=? WHERE status='matched'", (longitude, latitude))
    points = tmp_path / "points.csv"
    points.write_text(write_csv([
        ["county", "record_id", "trade_date", "longitude", "latitude", "known_on", "project_key"],
        ["臺北市", "FIRST", "2026-07-01", str(longitude), str(latitude), "2026-11-10", "PROJECT"],
        ["臺北市", "OTHER", "2026-07-02", str(longitude), str(latitude), "2026-11-10", "PROJECT"],
    ]), encoding="utf-8")
    return boundary_path, main_path, archive, state, points


def test_build_uses_existing_presale_zip_and_exact_official_point(tmp_path, price_sources):
    from scripts.pin_valuation_data import build_dataset

    _, main_path, archive, state, points = price_sources
    destination = tmp_path / "pack"
    pack = build_dataset(destination, [main_path], [archive], state, TODAY, points)
    assert pack["quality"]["presale"]["land_detail_rows"] == 1
    assert pack["quality"]["presale"]["park_detail_rows"] == 1
    frame = pl.read_parquet(destination / "transactions.parquet")
    observed = frame.filter(pl.col("market") == "presale").sort("record_id")
    assert observed["record_id"].to_list() == ["FIRST", "OTHER"]
    assert observed["price_wan_ping"].to_list() == pytest.approx([50, 50])
    assert observed["known_on"][0] == date(2026, 11, 10)
    assert observed["x"][0] == pytest.approx(X) and observed["y"][0] == pytest.approx(Y)
    assert observed["x"][1] is None and observed["location_group"][1] is None
    resale = frame.filter((pl.col("market") == "resale") & pl.col("x").is_not_null())
    assert resale.height == 4
    assert resale["x"][0] == pytest.approx(X) and resale["y"][0] == pytest.approx(Y)


def test_pin_reads_newly_committed_sqlite_points_without_restart(price_sources, monkeypatch):
    monkeypatch.setattr(p0b, "taipei_today", lambda: TODAY)
    boundary_path, main_path, archive, state, points = price_sources
    boundary = load_boundary(boundary_path)
    query = live_pin_query([main_path], [archive], state, presale_points=points)
    app = p0b.create_app(p0b.live_source(boundary, [main_path], state), boundary, pin_query=query)
    with TestClient(app, base_url=ORIGIN["Origin"]) as session:
        def request(**changes):
            response = session.post("/api/pin-investigation", json=payload(**changes), headers=ORIGIN)
            assert response.status_code == 200
            return response.json()

        before = request()
        assert before["n"] == 4
        longitude, latitude = INVERSE.transform(X + 120, Y)
        with closing(sqlite3.connect(state)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE locations SET status='matched', longitude=?, latitude=? WHERE location_key='k5'",
                           (longitude, latitude))
            assert request()["revision"] == before["revision"]
            writer.commit()
        after = request()
        assert after["revision"] != before["revision"]
        assert after["n"] == 5
        assert sum(f["properties"]["n"] for f in after["points"]["features"]) == 5
        assert sum(q["n"] for q in after["quarters"]) == 5
        assert request(market="presale", age_years=None)["n"] == 1
