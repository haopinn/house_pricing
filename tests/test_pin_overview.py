"""The summary shown as soon as a pin is placed: the same located deals the chat counts."""
from datetime import date

import pytest
from fastapi.testclient import TestClient

import app.analysis_query as analysis_query
import app.p0b as p0b
from app.analysis_query import LiveAnalysis, analyze
from scripts.moa_villages import load_boundary
from test_analysis_query import DEALS, PLACE, TODAY, X, Y, POINTS, book, deal, points, query
from test_p0b_service import ORIGIN, live_world


@pytest.fixture
def live(monkeypatch):
    monkeypatch.setattr(analysis_query, "locate_pin", lambda boundary, lon, lat: PLACE if lon > 121 else None)
    monkeypatch.setattr(analysis_query, "read_points", lambda state: (points(), None))
    monkeypatch.setattr(LiveAnalysis, "_book", lambda self, today: book())
    return LiveAnalysis([], [], "unused", None)


def test_overview_counts_every_building_type_within_one_kilometre(live):
    result = live.overview(121.5, 25.0, TODAY)
    # D1 and D6 at 100 m (one site), D7 at 500 m, D2 at 900 m; D3 at 1,001 m and the two without a point are out.
    assert (result["n"], result["sites"], result["latest_trade_date"]) == (4, 3, "2026-10-01")
    assert sum(f["properties"]["n"] for f in result["points"]["features"]) == 4
    assert len(result["range"]["features"]) == 1
    quarters = {row["quarter"]: row for row in result["quarters"]}
    assert len(quarters) == 21 and result["quarters"][0]["quarter"] == "2021-Q4"
    assert (quarters["2026-Q4"]["n"], quarters["2026-Q4"]["median"]) == (2, 90.0)     # 60 and 120
    assert quarters["2026-Q4"]["lower"] is None                                        # fewer than 10 sites
    assert quarters["2024-Q1"]["n"] == 0 and quarters["2024-Q1"]["median"] is None


def test_overview_and_chat_count_the_same_deals(live):
    chat = analyze(book(), points(), query(months=60), PLACE, TODAY)
    assert live.overview(121.5, 25.0, TODAY)["n"] == chat["scopes"]["nearby"]["n"]


def test_overview_draws_presale_as_a_second_history(live, monkeypatch):
    presale = [deal(20 + i, "信義區", "highrise", date(2024, 2, 1), 2000, 70 + 10 * i, None, "presale") for i in range(3)]
    monkeypatch.setattr(LiveAnalysis, "_book", lambda self, today: book(DEALS + presale))
    near = [("r1", str(20 + i), X + 100, Y) for i in range(2)] + [("r1", "22", X + 5000, Y)]
    monkeypatch.setattr(analysis_query, "read_points", lambda state: (points(POINTS + near), None))
    result = live.overview(121.5, 25.0, TODAY)
    assert (result["n"], result["sites"], result["latest_trade_date"]) == (4, 3, "2026-10-01")     # unchanged by presale
    assert sum(f["properties"]["n"] for f in result["points"]["features"]) == 4
    assert result["presale"]["n"] == 2
    by_quarter = {row["quarter"]: row for row in result["presale"]["quarters"]}
    assert list(by_quarter) == [row["quarter"] for row in result["quarters"]]
    assert (by_quarter["2024-Q1"]["n"], by_quarter["2024-Q1"]["median"]) == (2, 75.0)
    assert by_quarter["2026-Q4"]["n"] == 0 and by_quarter["2026-Q4"]["median"] is None


def test_overview_outside_the_supported_area(live):
    assert live.overview(120.2, 23.0, TODAY) is None


def test_overview_endpoint(tmp_path):
    boundary_path, main_path, state = live_world(tmp_path)
    prepared = load_boundary(boundary_path)
    body = {"longitude": 121.5, "latitude": 25.0}

    def client(pin_overview):
        app = p0b.create_app(p0b.live_source(prepared, [main_path], state), prepared, pin_overview=pin_overview)
        return TestClient(app, base_url=ORIGIN["Origin"])

    def broken(*_):
        raise RuntimeError("/secret/path")

    with client(lambda lon, lat, today: {"n": 1} if lon > 121 else None) as session:
        assert session.post("/api/pin-overview", headers=ORIGIN, json=body).json() == {"status": "ok", "n": 1}
        outside = session.post("/api/pin-overview", headers=ORIGIN, json=body | {"longitude": 120.2})
        assert outside.status_code == 200 and outside.json() == {"status": "outside"}
        assert session.post("/api/pin-overview", json=body).status_code == 403
        for bad in ({"longitude": 191}, {"latitude": None}, {"building_type": "highrise"}):
            assert session.post("/api/pin-overview", headers=ORIGIN, json=body | bad).status_code == 422
    for pin_overview in (None, broken):
        with client(pin_overview) as session:
            response = session.post("/api/pin-overview", headers=ORIGIN, json=body)
            assert response.status_code == 503 and "secret" not in response.text
