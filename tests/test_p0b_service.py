import json
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import polars as pl
import pytest
from fastapi.testclient import TestClient

pytest.importorskip("geopandas")
pytest.importorskip("pyarrow")
pytest.importorskip("pyproj")

import app.llm as llm  # noqa: E402
import app.p0b as p0b  # noqa: E402
from app.llm import MODEL, PI_PROVIDER  # noqa: E402
from app.p0b import (  # noqa: E402
    INTENT_SCHEMA, PHRASES, IntentResult, annual_label, classify_chat, create_app, live_source, main, ping_wan,
)
from scripts.p0b_data import BOUNDARY_VERSION, load_boundary  # noqa: E402
from test_p0b_data import AS_OF, COLUMNS, P_V1, P_V2, boundary, row, wgs  # noqa: E402

ORIGIN = {"Origin": "http://127.0.0.1"}
A = "1000101001"  # 臺北市中正區 仁愛里
B = "1000102001"  # 臺北市大同區 仁愛里
PRICES = [100000 * (i + 1) for i in range(5)]  # 100k..500k; the fifth is pending until committed


def live_world(tmp_path: Path, *, matched: int = 4):
    boundary_path = boundary(tmp_path / "boundary")
    directory = tmp_path / "releases" / "rel1"
    directory.mkdir(parents=True)
    main_path = directory / "main.parquet"
    rows = [row("rel1", str(i + 1), roc="1131015", price=str(price)) for i, price in enumerate(PRICES)]
    pl.DataFrame(rows, schema={c: pl.String for c in COLUMNS}).write_parquet(main_path)
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    state = private / "state.sqlite3"
    with closing(sqlite3.connect(state)) as db, db:
        db.executescript("""
            CREATE TABLE request_gate (id INTEGER PRIMARY KEY);
            CREATE TABLE source_links (source_release_id TEXT, source_row_id TEXT, location_key TEXT,
                PRIMARY KEY (source_release_id, source_row_id));
            CREATE TABLE locations (location_key TEXT PRIMARY KEY, method TEXT, status TEXT,
                longitude REAL, latitude REAL, checked_epoch REAL);
        """)
        for i in range(len(PRICES)):
            done = i < matched
            lon, lat = wgs(*P_V1) if done else (None, None)
            db.execute("INSERT INTO locations VALUES (?, 'address', ?, ?, ?, 1)",
                       (f"k{i + 1}", "matched" if done else "pending", lon, lat))
            db.execute("INSERT INTO source_links VALUES ('rel1', ?, ?)", (str(i + 1), f"k{i + 1}"))
    return boundary_path, main_path, state


@pytest.fixture
def clock(monkeypatch):
    monkeypatch.setattr(p0b, "taipei_today", lambda: AS_OF)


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


def annual(scope_body):
    return {row["year"]: row for row in scope_body["annual"]}


def test_annual_labels_and_ping_conversion():
    assert annual_label({"n": 0, "median": None}) == "無已定位成交"
    assert annual_label({"n": 4, "median": None}) == "樣本不足"
    assert annual_label({"n": 5, "median": 300000.0}) == "300,000 元/m²"
    assert ping_wan(None) is None
    assert ping_wan(300000.0) == "99.2"
    assert ping_wan(151.25) == "0.1"  # exactly 0.05 萬/坪


def test_village_scope_and_chat_follow_committed_rows(tmp_path, clock):
    boundary_path, main_path, state = live_world(tmp_path)
    boundary = load_boundary(boundary_path)
    fake = FakeClassifier()
    with TestClient(create_app(live_source(boundary, [main_path], state), boundary, fake),
                    base_url=ORIGIN["Origin"]) as browser:
        overview = browser.get("/api/overview").json()
        assert overview["count"] == 4 and overview["boundary_version"] == BOUNDARY_VERSION
        assert len(overview["points"]["features"]) == 4
        scope = browser.get(f"/api/scope?village_code={A}").json()
        assert "overview" not in scope
        assert scope["located"] == 4 and annual(scope)[2024] == {"year": 2024, "n": 4, "median": None, "ping_wan": None}

        # An uncommitted pending→matched write is invisible to both live reads.
        with closing(sqlite3.connect(state)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE locations SET status='matched', longitude=?, latitude=? WHERE location_key='k5'", wgs(*P_V1))
            assert browser.get(f"/api/scope?village_code={A}").json()["revision"] == scope["revision"]
            assert browser.get("/api/overview").json()["count"] == 4
            writer.rollback()

        with closing(sqlite3.connect(state)) as db, db:
            db.execute("UPDATE locations SET status='matched', longitude=?, latitude=? WHERE location_key='k5'", wgs(*P_V1))

        updated = browser.get(f"/api/scope?village_code={A}").json()
        assert updated["revision"] != scope["revision"] and "overview" not in updated
        assert annual(updated)[2024] == {"year": 2024, "n": 5, "median": 300000.0, "ping_wan": "99.2"}
        assert browser.get("/api/overview").json()["count"] == 5

        count = browser.post("/api/chat", headers=ORIGIN, json={"village_code": A, "question_id": "count"}).json()
        assert count["revision"] == updated["revision"] and count["village_code"] == A and "overview" not in count
        assert "已定位成交 5 筆" in count["answer"] and count["scope"]["located"] == 5
        median = browser.post("/api/chat", headers=ORIGIN,
                              json={"village_code": A, "question_id": "annual_median"}).json()
        assert "overview" not in median and "2024 年 300,000 元/m²（n=5）" in median["answer"]
        assert "2023 年 無已定位成交（n=0）" in median["answer"]
        stale = {"village_code": A, "question_id": "count", "revision": count["revision"]}
        assert browser.post("/api/chat", headers=ORIGIN, json=stale).status_code == 422  # revision is no longer an input

        assert browser.get("/report.html").status_code == 404
        assert "download" not in browser.get("/").text
        assert fake.calls == ["count", "annual_median"]


def test_another_village_commit_keeps_this_village_revision(tmp_path, clock):
    boundary_path, main_path, state = live_world(tmp_path)
    boundary = load_boundary(boundary_path)
    with TestClient(create_app(live_source(boundary, [main_path], state), boundary), base_url=ORIGIN["Origin"]) as browser:
        before = browser.get(f"/api/scope?village_code={A}").json()
        empty = browser.get(f"/api/scope?village_code={B}").json()
        assert empty["located"] == 0 and [row["n"] for row in empty["annual"]] == [0] * 5
        with closing(sqlite3.connect(state)) as db, db:
            db.execute("UPDATE locations SET status='matched', longitude=?, latitude=? WHERE location_key='k5'", wgs(*P_V2))
        after = browser.get(f"/api/scope?village_code={A}").json()
        assert after["revision"] == before["revision"] and after["located"] == 4
        assert browser.get(f"/api/scope?village_code={B}").json()["located"] == 1
        assert browser.get("/api/overview").json()["count"] == 5


def test_bbox_is_static_and_limited(tmp_path, clock):
    boundary_path, main_path, state = live_world(tmp_path)
    boundary = load_boundary(boundary_path)
    west, south = wgs(250000, 2770000)
    east, north = wgs(250100, 2770100)
    box = {"west": west - 0.0002, "south": south - 0.0002, "east": east + 0.0002, "north": north + 0.0002}
    with TestClient(create_app(live_source(boundary, [main_path], state), boundary), base_url=ORIGIN["Origin"]) as browser:
        only_a = browser.get("/api/villages", params=box).json()
        assert [f["id"] for f in only_a["features"]] == [A]
        assert set(only_a["features"][0]["properties"]) == {"village_code", "county", "town", "name"}
        for query in ("west=nan&south=25&east=122&north=26", "west=122&south=25&east=121&north=26",
                      "west=-181&south=25&east=122&north=26", "west=120&south=25&east=124&north=26",
                      "west=121&south=25&east=122"):
            assert browser.get(f"/api/villages?{query}").status_code == 422


def test_unknown_village_and_bad_requests_are_explicit(tmp_path, clock):
    boundary_path, main_path, state = live_world(tmp_path)
    boundary = load_boundary(boundary_path)
    chat = {"village_code": A, "question_id": "count"}
    with TestClient(create_app(live_source(boundary, [main_path], state), boundary, FakeClassifier()),
                    base_url=ORIGIN["Origin"]) as browser:
        assert browser.get("/api/scope?village_code=9999999999").status_code == 404
        assert browser.post("/api/chat", headers=ORIGIN, json=chat | {"village_code": "9999999999"}).status_code == 404
        for malformed in ({"question_id": "count"}, chat | {"question_id": "其他"}, chat | {"prompt": "secret"}):
            assert browser.post("/api/chat", headers=ORIGIN, json=malformed).status_code == 422
        assert browser.post("/api/chat", json=chat).status_code == 403
        assert browser.post("/api/chat", headers={"Origin": "http://evil.invalid"}, json=chat).status_code == 403
        assert browser.post("/api/chat", headers={**ORIGIN, "Content-Type": "text/plain"},
                            content=json.dumps(chat)).status_code in (415, 422)
        assert browser.get("/api/overview", headers={"Host": "evil.invalid"}).status_code == 400


def test_public_origin_allows_only_that_host_and_origin(tmp_path, clock):
    boundary_path, main_path, state = live_world(tmp_path)
    boundary = load_boundary(boundary_path)
    chat = {"village_code": A, "question_id": "count"}
    public = {"Origin": "https://demo.example.test"}
    source = live_source(boundary, [main_path], state)
    # A tunnel forwards plain http to loopback while the browser sends the https origin.
    with TestClient(create_app(source, boundary, FakeClassifier(), public_origin=public["Origin"]),
                    base_url="http://demo.example.test") as browser:
        assert browser.get("/api/overview").status_code == 200
        assert browser.post("/api/chat", headers=public, json=chat).status_code == 200
        for origin in ("https://evil.invalid", "https://demo.example.test:8443"):
            assert browser.post("/api/chat", headers={"Origin": origin}, json=chat).status_code == 403
        assert browser.post("/api/chat", json=chat).status_code == 403
        assert browser.get("/api/overview", headers={"Host": "evil.invalid"}).status_code == 400
        assert browser.post("/api/chat", headers={**ORIGIN, "Host": "127.0.0.1"}, json=chat).status_code == 200  # loopback admin
    with TestClient(create_app(source, boundary, FakeClassifier()), base_url="http://demo.example.test") as browser:
        assert browser.get("/api/overview").status_code == 400   # without the option the public host stays closed
        assert browser.post("/api/chat", headers={**public, "Host": "127.0.0.1"}, json=chat).status_code == 403


def test_missing_state_fails_closed_without_paths(tmp_path, clock):
    boundary_path, main_path, _ = live_world(tmp_path)
    boundary = load_boundary(boundary_path)
    missing = tmp_path / "private" / "absent.sqlite3"
    with TestClient(create_app(live_source(boundary, [main_path], missing), boundary), base_url=ORIGIN["Origin"]) as browser:
        for url in ("/api/overview", f"/api/scope?village_code={A}"):
            response = browser.get(url)
            assert response.status_code == 503
            assert str(missing) not in response.text and str(tmp_path) not in response.text


def test_chat_sends_only_fixed_phrases_to_pi(tmp_path, clock, monkeypatch):
    boundary_path, main_path, state = live_world(tmp_path)
    boundary = load_boundary(boundary_path)
    fake = FakePi(pi_stdout("annual_median"))
    monkeypatch.setattr(llm.subprocess, "run", fake)
    with TestClient(create_app(live_source(boundary, [main_path], state), boundary, classify_chat),
                    base_url=ORIGIN["Origin"]) as browser:
        response = browser.post("/api/chat", headers=ORIGIN, json={"village_code": A, "question_id": "annual_median"})
        assert response.status_code == 200
        assert "2024 年 樣本不足（n=4）" in response.json()["answer"]
    assert fake.args[-1] == PHRASES["annual_median"] + "\n" + INTENT_SCHEMA
    sent = " ".join(fake.args)
    assert A not in sent and "仁愛里" not in sent and "臺北市" not in sent


def test_classifier_mismatch_and_missing_seam_fail_closed(tmp_path, clock):
    boundary_path, main_path, state = live_world(tmp_path)
    boundary = load_boundary(boundary_path)
    body = {"village_code": A, "question_id": "count"}
    source = live_source(boundary, [main_path], state)
    with TestClient(create_app(source, boundary, FakeClassifier(IntentResult(intent="annual_median"))),
                    base_url=ORIGIN["Origin"]) as browser:
        assert browser.post("/api/chat", headers=ORIGIN, json=body).status_code == 502
    with TestClient(create_app(source, boundary), base_url=ORIGIN["Origin"]) as browser:
        assert browser.post("/api/chat", headers=ORIGIN, json=body).status_code == 503


def test_page_keeps_private_defaults(tmp_path, clock):
    boundary_path, main_path, state = live_world(tmp_path)
    boundary = load_boundary(boundary_path)
    with TestClient(create_app(live_source(boundary, [main_path], state), boundary), base_url=ORIGIN["Origin"]) as browser:
        page = browser.get("/")
        assert page.status_code == 200 and "放大後點選村里" in page.text
        assert page.headers["cache-control"] == "no-store"
        assert "default-src 'none'" in page.headers["content-security-policy"]
        assert "https://tile.openstreetmap.org" in page.headers["content-security-policy"]
        assert page.headers["referrer-policy"] == "strict-origin-when-cross-origin"


def test_cli_has_no_snapshot_option_and_rejects_bad_port(capsys):
    with pytest.raises(SystemExit):
        main(["--snapshot", "data/p0b/whatever", "--port", "8000"])
    with pytest.raises(SystemExit):
        main(["--port", "0"])
    capsys.readouterr()   # drop the errors above; --snapshot really is unrecognized
    for bad in (["--public-origin", "http://demo.example.test", "--local-qwen"],
                ["--public-origin", "https://demo.example.test/path", "--local-qwen"],
                ["--public-origin", "https://demo.example.test"]):   # a public instance must not use Luna
        with pytest.raises(SystemExit):
            main(bad)
        assert "unrecognized" not in capsys.readouterr().err   # refused by the option's own check
