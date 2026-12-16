"""Serve the P0a explorer privately over loopback from the live MOA SQLite state."""
from __future__ import annotations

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
from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai.messages import ModelResponse, RequestUsage, TextPart, UserPromptPart
from pydantic_ai.models import Model
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.live import Captured, LiveSource
from app.llm import ChatFailure, classify
from scripts.geocode_moa_locations import STATE, release_paths
from scripts.p0a_data import Cohort, read_matched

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
WARNINGS = [
    "單價統計只含有效單價且已匹配門牌的成交；門牌點精度未驗證。",
    "各年同季合併。資料範圍依已匯入批次，樣本少的季度不宜解讀為趨勢。",
    "未驗證歷史首次公開時間；統計推估，非正式鑑價。",
]
ModelT = TypeVar("ModelT", bound=BaseModel)


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question_id: Question
    revision: str | None = Field(default=None, min_length=1, max_length=128)


class Classification(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    intent: Literal["coverage", "quarterly_median", "unsupported"]
    quarter: int | None


def schema_json(model: type[BaseModel]) -> str:
    return json.dumps(model.model_json_schema(), ensure_ascii=False, sort_keys=True)


SCHEMA_JSON = schema_json(Classification)


class ChatState(TypedDict, total=False):
    question_id: Question
    view: Captured
    result: Classification
    answer: str


def pi_text(stdout: bytes) -> tuple[str, dict[str, int | None]]:
    """The assistant text of one finished Pi JSON run, after checking provider, model and stop reason."""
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
    usage = message.get("usage") if isinstance(message.get("usage"), dict) else {}
    tokens = {key: usage[key] if type(usage.get(key)) is int else None for key in ("input", "output")}
    return texts[0], tokens


def run_pi(system: str, message: str) -> tuple[str, dict[str, int | None]]:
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
    return pi_text(completed.stdout)


class PiModel(Model):
    """Luna through the Pi CLI, which holds the OAuth login. Pi takes one system prompt and one message."""

    @property
    def model_name(self) -> str:
        return MODEL

    @property
    def system(self) -> str:
        return PI_PROVIDER

    async def request(self, messages, model_settings, model_request_parameters) -> ModelResponse:
        # A retry arrives as more turns; Pi has no history, so they are flattened into the one message.
        texts = [part.content if isinstance(part, UserPromptPart) else f"上一次回覆：{part.content}"
                 for message in messages for part in message.parts if isinstance(part, (UserPromptPart, TextPart))]
        text, tokens = run_pi(messages[-1].instructions or "", "\n\n".join(texts))
        logger.info("pi request input_tokens=%s output_tokens=%s", tokens["input"], tokens["output"])
        return ModelResponse(parts=[TextPart(text)], model_name=MODEL,
                             usage=RequestUsage(input_tokens=tokens["input"] or 0, output_tokens=tokens["output"] or 0))


PI = PiModel()


def pi_classify(system: str, message: str, model: type[ModelT]) -> ModelT:
    started = time.monotonic()
    try:
        result = classify(PI, system, message, model)
    except ChatFailure as error:
        logger.warning("pi classify status=%d elapsed_ms=%d", error.status,
                       round((time.monotonic() - started) * 1000))
        raise
    logger.info("pi classify status=ok elapsed_ms=%d", round((time.monotonic() - started) * 1000))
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


def require_same_origin_json(request: Request, public_origin: str | None = None) -> None:
    origin = request.headers.get("origin")
    allowed = [str(request.base_url).rstrip("/")] + ([public_origin] if public_origin is not None else [])
    # A missing Origin is refused explicitly: it must never match an unset public_origin.
    if origin is None or origin not in allowed:
        raise HTTPException(403, "只接受頁面送出的同源請求。")
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(415, "只接受 JSON。")


def point_collection(points: list[tuple[float, float]]) -> dict:
    return {"type": "FeatureCollection", "features": [
        {"type": "Feature", "geometry": {"type": "Point", "coordinates": position}, "properties": {}}
        for position in points
    ]}


def panel_view(summary: dict) -> dict:
    """Everything the panel shows, derived from one summary."""
    query = summary["scope"]
    coverage = summary["valid_price_geocode_coverage"]
    matched, eligible, ratio = coverage["matched_address"], coverage["eligible"], coverage["ratio"]
    period = f"{query['start_year']}–{query['end_year']}" if "start_year" in query else str(query["year"])
    return {
        "scope": f"{query['city']}{query['district']}｜{period} 年成交｜{query['transaction_object']}",
        "multi_year": "start_year" in query,
        "coverage": f"{matched:,} / {eligible:,}（{ratio:.2%}）" if ratio is not None else "無資料（0 / 0）",
        "unit": "元/m²",
        "quarters": [
            {"quarter": row["quarter"], "n": row["n"],
             "median": "無資料" if row["median"] is None else f"{row['median']:,}".removesuffix(".0")}
            for row in summary["quarters"]
        ],
        "warnings": WARNINGS,
    }


def answer_text(panel: dict, question_id: Question) -> str:
    if question_id == "coverage":
        text = f"有效單價成交的門牌定位覆蓋率：{panel['coverage']}。"
    else:
        q4 = panel["quarters"][3]
        median = "無資料" if q4["n"] == 0 else f"{q4['median']} {panel['unit']}"
        quarter = "各年第 4 季合併" if panel["multi_year"] else "第 4 季"
        text = f"{quarter}申報單價中位數：{median}，n={q4['n']}。"
    return f"{panel['scope']}。{text}"


def live_explorer(mains: list[Path], state: Path = STATE) -> LiveSource:
    """Prepare the fixed 2022–2026 cohort once; each capture reads committed matches from SQLite."""
    cohort = Cohort({path: path.parent.name for path in mains}, (2022, 2026), live=True)
    releases = cohort.releases

    def build(_key: str, matched: list) -> dict:
        summary, points = cohort.publish(matched)
        return {"points": point_collection(points), "panel": panel_view(summary)}

    return LiveSource(read=lambda: read_matched(state, releases, keys=cohort.keys), build=build)


def create_app(source: LiveSource, classifier: Callable[[Question], Classification] | None = None) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    app.mount("/static", StaticFiles(directory=ASSETS / "static"), name="static")
    templates = Environment(loader=FileSystemLoader(ASSETS / "templates"), autoescape=select_autoescape(("html",)))

    def classify(state: ChatState) -> ChatState:
        if classifier is None:
            raise ChatFailure(503, "尚未設定分類器。")
        result = classifier(state["question_id"])
        expected = ("coverage", None) if state["question_id"] == "coverage" else ("quarterly_median", 4)
        if (result.intent, result.quarter) != expected:
            raise ChatFailure(502, "模型分類與固定問題不符。")
        return {"result": result}

    def answer(state: ChatState) -> ChatState:
        return {"answer": answer_text(state["view"].data["panel"], state["question_id"])}

    graph = (StateGraph(ChatState).add_node("classify", classify).add_node("answer", answer)
             .add_edge(START, "classify").add_edge("classify", "answer").add_edge("answer", END).compile())

    @app.middleware("http")
    async def private_response(request: Request, call_next):
        response = await call_next(request)
        apply_private_headers(response, request.url.path == "/")
        return response

    @app.get("/", response_class=HTMLResponse)
    def page():
        captured = source.capture()
        return templates.get_template("p0a.html").render(
            revision=captured.revision, points=captured.data["points"], panel=captured.data["panel"],
            questions=QUESTIONS)

    @app.post("/api/chat")
    def chat(body: ChatRequest, request: Request):
        require_same_origin_json(request)
        captured = source.capture()  # the single live read for this action
        try:
            with tracing_context(enabled=False):
                reply = graph.invoke({"question_id": body.question_id, "view": captured})["answer"]
        except ChatFailure as error:
            raise HTTPException(error.status, str(error)) from None
        response = {"answer": reply, "revision": captured.revision}
        if body.revision != captured.revision:
            response["update"] = {"points": captured.data["points"], "panel": captured.data["panel"]}
        return response

    return app


def main() -> None:
    try:
        source = live_explorer(release_paths(), STATE)
        source.capture()
    except Exception as error:
        raise SystemExit(f"ERROR: P0a 資料無法載入（{type(error).__name__}）。") from None
    uvicorn.run(create_app(source, classify_question), host="127.0.0.1", port=8000,
                proxy_headers=False, access_log=False)


if __name__ == "__main__":
    main()
