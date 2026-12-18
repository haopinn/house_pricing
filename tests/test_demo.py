"""The public demo must keep serving the numbers its own self-check expects."""
from fastapi.testclient import TestClient

import app.p0b as p0b
from scripts.demo import build, check
from test_p0b_data import P_V1, wgs
from test_p0b_service import ORIGIN


def test_demo_serves_its_documented_numbers(tmp_path, monkeypatch):
    monkeypatch.setattr(p0b, "taipei_today", p0b.taipei_today)  # build() overwrites this global; restore it after the test
    check(build(tmp_path))


def test_demo_takes_a_thumbs_down(tmp_path, monkeypatch):
    monkeypatch.setattr(p0b, "taipei_today", p0b.taipei_today)
    lon, lat = wgs(*P_V1)
    with TestClient(build(tmp_path), base_url=ORIGIN["Origin"]) as session:
        reply = session.post("/api/ask", headers=ORIGIN,
                             json={"longitude": lon, "latitude": lat, "question": "未來 5–10 年哪些區域看漲，值得投資？"}).json()
        body = {"thread_id": reply["thread_id"], "turn": reply["turn"], "rating": "down", "reasons": ["wrongly_refused"]}
        assert session.post("/api/feedback", headers=ORIGIN, json=body).status_code == 200
