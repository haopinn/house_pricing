import json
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
)
from scripts.p0a_data import ROOT, load_explorer, load_slice
from test_p0a_data import fixture

ORIGIN = {"Origin": "http://127.0.0.1"}
SENTINEL = "SENTINEL UPSTREAM ERROR"


@pytest.fixture
def data(tmp_path):
    main, snapshot = fixture(tmp_path)
    return load_slice(main, snapshot, "r")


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


def test_page_chat_and_export_share_one_slice_and_allowlisted_egress(data, monkeypatch):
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
    retry = jsonl(events(assistant("", stopReason="error"), settled=False))
    status, coverage_output = reply("coverage", None)
    fake = FakePi((status, retry + coverage_output), reply("quarterly_median", 4))
    monkeypatch.setattr(p0a.subprocess, "run", fake)

    with TestClient(create_app(*data, classify_question), base_url=ORIGIN["Origin"]) as browser:
        page = browser.get("/")
        assert page.status_code == 200 and "121.234567" in page.text
        file = browser.get("/report.html")
        assert file.headers["content-disposition"] == 'attachment; filename="p0a-112s1.html"'
        assert "121.234567" not in file.text and "<script" not in file.text
        for response in (page, file):
            assert "1 / 3（33.33%）" in response.text and "無資料" in response.text
            assert "<td>1</td><td>100</td>" in response.text
        assert browser.get("/", headers={"Host": "not-local.invalid"}).status_code == 400
        for malformed in ({"question_id": "其他地區"}, {"question_id": "coverage", "prompt": "secret"}):
            assert browser.post("/api/chat", headers=ORIGIN, json=malformed).status_code == 422
        assert browser.post("/api/chat", json={"question_id": "coverage"}).status_code == 403
        assert fake.calls == []
        coverage = browser.post("/api/chat", headers=ORIGIN, json={"question_id": "coverage"}).json()
        quarter = browser.post("/api/chat", headers=ORIGIN, json={"question_id": "q4"}).json()
        assert coverage["snapshot"] == quarter["snapshot"] and coverage["snapshot"] in file.text
        assert "1 / 3（33.33%）" in coverage["answer"] and "100 元/m²，n=1" in quarter["answer"]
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


def test_explorer_spans_releases_and_shares_the_startup_snapshot(tmp_path):
    main, _ = fixture(tmp_path)
    row = pl.read_parquet(main).row(0, named=True)
    first = tmp_path / "r1" / "main.parquet"
    last = tmp_path / "r2" / "main.parquet"
    for path, dates in ((first, ("1101231", "1110101")), (last, ("1151231", "1160101", "1150101"))):
        path.parent.mkdir()
        pl.DataFrame([
            {**row, "交易年月日": date, "source_release_id": path.parent.name,
             "source_row_id": str(i), "單價元平方公尺": str(100 * (i + 1))}
            for i, date in enumerate(dates)
        ]).write_parquet(path)

    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    state = private / "state.sqlite3"
    with closing(sqlite3.connect(state)) as cache:
        with cache:
            cache.executescript("""
                CREATE TABLE request_gate (id INTEGER PRIMARY KEY);
                CREATE TABLE source_links (source_release_id TEXT, source_row_id TEXT, location_key TEXT,
                    PRIMARY KEY (source_release_id, source_row_id));
                CREATE TABLE locations (location_key TEXT PRIMARY KEY, method TEXT, status TEXT,
                    longitude REAL, latitude REAL, checked_epoch REAL);
                INSERT INTO locations VALUES ('a', 'address', 'matched', 121, 25, 1),
                    ('b', 'address', 'matched', 121.1, 25.1, 2),
                    ('c', 'address', 'pending', NULL, NULL, NULL);
                INSERT INTO source_links VALUES ('r1', '0', 'a'), ('r1', '1', 'a'), ('r2', '0', 'b'),
                    ('r2', '1', 'b'), ('r2', '2', 'c');
            """)
        summary, points = load_explorer([first, last], state)
        assert points == [(121, 25), (121.1, 25.1)]
        assert summary["valid_price_geocode_coverage"]["eligible"] == 3
        assert summary["quarters"][0] == {"quarter": 1, "n": 1, "median": 200}
        assert summary["quarters"][3] == {"quarter": 4, "n": 1, "median": 100}
        app = create_app(summary, points, lambda _: Classification(intent="quarterly_median", quarter=4))

        with cache:
            cache.execute("UPDATE locations SET status='matched', longitude=121, latitude=25 WHERE location_key='c'")
        later, later_points = load_explorer([first, last], state)
        assert len(later_points) == 3 and later["geocode_snapshot"] != summary["geocode_snapshot"]

    with TestClient(app, base_url=ORIGIN["Origin"]) as browser:
        page = browser.get("/")
        assert "2022–2026 年成交" in page.text and "2 筆已定位成交" in page.text
        assert "來源與限制" not in page.text and "快照指紋" not in page.text
        file = browser.get("/report.html")
        assert file.headers["content-disposition"] == 'attachment; filename="p0a-2022-2026.html"'
        assert "<script" not in file.text and "121.1" not in file.text
        answer = browser.post("/api/chat", headers=ORIGIN, json={"question_id": "q4"}).json()
        assert answer["snapshot"] in file.text
        assert "各年第 4 季合併申報單價中位數：100 元/m²，n=1" in answer["answer"]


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
def test_pi_failure_does_not_take_down_page_or_export(data, monkeypatch, caplog, outcome, status):
    caplog.set_level("INFO", logger="uvicorn.error")
    monkeypatch.setattr(p0a.subprocess, "run", FakePi(outcome))
    with TestClient(create_app(*data, classify_question), base_url=ORIGIN["Origin"]) as browser:
        error = browser.post("/api/chat", headers=ORIGIN, json={"question_id": "q4"})
        assert error.status_code == status and SENTINEL not in error.text
        assert browser.get("/").status_code == browser.get("/report.html").status_code == 200
    assert SENTINEL not in caplog.text and "pi classify status=" in caplog.text


def test_missing_classifier_and_empty_quarter(data, monkeypatch):
    summary, points = data
    with TestClient(create_app(summary, points), base_url=ORIGIN["Origin"]) as browser:
        assert browser.post("/api/chat", headers=ORIGIN, json={"question_id": "q4"}).status_code == 503
    summary["quarters"][3] = {"quarter": 4, "n": 0, "median": None}
    fake = FakePi(reply("quarterly_median", 4))
    monkeypatch.setattr(p0a.subprocess, "run", fake)
    with TestClient(create_app(*data, classify_question), base_url=ORIGIN["Origin"]) as browser:
        response = browser.post("/api/chat", headers=ORIGIN, json={"question_id": "q4"})
        assert response.status_code == 200 and "無資料，n=0" in response.json()["answer"]
    assert len(fake.calls) == 1
