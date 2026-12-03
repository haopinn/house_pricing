import hashlib
import json
import subprocess
from pathlib import Path

import polars as pl
import pytest
from fastapi.testclient import TestClient

import app.p0a as p0a
from app.p0a import MODEL, PI_PROVIDER
from app.p0b import (
    BOUNDARY_VERSION, INTENT_SCHEMA, PHRASES, IntentResult, SnapshotError, annual_label, ping_wan, classify_chat, create_app,
    load_snapshot, main,
)

ORIGIN = {"Origin": "http://127.0.0.1"}
A = "6300010001"  # 臺北市中正區仁愛里
B = "6300020001"  # 臺北市大同區仁愛里: same village name, different code
TX_SCHEMA = {"source_release_id": pl.String, "source_row_id": pl.String, "county": pl.String, "town": pl.String,
             "year": pl.Int32, "price": pl.Float64, "longitude": pl.Float64, "latitude": pl.Float64,
             "village_code": pl.String, "status": pl.String}
VILLAGE_SCHEMA = {"village_code": pl.String, "county": pl.String, "town": pl.String, "name": pl.String,
                  "geojson": pl.String, "min_lon": pl.Float64, "min_lat": pl.Float64,
                  "max_lon": pl.Float64, "max_lat": pl.Float64}


def tx_row(row_id, *, code=None, status="assigned", year=2024, price=100.0, lon=121.505, lat=25.035):
    return {"source_release_id": "rel1", "source_row_id": row_id, "county": "臺北市", "town": "中正區",
            "year": year, "price": float(price), "longitude": lon, "latitude": lat,
            "village_code": code, "status": status}


ROWS = [
    *[tx_row(f"a23-{i}", code=A, year=2023, price=100 * (i + 1)) for i in range(4)],
    *[tx_row(f"a24-{i}", code=A, year=2024, price=100 * (i + 1)) for i in range(5)],
    tx_row("b24", code=B, year=2024, price=300, lon=121.555),
    tx_row("u1", status="unlocated", year=2024, price=50, lon=None, lat=None),
    tx_row("u2", status="unlocated", year=2025, price=60, lon=None, lat=None),
    tx_row("m1", status="multiple", year=2024, price=70),
    tx_row("n1", status="no_hit", year=2024, price=80, lon=121.6, lat=25.1),
]


def village(code, town, west):
    east, north, south = west + 0.01, 25.04, 25.03
    geojson = {"type": "Polygon", "coordinates": [[[west, south], [east, south], [east, north], [west, north], [west, south]]]}
    return {"village_code": code, "county": "臺北市", "town": town, "name": "仁愛里",
            "geojson": json.dumps(geojson, ensure_ascii=False, separators=(",", ":")),
            "min_lon": west, "min_lat": south, "max_lon": east, "max_lat": north}


VILLAGES = [village(A, "中正區", 121.50), village(B, "大同區", 121.55)]


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_snapshot(root: Path, *, rows=ROWS, villages=VILLAGES, manifest=None) -> Path:
    root.mkdir()
    tx = pl.DataFrame(rows, schema=TX_SCHEMA)
    vt = pl.DataFrame(villages, schema=VILLAGE_SCHEMA)
    tx.write_parquet(root / "transactions.parquet")
    vt.write_parquet(root / "villages.parquet")
    body = {
        "schema_version": 1, "as_of": "2026-12-03", "boundary_version": BOUNDARY_VERSION,
        "boundary_sha256": "c" * 64, "releases": {"rel1": "d" * 64},
        "quality": {"output_rows": tx.height, "villages": vt.height},
        "files": {name: sha(root / name) for name in ("transactions.parquet", "villages.parquet")},
    }
    (root / "manifest.json").write_text(json.dumps(body | (manifest or {}), ensure_ascii=False), encoding="utf-8")
    return root


@pytest.fixture
def source(tmp_path):
    return load_snapshot(write_snapshot(tmp_path / "snapshot"))


def assistant(text):
    return {"role": "assistant", "provider": PI_PROVIDER, "model": MODEL, "stopReason": "stop",
            "content": [{"type": "text", "text": text}], "usage": {"input": 1, "output": 1}}


def pi_stdout(intent):
    events = [{"type": "agent_start"}, {"type": "agent_end", "messages": [assistant(json.dumps({"intent": intent}))]},
              {"type": "agent_settled", "aborted": False}]
    return "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events).encode()


class FakeClassifier:
    def __init__(self, result=None):
        self.result = result
        self.calls = []

    def __call__(self, question_id):
        self.calls.append(question_id)
        return self.result or IntentResult(intent=question_id)


class FakePi:
    def __init__(self, stdout):
        self.stdout = stdout
        self.args = None

    def __call__(self, args, **kwargs):
        self.args = args
        return subprocess.CompletedProcess(args, 0, stdout=self.stdout)


def test_manifest_and_file_hashes_fail_closed(tmp_path):
    root = write_snapshot(tmp_path / "ok")
    assert load_snapshot(root).id == hashlib.sha256((root / "manifest.json").read_bytes()).hexdigest()
    with pytest.raises(SnapshotError, match="does not exist|missing"):
        load_snapshot(tmp_path / "absent")
    tampered = write_snapshot(tmp_path / "tampered")
    (tampered / "villages.parquet").write_bytes(b"not parquet")
    with pytest.raises(SnapshotError, match="hash"):
        load_snapshot(tampered)
    with pytest.raises(SnapshotError, match="schema"):
        load_snapshot(write_snapshot(tmp_path / "version", manifest={"schema_version": 2}))
    with pytest.raises(SnapshotError, match="schema"):
        load_snapshot(write_snapshot(tmp_path / "boundary", manifest={"boundary_version": "2025-01-01"}))
    with pytest.raises(SnapshotError, match="row counts"):
        load_snapshot(write_snapshot(tmp_path / "counts", manifest={"quality": {"output_rows": 1, "villages": 2}}))


def test_counts_medians_and_table_share_one_backend(source):
    sid = source.id
    fake = FakeClassifier()
    with TestClient(create_app(source, fake), base_url=ORIGIN["Origin"]) as browser:
        overview = browser.get("/api/overview").json()
        assert overview["count"] == 10 and overview["snapshot"] == sid
        assert overview["boundary_version"] == BOUNDARY_VERSION
        assert all(feature["properties"] == {} for feature in overview["points"]["features"])

        scope_a = browser.get(f"/api/scope?village_code={A}&snapshot={sid}").json()
        assert scope_a["village"] == {"code": A, "county": "臺北市", "town": "中正區", "name": "仁愛里"}
        annual = {row["year"]: row for row in scope_a["annual"]}
        assert annual[2022] == {"year": 2022, "n": 0, "median": None, "ping_wan": None}
        assert annual[2023] == {"year": 2023, "n": 4, "median": None, "ping_wan": None}
        assert annual[2024] == {"year": 2024, "n": 5, "median": 300.0, "ping_wan": "0.1"}
        assert annual[2025]["n"] == 0 and annual[2026]["n"] == 0
        assert scope_a["located"] == 9 and len(scope_a["points"]["features"]) == 9

        scope_b = browser.get(f"/api/scope?village_code={B}&snapshot={sid}").json()
        assert scope_b["village"]["name"] == "仁愛里" and scope_b["village"]["code"] == B
        assert scope_b["located"] == 1
        assert {row["year"]: row["n"] for row in scope_b["annual"]} == {2022: 0, 2023: 0, 2024: 1, 2025: 0, 2026: 0}

        count = browser.post("/api/chat", headers=ORIGIN, json={"village_code": A, "snapshot": sid, "question_id": "count"}).json()
        median = browser.post("/api/chat", headers=ORIGIN, json={"village_code": A, "snapshot": sid, "question_id": "annual_median"}).json()
        assert "已定位成交 9 筆" in count["answer"] and count["snapshot"] == sid and count["village_code"] == A
        assert "2024 年 300 元/m²（n=5）" in median["answer"]
        assert "2023 年 樣本不足（n=4）" in median["answer"] and "2022 年 無已定位成交（n=0）" in median["answer"]

        report = browser.get(f"/report.html?village_code={A}&snapshot={sid}")
        assert report.status_code == 200 and sid in report.text
        assert report.headers["content-disposition"] == 'attachment; filename="p0b-6300010001.html"'
        assert report.headers["cache-control"] == "no-store"
        assert "<td>0.1</td>" in report.text and "中位數（萬元/坪）" in report.text and "元/m²" not in report.text and "樣本不足" in report.text and "無已定位成交" in report.text
        assert "仁愛里" in report.text and "<script" not in report.text and "121.5" not in report.text
        assert "2026-12-03" in report.text and "2022–2026" in report.text
    assert fake.calls == ["count", "annual_median"]


def test_annual_labels_follow_the_threshold():
    assert annual_label({"n": 0, "median": None}) == "無已定位成交"
    assert annual_label({"n": 1, "median": None}) == "樣本不足"
    assert annual_label({"n": 4, "median": None}) == "樣本不足"
    assert annual_label({"n": 5, "median": 300.0}) == "300 元/m²"
    assert annual_label({"n": 12, "median": 199378.5}) == "199,378.5 元/m²"


def test_per_ping_conversion_rounds_half_up():
    assert ping_wan(None) is None
    assert ping_wan(151.25) == "0.1"  # exactly 0.05 萬/坪
    assert ping_wan(161108.5) == "53.3"
    assert ping_wan(302500.0) == "100.0"


def test_bbox_is_ordered_finite_and_limited(source):
    with TestClient(create_app(source), base_url=ORIGIN["Origin"]) as browser:
        only_a = browser.get("/api/villages", params={"west": 121.49, "south": 25.02, "east": 121.52, "north": 25.05}).json()
        assert [f["id"] for f in only_a["features"]] == [A]
        assert set(only_a["features"][0]["properties"]) == {"village_code", "county", "town", "name"}
        assert only_a["features"][0]["properties"]["village_code"] == A
        both = browser.get("/api/villages", params={"west": 121.49, "south": 25.02, "east": 121.6, "north": 25.05}).json()
        assert {f["id"] for f in both["features"]} == {A, B}
        for query in ("west=nan&south=25&east=122&north=26", "west=122&south=25&east=121&north=26",
                      "west=-181&south=25&east=122&north=26", "west=120&south=25&east=124&north=26",
                      "west=121&south=25&east=122"):
            assert browser.get(f"/api/villages?{query}").status_code == 422


def test_unknown_stale_and_bad_requests_are_explicit(source):
    sid = source.id
    stale = "0" * 64
    with TestClient(create_app(source, FakeClassifier()), base_url=ORIGIN["Origin"]) as browser:
        assert browser.get("/api/scope?village_code=9999999999&snapshot=" + sid).status_code == 404
        assert browser.get(f"/api/scope?village_code={A}&snapshot={stale}").status_code == 409
        assert browser.get(f"/report.html?village_code={A}&snapshot={stale}").status_code == 409
        assert browser.get(f"/report.html?village_code=9999999999&snapshot={sid}").status_code == 404
        chat = {"village_code": A, "snapshot": sid, "question_id": "count"}
        assert browser.post("/api/chat", headers=ORIGIN, json=chat | {"snapshot": stale}).status_code == 409
        assert browser.post("/api/chat", headers=ORIGIN, json=chat | {"village_code": "9999999999"}).status_code == 404
        for malformed in ({"question_id": "count"}, chat | {"question_id": "其他"}, chat | {"prompt": "secret"}):
            assert browser.post("/api/chat", headers=ORIGIN, json=malformed).status_code == 422
        assert browser.post("/api/chat", json=chat).status_code == 403
        assert browser.post("/api/chat", headers={"Origin": "http://evil.invalid"}, json=chat).status_code == 403
        assert browser.post("/api/chat", headers={**ORIGIN, "Content-Type": "text/plain"},
                            content=json.dumps(chat)).status_code in (415, 422)
        assert browser.get("/api/overview", headers={"Host": "evil.invalid"}).status_code == 400


def test_chat_sends_only_fixed_phrases_to_pi(source, monkeypatch):
    fake = FakePi(pi_stdout("annual_median"))
    monkeypatch.setattr(p0a.subprocess, "run", fake)
    with TestClient(create_app(source, classify_chat), base_url=ORIGIN["Origin"]) as browser:
        response = browser.post("/api/chat", headers=ORIGIN,
                                json={"village_code": A, "snapshot": source.id, "question_id": "annual_median"})
        assert response.status_code == 200 and "300 元/m²" in response.json()["answer"]
    assert fake.args[-1] == PHRASES["annual_median"] + "\n" + INTENT_SCHEMA
    sent = " ".join(fake.args)
    assert A not in sent and "仁愛里" not in sent and source.id not in sent and "臺北市" not in sent


def test_classifier_mismatch_and_missing_seam_fail_closed(source):
    body = {"village_code": A, "snapshot": source.id, "question_id": "count"}
    with TestClient(create_app(source, FakeClassifier(IntentResult(intent="annual_median"))),
                    base_url=ORIGIN["Origin"]) as browser:
        assert browser.post("/api/chat", headers=ORIGIN, json=body).status_code == 502
    with TestClient(create_app(source), base_url=ORIGIN["Origin"]) as browser:
        assert browser.post("/api/chat", headers=ORIGIN, json=body).status_code == 503


def test_page_and_headers_keep_private_defaults(source):
    with TestClient(create_app(source), base_url=ORIGIN["Origin"]) as browser:
        page = browser.get("/")
        assert page.status_code == 200 and "放大後點選村里" in page.text and "121.5" not in page.text
        assert page.headers["cache-control"] == "no-store"
        assert "default-src 'none'" in page.headers["content-security-policy"]
        assert "https://tile.openstreetmap.org" in page.headers["content-security-policy"]
        assert page.headers["referrer-policy"] == "strict-origin-when-cross-origin"
        report = browser.get(f"/report.html?village_code={A}&snapshot={source.id}")
        assert report.headers["referrer-policy"] == "no-referrer"
        assert "tile.openstreetmap" not in report.headers["content-security-policy"]


def test_cli_rejects_bad_port_and_missing_snapshot(tmp_path):
    with pytest.raises(SystemExit):
        main(["--snapshot", str(tmp_path), "--port", "0"])
    assert main(["--snapshot", str(tmp_path / "absent")]) == 1
