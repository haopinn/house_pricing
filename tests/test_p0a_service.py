import json
import re
import socket
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import polars as pl
import pytest
from fastapi.testclient import TestClient

import app.p0a as p0a
from app.p0a import (
    MODEL, PI_PROVIDER, PI_TIMEOUT_SECONDS, PROMPT, QUESTIONS, Classification, classify_question, create_app,
    live_explorer,
)
from scripts.p0a_data import ROOT, load_explorer

ORIGIN = {"Origin": "http://127.0.0.1"}
SENTINEL = "SENTINEL UPSTREAM ERROR"
PRICES = ["100000", "200000", "300000", "400000", "500000"]  # rows 1–4 matched at first; row 5 pending
REVISION = re.compile(r'data-revision="([0-9a-f]{64})"')
POINTS = re.compile(r'id="points">(.*?)</script>', re.S)


def lvr_row(row_id: str, price: str) -> dict:
    return {'鄉鎮市區': '中山區', '交易標的': '房地(土地+建物)', '交易年月日': '1131015',
            '建物型態': '', '總價元': '1000', '單價元平方公尺': price, '編號': '', '移轉編號': '',
            'source_release_id': 'r1', 'source_row_id': row_id, 'source_row_number': 1,
            'source_file': 'x', 'source_area_description': '臺北市不動產買賣',
            'parser_version': '1', 'ingested_at_utc': 'now'}


def world(tmp_path: Path, matched: int = 4):
    """Five same-quarter 2024 Zhongshan trades in one release. The first `matched` have committed coordinates."""
    release = tmp_path / "r1"
    release.mkdir()
    main = release / "main.parquet"
    pl.DataFrame([lvr_row(str(i + 1), price) for i, price in enumerate(PRICES)]).write_parquet(main)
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
            db.execute("INSERT INTO locations VALUES (?, 'address', ?, ?, ?, 1)",
                       (f"k{i + 1}", "matched" if done else "pending",
                        121.5 + i / 100 if done else None, 25.05 if done else None))
            db.execute("INSERT INTO source_links VALUES ('r1', ?, ?)", (str(i + 1), f"k{i + 1}"))
    return main, state


def commit_pending_row(state: Path) -> None:
    with closing(sqlite3.connect(state)) as db, db:
        db.execute("UPDATE locations SET status='matched', longitude=121.54, latitude=25.05 WHERE location_key='k5'")


def classifier(question_id):
    if question_id == "coverage":
        return Classification(intent="coverage", quarter=None)
    return Classification(intent="quarterly_median", quarter=4)


def assistant(text, **overrides):
    message = {"role": "assistant", "provider": PI_PROVIDER, "model": MODEL, "stopReason": "stop",
               "content": [{"type": "text", "text": text}], "usage": {"input": 812, "output": 9, "totalTokens": 821}}
    return message | overrides


def events(message, *, settled=True, aborted=False, agent_end=True):
    out = [{"type": "agent_start"}, {"type": "message_end", "message": message}]
    if agent_end:
        out.append({"type": "agent_end", "messages": [{"role": "user", "content": "q"}, message]})
    if settled:
        out.append({"type": "agent_settled", "aborted": aborted})
    return out


def jsonl(items):
    return "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in items).encode()


def reply(intent, quarter):
    return 0, jsonl(events(assistant(json.dumps({"intent": intent, "quarter": quarter}))))


class FakePi:
    """Stands in for subprocess.run; each call consumes one outcome (exception or (returncode, stdout))."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def __call__(self, args, **kwargs):
        self.calls.append((args, kwargs))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        returncode, stdout = outcome
        return subprocess.CompletedProcess(args, returncode, stdout=stdout)


def page_points(text: str) -> dict:
    return json.loads(POINTS.search(text).group(1))


def test_page_and_chat_share_one_live_read_and_allowlisted_egress(tmp_path, monkeypatch):
    for flag in ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2"):
        monkeypatch.setenv(flag, "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "unused-tracing-key")
    for name in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_CODEX_API_KEY"):
        monkeypatch.setenv(name, "must-not-reach-pi")
    unexpected_connections = []

    def reject_connection(_, address):
        unexpected_connections.append(address)
        raise AssertionError("Unexpected real network connection")

    monkeypatch.setattr(socket.socket, "connect", reject_connection)
    main, state = world(tmp_path)
    retry = jsonl(events(assistant("", stopReason="error"), settled=False))
    status, coverage_output = reply("coverage", None)
    fake = FakePi((status, retry + coverage_output), reply("quarterly_median", 4))
    monkeypatch.setattr(p0a.subprocess, "run", fake)

    with TestClient(create_app(live_explorer([main], state), classify_question), base_url=ORIGIN["Origin"]) as browser:
        page = browser.get("/")
        assert page.status_code == 200 and "4 / 5（80.00%）" in page.text
        assert "<td>4</td><td>250,000</td>" in page.text
        revision = REVISION.search(page.text).group(1)
        assert len(page_points(page.text)["features"]) == 4
        assert browser.get("/", headers={"Host": "not-local.invalid"}).status_code == 400
        assert browser.get("/report.html").status_code == 404
        assert "download" not in page.text and "/report.html" not in page.text
        for malformed in ({"question_id": "其他地區"}, {"question_id": "coverage", "prompt": "secret"}):
            assert browser.post("/api/chat", headers=ORIGIN, json=malformed).status_code == 422
        assert browser.post("/api/chat", json={"question_id": "coverage"}).status_code == 403
        assert fake.calls == []

        coverage = browser.post("/api/chat", headers=ORIGIN,
                                json={"question_id": "coverage", "revision": revision}).json()
        quarter = browser.post("/api/chat", headers=ORIGIN,
                               json={"question_id": "q4", "revision": revision}).json()
        assert coverage["revision"] == quarter["revision"] == revision and "update" not in coverage
        assert "4 / 5（80.00%）" in coverage["answer"] and "250,000 元/m²，n=4" in quarter["answer"]
        assert unexpected_connections == []

    assert len(fake.calls) == 2
    for (args, kwargs), question_id in zip(fake.calls, ("coverage", "q4")):
        assert args[:2] == ["pi", "-p"] and args[-1] == f"{QUESTIONS[question_id]}\n" + json.dumps(
            Classification.model_json_schema(), ensure_ascii=False, sort_keys=True)
        assert args[args.index("--system-prompt") + 1] == PROMPT
        for flag, value in (("--mode", "json"), ("--provider", PI_PROVIDER), ("--model", MODEL), ("--thinking", "off")):
            assert args[args.index(flag) + 1] == value
        assert {"--no-session", "--no-tools", "--no-extensions", "--no-mcp", "--no-skills",
                "--no-prompt-templates", "--no-context-files", "--no-approve"} <= set(args)
        assert set(kwargs) == {"cwd", "env", "shell", "stdin", "stdout", "stderr", "timeout", "check"}
        assert kwargs["shell"] is False and kwargs["check"] is False
        assert kwargs["stdin"] is subprocess.DEVNULL and kwargs["stderr"] is subprocess.DEVNULL
        assert kwargs["stdout"] is subprocess.PIPE and kwargs["timeout"] == PI_TIMEOUT_SECONDS == 45.0
        assert not {"OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_CODEX_API_KEY"} & set(kwargs["env"])
        assert Path(kwargs["cwd"]) != ROOT and not Path(kwargs["cwd"]).exists()


def test_pending_to_matched_commit_updates_page_map_panel_and_answer(tmp_path):
    main, state = world(tmp_path)
    fake_classifier = classifier
    with TestClient(create_app(live_explorer([main], state), fake_classifier), base_url=ORIGIN["Origin"]) as browser:
        page = browser.get("/")
        old = REVISION.search(page.text).group(1)
        assert len(page_points(page.text)["features"]) == 4

        with closing(sqlite3.connect(state)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE locations SET status='matched', longitude=121.54, latitude=25.05 WHERE location_key='k5'")
            uncommitted = browser.post("/api/chat", headers=ORIGIN, json={"question_id": "coverage", "revision": old}).json()
            writer.rollback()
        assert uncommitted["revision"] == old and "4 / 5（80.00%）" in uncommitted["answer"]

        commit_pending_row(state)
        after = browser.post("/api/chat", headers=ORIGIN, json={"question_id": "coverage", "revision": old}).json()
        assert after["revision"] != old
        assert after["update"]["panel"]["coverage"] == "5 / 5（100.00%）"
        assert len(after["update"]["points"]["features"]) == 5
        assert "5 / 5（100.00%）" in after["answer"]

        quarter = browser.post("/api/chat", headers=ORIGIN, json={"question_id": "q4", "revision": after["revision"]}).json()
        assert "update" not in quarter and quarter["revision"] == after["revision"]
        assert "300,000 元/m²，n=5" in quarter["answer"]
        panel = after["update"]["panel"]
        assert panel["quarters"][3] == {"quarter": 4, "n": 5, "median": "300,000"}

        fresh = browser.get("/")
        assert REVISION.search(fresh.text).group(1) == after["revision"]
        assert "5 / 5（100.00%）" in fresh.text and len(page_points(fresh.text)["features"]) == 5


def test_empty_initial_map_and_empty_quarter_still_answer(tmp_path):
    main, state = world(tmp_path, matched=0)
    with TestClient(create_app(live_explorer([main], state), classifier), base_url=ORIGIN["Origin"]) as browser:
        page = browser.get("/")
        assert page.status_code == 200 and "0 筆已定位成交" in page.text
        assert "<td>0</td><td>無資料</td>" in page.text
        response = browser.post("/api/chat", headers=ORIGIN,
                                json={"question_id": "q4", "revision": REVISION.search(page.text).group(1)})
        assert response.status_code == 200 and "無資料，n=0" in response.json()["answer"]


def test_missing_state_fails_closed_without_paths(tmp_path):
    main, _ = world(tmp_path)
    missing = tmp_path / "private" / "absent.sqlite3"
    with TestClient(create_app(live_explorer([main], missing), classifier), base_url=ORIGIN["Origin"]) as browser:
        response = browser.get("/")
        assert response.status_code == 503
        assert str(missing) not in response.text and str(tmp_path) not in response.text
        chat = browser.post("/api/chat", headers=ORIGIN, json={"question_id": "coverage"})
        assert chat.status_code == 503 and str(tmp_path) not in chat.text


def test_explorer_spans_releases_and_reads_committed_rows(tmp_path):
    main, state = world(tmp_path)
    last = tmp_path / "r2" / "main.parquet"
    last.parent.mkdir()
    row = pl.read_parquet(main).row(0, named=True)
    pl.DataFrame([{**row, "source_release_id": "r2", "source_row_id": "1", "交易年月日": "1151231",
                   "單價元平方公尺": "999"}]).write_parquet(last)
    with closing(sqlite3.connect(state)) as db, db:
        db.execute("INSERT INTO locations VALUES ('k6', 'address', 'matched', 121.6, 25.1, 1)")
        db.execute("INSERT INTO source_links VALUES ('r2', '1', 'k6')")
    summary, points = load_explorer([main, last], state)
    assert len(points) == 5
    assert summary["valid_price_geocode_coverage"]["eligible"] == 6
    assert summary["quarters"][3] == {"quarter": 4, "n": 5, "median": 200000.0}
    assert summary["scope"]["start_year"] == 2022 and summary["scope"]["end_year"] == 2026


@pytest.mark.parametrize(("outcome", "status"), [
    (subprocess.TimeoutExpired(["pi"], PI_TIMEOUT_SECONDS), 504),
    (FileNotFoundError(SENTINEL), 503),
    (PermissionError(SENTINEL), 502),
    ((1, SENTINEL.encode()), 502),
    ((0, b"\xff\n"), 502),
    ((0, f"{SENTINEL}\n".encode()), 502),
    ((0, b""), 502),
    ((0, jsonl(["not an object"])), 502),
    ((0, jsonl(events(assistant("{}"), agent_end=False))), 502),
    ((0, jsonl(events(assistant("{}"), settled=False))), 502),
    ((0, jsonl(events(assistant("{}"), aborted=True))), 502),
    ((0, jsonl(events(assistant("{}"), agent_end=False)[:1])), 502),
    ((0, jsonl(events(assistant("{}", provider="openai")))), 502),
    ((0, jsonl(events(assistant("{}", model="gpt-5")))), 502),
    ((0, jsonl(events(assistant("{}", stopReason="length")))), 502),
    ((0, jsonl(events(assistant("{}", content=[])))), 502),
    ((0, jsonl(events(assistant(SENTINEL)))), 502),
    ((0, jsonl(events(assistant(json.dumps({"intent": "coverage", "quarter": None, "x": SENTINEL}))))), 502),
    ((0, jsonl(events(assistant(json.dumps({"intent": "coverage", "quarter": "4"}))))), 502),
    (reply("coverage", None), 502),
])
def test_pi_failure_does_not_take_down_page(tmp_path, monkeypatch, caplog, outcome, status):
    caplog.set_level("INFO", logger="uvicorn.error")
    main, state = world(tmp_path)
    monkeypatch.setattr(p0a.subprocess, "run", FakePi(outcome, outcome))  # a reply that fails the schema is retried once
    with TestClient(create_app(live_explorer([main], state), classify_question), base_url=ORIGIN["Origin"]) as browser:
        error = browser.post("/api/chat", headers=ORIGIN, json={"question_id": "q4"})
        assert error.status_code == status and SENTINEL not in error.text
        assert browser.get("/").status_code == 200
    assert SENTINEL not in caplog.text and "pi classify status=" in caplog.text


def test_missing_classifier(tmp_path):
    main, state = world(tmp_path)
    with TestClient(create_app(live_explorer([main], state)), base_url=ORIGIN["Origin"]) as browser:
        assert browser.post("/api/chat", headers=ORIGIN, json={"question_id": "q4"}).status_code == 503
