"""Serve the P0a explorer privately over loopback."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Callable, Literal, TypedDict, TypeVar

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape
from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context
from pydantic import BaseModel, ConfigDict, ValidationError
from starlette.middleware.trustedhost import TrustedHostMiddleware

from scripts.geocode_moa_locations import STATE, release_paths
from scripts.p0a_data import load_explorer

ASSETS = Path(__file__).resolve().parent
MODEL = "gpt-6-luna"
PI_PROVIDER = "openai-codex"
PI_TIMEOUT_SECONDS = 45.0
PI_SECRET_ENV = ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_CODEX_API_KEY")
logger = logging.getLogger("uvicorn.error")
PROMPT = "你是查詢路由器。只分類問題，不回答或計算。門牌定位覆蓋率回傳 coverage、季度為 null；第 4 季申報單價中位數回傳 quarterly_median、季度為 4；其他回傳 unsupported、季度為 null。依指定 JSON schema 輸出。"
Question = Literal["coverage", "q4"]
QUESTIONS: dict[Question, str] = {
    "coverage": "這批成交的門牌定位覆蓋率？",
    "q4": "第 4 季申報單價中位數？",
}
ModelT = TypeVar("ModelT", bound=BaseModel)


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question_id: Question


class Classification(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    intent: Literal["coverage", "quarterly_median", "unsupported"]
    quarter: int | None


def schema_json(model: type[BaseModel]) -> str:
    return json.dumps(model.model_json_schema(), ensure_ascii=False, sort_keys=True)


SCHEMA_JSON = schema_json(Classification)


class ChatState(TypedDict, total=False):
    question_id: Question
    result: Classification
    answer: str


class ChatFailure(Exception):
    def __init__(self, status: int, message: str):
        self.status = status
        super().__init__(message)


def parse_pi_stdout(stdout: bytes, model: type[ModelT] = Classification) -> tuple[ModelT, dict[str, int | None]]:
    try:
        events = [json.loads(line) for line in stdout.decode("utf-8").splitlines() if line.strip()]
    except ValueError:
        raise ChatFailure(502, "模型沒有回傳有效分類。") from None
    if not events or not all(isinstance(event, dict) for event in events):
        raise ChatFailure(502, "模型沒有回傳有效分類。")
    ends = [event for event in events if event.get("type") == "agent_end"]
    if not ends or events[-1].get("type") != "agent_settled" or events[-1].get("aborted") is not False:
        raise ChatFailure(502, "模型沒有回傳有效分類。")
    messages = ends[-1].get("messages")
    assistants = [m for m in messages if isinstance(m, dict) and m.get("role") == "assistant"] if isinstance(messages, list) else []
    if not assistants:
        raise ChatFailure(502, "模型沒有回傳有效分類。")
    message = assistants[-1]
    if (message.get("provider"), message.get("model"), message.get("stopReason")) != (PI_PROVIDER, MODEL, "stop"):
        raise ChatFailure(502, "模型沒有回傳有效分類。")
    content = message.get("content")
    texts = [part.get("text") for part in content
             if isinstance(part, dict) and part.get("type") == "text"] if isinstance(content, list) else []
    if len(texts) != 1 or not isinstance(texts[0], str):
        raise ChatFailure(502, "模型沒有回傳有效分類。")
    try:
        result = model.model_validate_json(texts[0])
    except ValidationError:
        raise ChatFailure(502, "模型沒有回傳有效分類。") from None
    usage = message.get("usage") if isinstance(message.get("usage"), dict) else {}
    tokens = {key: usage[key] if type(usage.get(key)) is int else None for key in ("input", "output")}
    return result, tokens


def run_pi(system: str, message: str, model: type[ModelT]) -> tuple[ModelT, dict[str, int | None]]:
    env = {key: value for key, value in os.environ.items() if key not in PI_SECRET_ENV}
    argv = ["pi", "-p", "--mode", "json", "--no-session", "--no-tools", "--no-extensions", "--no-mcp",
            "--no-skills", "--no-prompt-templates", "--no-context-files", "--no-approve",
            "--provider", PI_PROVIDER, "--model", MODEL, "--thinking", "off",
            "--system-prompt", system, message]
    with tempfile.TemporaryDirectory() as cwd:
        try:
            completed = subprocess.run(
                argv, cwd=cwd, env=env, shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, timeout=PI_TIMEOUT_SECONDS, check=False,
            )
        except subprocess.TimeoutExpired:
            raise ChatFailure(504, "模型回應逾時。") from None
        except FileNotFoundError:
            raise ChatFailure(503, "找不到 Pi 執行檔。") from None
        except OSError:
            raise ChatFailure(502, "模型服務未能完成分類。") from None
    if completed.returncode != 0:
        raise ChatFailure(502, "模型服務未能完成分類。")
    return parse_pi_stdout(completed.stdout, model)


def pi_classify(system: str, message: str, model: type[ModelT]) -> ModelT:
    started = time.monotonic()
    try:
        result, tokens = run_pi(system, message, model)
    except ChatFailure as error:
        logger.warning("pi classify status=%d elapsed_ms=%d", error.status,
                       round((time.monotonic() - started) * 1000))
        raise
    logger.info("pi classify status=ok elapsed_ms=%d input_tokens=%s output_tokens=%s",
                round((time.monotonic() - started) * 1000), tokens["input"], tokens["output"])
    return result


def classify_question(question_id: Question) -> Classification:
    return pi_classify(PROMPT, f"{QUESTIONS[question_id]}\n{SCHEMA_JSON}", Classification)


def apply_private_headers(response, explorer: bool) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin" if explorer else "no-referrer"
    tiles = " https://tile.openstreetmap.org" if explorer else ""
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        f"img-src 'self' data: blob:{tiles}; worker-src blob:; connect-src 'self'{tiles}; "
        "base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
    )


def require_same_origin_json(request: Request) -> None:
    if request.headers.get("origin") != str(request.base_url).rstrip("/"):
        raise HTTPException(403, "只接受頁面送出的同源請求。")
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(415, "只接受 JSON。")


def report_view(summary: dict) -> dict:
    query = summary["scope"]
    coverage = summary["valid_price_geocode_coverage"]
    matched, eligible, ratio = coverage["matched_address"], coverage["eligible"], coverage["ratio"]
    multi_year = "start_year" in query
    snapshot = hashlib.sha256(json.dumps(
        {key: summary[key] for key in ("scope", "main_sha256", "geocode_snapshot")}, sort_keys=True,
    ).encode()).hexdigest()
    if multi_year:
        period = f"{query['start_year']}–{query['end_year']}"
        filename = f"p0a-{query['start_year']}-{query['end_year']}.html"
        release = f"{len(summary['source_release_ids'])} 個已匯入批次"
    else:
        period = str(query["year"])
        filename = "p0a-112s1.html"
        release = f"112S1（{summary['source_release_id']}）"
    return {
        "scope": f"{query['city']}{query['district']}｜{period} 年成交｜{query['transaction_object']}",
        "release": release,
        "filename": filename,
        "multi_year": multi_year,
        "snapshot": snapshot,
        "coverage": f"{matched:,} / {eligible:,}（{ratio:.2%}）" if ratio is not None else "無資料（0 / 0）",
        "unit": "元/m²",
        "quarters": [
            {"quarter": row["quarter"], "n": row["n"],
             "median": "無資料" if row["median"] is None else f"{row['median']:,}".removesuffix(".0")}
            for row in summary["quarters"]
        ],
        "warnings": [
            "單價統計只含有效單價且已匹配門牌的成交；門牌點精度未驗證。",
            "各年同季合併。資料範圍依已匯入批次，樣本少的季度不宜解讀為趨勢。" if multi_year
            else "單一 release 不代表全年市場。樣本少的季度不宜解讀為趨勢。",
            "未驗證歷史首次公開時間；統計推估，非正式鑑價。",
        ],
    }


def create_app(summary: dict, points: list[tuple[float, float]],
               classifier: Callable[[Question], Classification] | None = None) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    app.mount("/static", StaticFiles(directory=ASSETS / "static"), name="static")
    templates = Environment(loader=FileSystemLoader(ASSETS / "templates"), autoescape=select_autoescape(("html",)))
    report = report_view(summary)
    features = {"type": "FeatureCollection", "features": [
        {"type": "Feature", "geometry": {"type": "Point", "coordinates": position}, "properties": {}}
        for position in points
    ]}

    def classify(state: ChatState) -> ChatState:
        if classifier is None:
            raise ChatFailure(503, "尚未設定分類器。")
        result = classifier(state["question_id"])
        expected = ("coverage", None) if state["question_id"] == "coverage" else ("quarterly_median", 4)
        if (result.intent, result.quarter) != expected:
            raise ChatFailure(502, "模型分類與固定問題不符。")
        return {"result": result}

    def answer(state: ChatState) -> ChatState:
        result = state["result"]
        if result.intent == "coverage":
            text = f"有效單價成交的門牌定位覆蓋率：{report['coverage']}。"
        else:
            q4 = report["quarters"][3]
            median = "無資料" if q4["n"] == 0 else f"{q4['median']} {report['unit']}"
            quarter = "各年第 4 季合併" if report["multi_year"] else "第 4 季"
            text = f"{quarter}申報單價中位數：{median}，n={q4['n']}。"
        return {"answer": f"{report['scope']}。{text}"}

    graph = (StateGraph(ChatState).add_node("classify", classify).add_node("answer", answer)
             .add_edge(START, "classify").add_edge("classify", "answer").add_edge("answer", END).compile())

    @app.middleware("http")
    async def private_response(request: Request, call_next):
        response = await call_next(request)
        apply_private_headers(response, request.url.path == "/")
        return response

    @app.get("/", response_class=HTMLResponse)
    def page():
        return templates.get_template("p0a.html").render(report=report, features=features, questions=QUESTIONS)

    @app.get("/report.html", response_class=HTMLResponse)
    def download():
        return HTMLResponse(templates.get_template("p0a_report.html").render(report=report),
                            headers={"Content-Disposition": f'attachment; filename="{report["filename"]}"'})

    @app.post("/api/chat")
    def chat(body: ChatRequest, request: Request):
        require_same_origin_json(request)
        try:
            with tracing_context(enabled=False):
                answer = graph.invoke({"question_id": body.question_id})["answer"]
        except ChatFailure as error:
            raise HTTPException(error.status, str(error)) from None
        return {"answer": answer, "snapshot": report["snapshot"]}

    return app


def main() -> None:
    summary, points = load_explorer(release_paths(), STATE)
    uvicorn.run(create_app(summary, points, classify_question), host="127.0.0.1", port=8000,
                proxy_headers=False, access_log=False)


if __name__ == "__main__":
    main()
