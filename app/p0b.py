"""Serve the P0b village explorer over loopback from the live MOA SQLite state."""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Callable, Literal, TypedDict
from urllib.parse import urlsplit

import polars as pl
import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape
from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.analysis_chat import Conversation, interpret_question
from app.chat_trace import ChatTrace
from app.analysis_query import LiveAnalysis
from app import qwen
from app.live import Captured, LiveSource
from app.llm import ChatFailure, pi_classify, schema_json
from app.pin_investigation import PinRequest, investigate, live_pin_query
from scripts.geocode_moa_locations import RENT_RELEASES, STATE, release_paths
from scripts.hedonic_model import load_hedonic
from scripts.p0b_data import (BOUNDARY, BOUNDARY_VERSION, Boundary, BuildError, TransactionCohort, load_boundary,
                              read_located, taipei_today)
from scripts.pin_valuation_data import PING_SQM, _number, _text, age_years, raw_archives, roc_date

ASSETS = Path(__file__).resolve().parent
YEARS = tuple(range(2022, 2027))
MIN_MEDIAN_N = 5
MAX_BBOX_SPAN = 3.0
# Village display boxes come from polygons simplified by DISPLAY_TOLERANCE_M (20 m); pad ~100 m to keep every assigned point.
BBOX_PAD_DEG = 0.001
# A drawn dot is rounded to its map tile, so a click is matched to the nearest located deal within about 50 m.
DEAL_REACH_DEG = 0.0005
DEAL_COLUMNS = ("source_row_id", "土地位置建物門牌", "交易年月日", "總價元", "建物移轉總面積平方公尺", "土地移轉總面積平方公尺",
                "建物型態", "移轉層次", "總樓層數", "建物現況格局-房", "建物現況格局-廳", "建物現況格局-衛",
                "建築完成年月", "主要用途", "主要建材", "電梯", "有無管理組織", "備註")
Question = Literal["count", "annual_median"]
QUESTIONS: dict[Question, str] = {"count": "已定位成交有幾筆？", "annual_median": "各年申報單價中位數？"}
PHRASES: dict[Question, str] = {"count": "這個範圍的已定位成交筆數？", "annual_median": "各年度申報單價中位數？"}
PROMPT = ("你是查詢路由器。只分類問題，不回答或計算。已定位成交筆數回傳 count；"
          "各年度申報單價中位數回傳 annual_median；其他回傳 unsupported。依指定 JSON schema 輸出。")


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


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    village_code: str = Field(min_length=1, max_length=32)
    question_id: Question


class PinPoint(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    longitude: float = Field(ge=-180, le=180, allow_inf_nan=False)
    latitude: float = Field(ge=-90, le=90, allow_inf_nan=False)


class AskRequest(PinPoint):
    thread_id: str | None = Field(default=None, max_length=64)
    question: str

    @field_validator("question")
    @classmethod
    def strip_question(cls, value: str) -> str:
        value = value.strip()
        if not 1 <= len(value) <= 200:
            raise ValueError("問題需為 1 到 200 字。")
        return value


Reason = Literal["wrong_numbers", "misunderstood", "bad_chart", "wrongly_refused", "slow"]


class FeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    thread_id: str = Field(min_length=1, max_length=64)
    turn: int = Field(ge=1, le=2**31 - 1, strict=True)  # strict: true is not turn 1; bounded: SQLite binds it
    rating: Literal["up", "down"]
    reasons: list[Reason] = Field(default_factory=list, max_length=5)
    comment: str = ""

    @field_validator("reasons")
    @classmethod
    def sort_reasons(cls, value: list[Reason]) -> list[Reason]:
        return sorted(set(value))

    @field_validator("comment")
    @classmethod
    def strip_comment(cls, value: str) -> str:
        value = value.strip()
        if len(value) > 500:
            raise ValueError("留言最多 500 字。")
        return value

    @model_validator(mode="after")
    def up_has_no_details(self):
        if self.rating == "up" and (self.reasons or self.comment):
            raise ValueError("讚不需要原因或留言。")
        return self


class IntentResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    intent: Literal["count", "annual_median", "unsupported"]


INTENT_SCHEMA = schema_json(IntentResult)


class ChatState(TypedDict, total=False):
    village_code: str
    question_id: Question
    scope: dict
    result: IntentResult
    answer: str


@dataclass(frozen=True)
class View:
    """One consistent read of the committed matches (all of them, or those near one village): assigned rows,
    village-year medians and overview points."""
    as_of: str
    assigned: pl.DataFrame
    annual: dict[tuple[str, int], tuple[int, float | None]]
    points: dict


def check_bbox(west: float, south: float, east: float, north: float) -> None:
    values = (west, south, east, north)
    if not all(math.isfinite(v) for v in values):
        raise HTTPException(422, "範圍無效。")
    if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
        raise HTTPException(422, "範圍無效。")
    if east - west > MAX_BBOX_SPAN or north - south > MAX_BBOX_SPAN:
        raise HTTPException(422, "範圍過大。")


def bbox_view(villages: pl.DataFrame, west: float, south: float, east: float, north: float) -> dict:
    hits = villages.filter(
        (pl.col("min_lon") <= east) & (pl.col("max_lon") >= west)
        & (pl.col("min_lat") <= north) & (pl.col("max_lat") >= south))
    features = [
        {"type": "Feature", "id": code, "geometry": json.loads(geojson),
         "properties": {"village_code": code, "county": county, "town": town, "name": name}}
        for code, county, town, name, geojson in hits.select("village_code", "county", "town", "name", "geojson").iter_rows()
    ]
    return {"type": "FeatureCollection", "features": features}


def _annual(assigned: pl.DataFrame) -> dict[tuple[str, int], tuple[int, float | None]]:
    grouped = assigned.group_by(["village_code", "year"]).agg(
        pl.len().alias("n"), pl.col("price").median().alias("median"))
    return {(code, int(year)): (int(n), float(median) if n >= MIN_MEDIAN_N else None)
            for code, year, n, median in grouped.iter_rows()}


def build_view(day: date, tx: pl.DataFrame) -> View:
    assigned = tx.filter(pl.col("status") == "assigned")
    return View(as_of=day.isoformat(), assigned=assigned, annual=_annual(assigned),
                points=point_collection(list(assigned.select("longitude", "latitude").iter_rows())))


def overview_body(captured: Captured[View]) -> dict:
    return {"revision": captured.revision, "boundary_version": BOUNDARY_VERSION,
            "points": captured.data.points, "count": captured.data.assigned.height}


def ping_wan(median: float | None) -> str | None:
    """Median TWD/m² as 萬 TWD per 坪 (400/121 m²), one decimal, rounded half up."""
    if median is None:
        return None
    return str((Decimal(str(median)) * 400 / (121 * 10000)).quantize(Decimal("0.1"), ROUND_HALF_UP))


def scope_view(names: dict[str, dict], view: View, code: str) -> dict:
    located = view.assigned.filter(pl.col("village_code") == code).height
    annual = []
    for year in YEARS:
        n, median = view.annual.get((code, year), (0, None))
        annual.append({"year": year, "n": n, "median": median, "ping_wan": ping_wan(median)})
    return {"village": {"code": code, **names[code]}, "located": located, "annual": annual}


def annual_label(row: dict) -> str:
    if row["n"] == 0:
        return "無已定位成交"
    if row["n"] < MIN_MEDIAN_N:
        return "樣本不足"
    return f"{row['median']:,}".removesuffix(".0") + " 元/m²"


def answer_text(scope: dict, question_id: Question) -> str:
    village = scope["village"]
    place = f"{village['county']}{village['town']}{village['name']}"
    if question_id == "count":
        return f"{place}：已定位成交 {scope['located']:,} 筆（2022–2026 年）。"
    rows = "；".join(f"{row['year']} 年 {annual_label(row)}（n={row['n']}）" for row in scope["annual"])
    return f"{place}各年申報單價中位數：{rows}。"


def classify_chat(question_id: Question) -> IntentResult:
    return pi_classify(PROMPT, f"{PHRASES[question_id]}\n{INTENT_SCHEMA}", IntentResult)


def live_source(boundary: Boundary, mains: list[Path], state: Path = STATE) -> LiveSource:
    """Read committed matches and their cached villages on every capture.

    The transaction cohort (eligible rows, group statistics, conflicts) is prepared only when the Taipei date rolls over.
    """
    releases = [path.parent.name for path in mains]
    cohorts: dict[str, TransactionCohort] = {}
    bounds = {row["village_code"]: (row["min_lon"] - BBOX_PAD_DEG, row["min_lat"] - BBOX_PAD_DEG,
                                    row["max_lon"] + BBOX_PAD_DEG, row["max_lat"] + BBOX_PAD_DEG)
              for row in boundary.table.iter_rows(named=True)}

    def build(day: str, located: list) -> View:
        cohort = cohorts.get(day)
        if cohort is None:
            for old in cohorts.values():
                old.close()
            cohorts.clear()
            cohort = cohorts[day] = TransactionCohort(mains, date.fromisoformat(day))
        tx = cohort.publish_located(boundary, located)
        return build_view(date.fromisoformat(day), tx)

    # shortcut: a village read still scans the whole partial index (34 ms simulated at full coverage);
    # add a longitude-leading index if it gets slow
    return LiveSource(read=lambda: read_located(state, releases, boundary.sha), build=build,
                      key=lambda: taipei_today().isoformat(),
                      evidence=lambda rows: [row[:4] for row in rows],
                      read_scope=lambda scope: read_located(state, releases, boundary.sha,
                                                            scope if isinstance(scope, tuple) else bounds[scope]))


def _trimmed(value: float) -> str:
    return f"{round(value, 1):,}".removesuffix(".0")


def deal_view(row: dict) -> dict:
    """One deal as the page shows it. Anything the source left blank is omitted."""
    trade, built = roc_date(_text(row, "交易年月日")), roc_date(_text(row, "建築完成年月"))
    total = _number(_text(row, "總價元"))
    areas = {name: _number(_text(row, column)) for name, column in
             (("建物面積", "建物移轉總面積平方公尺"), ("土地面積", "土地移轉總面積平方公尺"))}
    counts = [(_text(row, f"建物現況格局-{unit}"), unit) for unit in "房廳衛"]
    floor, floors = _text(row, "移轉層次"), _text(row, "總樓層數")
    age = age_years(built, trade) if trade else None
    items = [("門牌", _text(row, "土地位置建物門牌")),
             *((name, f"{_trimmed(area / PING_SQM)} 坪" if area else "") for name, area in areas.items()),
             ("屋型", _text(row, "建物型態")),
             ("樓層", f"{floor}（共{floors}）" if floor and floors else floor),
             ("格局", "".join(n + unit for n, unit in counts) if any(n not in ("", "0") for n, _ in counts) else ""),
             ("屋齡", f"{age:.0f} 年（{built} 完工）" if age is not None else ""),
             ("用途", _text(row, "主要用途")), ("建材", _text(row, "主要建材")), ("電梯", _text(row, "電梯")),
             ("管理組織", _text(row, "有無管理組織")), ("備註", _text(row, "備註"))]
    return {"date": trade.isoformat() if trade else None,
            "total": f"{_trimmed(total / 10000)} 萬元" if total else None,
            "unit": f"{ping_wan(row['price'])} 萬元/坪", "items": [[label, value] for label, value in items if value]}


def deal_lookup(source: LiveSource, mains: list[Path]) -> Callable[[float, float], dict]:
    """The deals drawn as one dot, newest first: every located deal at the coordinate nearest to the click."""
    paths = {path.parent.name: path for path in mains}

    def lookup(longitude: float, latitude: float) -> dict:
        captured = source.capture((longitude - DEAL_REACH_DEG, latitude - DEAL_REACH_DEG,
                                   longitude + DEAL_REACH_DEG, latitude + DEAL_REACH_DEG))
        near = captured.data.assigned
        distance = (pl.col("longitude") - longitude) ** 2 + (pl.col("latitude") - latitude) ** 2
        spot = near.sort(distance).select("longitude", "latitude").head(1)
        here = near.join(spot, on=["longitude", "latitude"])
        rows = []
        for (release,), group in here.group_by("source_release_id"):
            details = (pl.scan_parquet(paths[release])
                       .filter(pl.col("source_row_id").is_in(group["source_row_id"].to_list()))
                       .select(DEAL_COLUMNS).collect())
            rows += details.join(group.select("source_row_id", "price"), on="source_row_id").to_dicts()
        deals = sorted((deal_view(row) for row in rows), key=lambda deal: deal["date"] or "", reverse=True)
        return {"revision": captured.revision, "n": len(deals), "deals": deals}

    return lookup


def create_app(source: LiveSource, boundary: Boundary,
               classifier: Callable[[Question], IntentResult] | None = None, *,
               pin_query: Callable[[PinRequest, date], dict] | None = None,
               conversation: Conversation | None = None,
               pin_overview: Callable[[float, float, date], dict | None] | None = None,
               deals: Callable[[float, float], dict] | None = None,
               public_origin: str | None = None) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    allowed_hosts = ["127.0.0.1", "localhost"]
    if public_origin is not None:
        allowed_hosts.append(urlsplit(public_origin).hostname)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=3)
    app.mount("/static", StaticFiles(directory=ASSETS / "static"), name="static")
    templates = Environment(loader=FileSystemLoader(ASSETS / "templates"), autoescape=select_autoescape(("html",)))
    names = {row["village_code"]: {"county": row["county"], "town": row["town"], "name": row["name"]}
             for row in boundary.table.iter_rows(named=True)}

    def require_village(code: str) -> None:
        if code not in names:
            raise HTTPException(404, "找不到村里。")

    def classify(state: ChatState) -> ChatState:
        if classifier is None:
            raise ChatFailure(503, "尚未設定分類器。")
        result = classifier(state["question_id"])
        if not isinstance(result, IntentResult) or result.intent != state["question_id"]:
            raise ChatFailure(502, "模型分類與固定問題不符。")
        return {"result": result}

    def answer(state: ChatState) -> ChatState:
        return {"answer": answer_text(state["scope"], state["question_id"])}

    graph = (StateGraph(ChatState).add_node("classify", classify).add_node("answer", answer)
             .add_edge(START, "classify").add_edge("classify", "answer").add_edge("answer", END).compile())

    @app.middleware("http")
    async def private_response(request: Request, call_next):
        response = await call_next(request)
        apply_private_headers(response, request.url.path == "/")
        return response

    @app.get("/", response_class=HTMLResponse)
    def page():
        return templates.get_template("p0b.html").render(
            questions=QUESTIONS, local_qwen=conversation is not None and conversation.model == qwen.MODEL)

    @app.get("/api/overview")
    def overview():
        return JSONResponse(overview_body(source.capture()))

    @app.get("/api/villages")
    def villages(west: float = Query(...), south: float = Query(...),
                 east: float = Query(...), north: float = Query(...)):
        check_bbox(west, south, east, north)
        return JSONResponse(bbox_view(boundary.table, west, south, east, north))

    @app.get("/api/scope")
    def scope(village_code: str = Query(..., min_length=1, max_length=32)):
        require_village(village_code)
        captured = source.capture(village_code)
        return {"revision": captured.revision, **scope_view(names, captured.data, village_code)}

    @app.post("/api/pin-investigation")
    def pin_investigation(body: PinRequest, request: Request):
        require_same_origin_json(request, public_origin)
        today = taipei_today()
        try:
            result = pin_query(body, today) if pin_query is not None else investigate(None, body, today)
        except Exception:
            raise HTTPException(503, "落釘調查資料暫時無法使用。") from None
        return JSONResponse(result)

    @app.post("/api/deals")
    def deals_at_dot(body: PinPoint, request: Request):
        require_same_origin_json(request, public_origin)
        if deals is None:
            raise HTTPException(503, "尚未設定成交明細。")
        try:
            return deals(body.longitude, body.latitude)
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503, "成交明細暫時無法使用。") from None

    @app.post("/api/pin-overview")
    def overview_of_pin(body: PinPoint, request: Request):
        require_same_origin_json(request, public_origin)
        if pin_overview is None:
            raise HTTPException(503, "尚未設定落釘摘要。")
        try:
            result = pin_overview(body.longitude, body.latitude, taipei_today())
        except Exception:
            raise HTTPException(503, "落釘摘要暫時無法使用。") from None
        return {"status": "outside"} if result is None else {"status": "ok", **result}

    @app.post("/api/ask")
    def ask(body: AskRequest, request: Request):
        require_same_origin_json(request, public_origin)
        if conversation is None:
            raise HTTPException(503, "尚未設定問答。")
        try:
            return conversation.ask(body.thread_id, body.question, body.longitude, body.latitude)
        except ChatFailure as error:
            raise HTTPException(error.status, str(error)) from None
        except Exception:
            raise HTTPException(503, "查詢資料暫時無法使用。") from None

    @app.post("/api/feedback")
    def feedback(body: FeedbackRequest, request: Request):
        require_same_origin_json(request, public_origin)
        trace = conversation.trace if conversation is not None else None
        if trace is None:
            raise HTTPException(503, "尚未設定回饋。")
        try:
            saved = trace.feedback(body.thread_id, body.turn, body.rating, body.reasons, body.comment)
        except sqlite3.Error:
            raise HTTPException(503, "回饋暫時無法儲存。") from None
        if not saved:
            raise HTTPException(404, "找不到這一輪問答。")
        return {"status": "saved"}

    @app.post("/api/chat")
    def chat(body: ChatRequest, request: Request):
        require_same_origin_json(request, public_origin)
        require_village(body.village_code)
        captured = source.capture(body.village_code)  # the single live read for this action
        scope_body = scope_view(names, captured.data, body.village_code)
        try:
            with tracing_context(enabled=False):
                reply = graph.invoke({"village_code": body.village_code, "question_id": body.question_id,
                                      "scope": scope_body})["answer"]
        except ChatFailure as error:
            raise HTTPException(error.status, str(error)) from None
        return {"answer": reply, "village_code": body.village_code, "revision": captured.revision,
                "scope": scope_body}

    return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Serve the P0b village explorer over loopback.")
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--public-origin", help="public https origin served through a tunnel, e.g. https://example.com")
    parser.add_argument("--local-qwen", action="store_true", help="use local qwen35-server for pin questions")
    pin_source = parser.add_mutually_exclusive_group()
    pin_source.add_argument("--pin-model", type=Path, help="approved pin model JSON (file, no MLflow)")
    pin_source.add_argument("--pin-registry", action="store_true",
                            help="serve the champion of each market from data/mlflow; markets without one abstain")
    parser.add_argument("--presale-points", type=Path, help="official presale point CSV")
    parser.add_argument("--hedonic", type=Path, help="valuation model JSON from scripts.hedonic_model or scripts.tree_model")
    parser.add_argument("--history", type=Path, help="validated P0b historical market manifest")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    public_origin = None
    if args.public_origin is not None:
        try:
            parts = urlsplit(args.public_origin)
            port = parts.port
        except ValueError:
            parser.error("--public-origin is not a valid URL")
        if parts.scheme != "https" or not parts.hostname:
            parser.error("--public-origin must be an https origin with a host name")
        if parts.username is not None or parts.password is not None or parts.path not in ("", "/") \
                or parts.query or parts.fragment:
            parser.error("--public-origin must not contain credentials, a path, a query, or a fragment")
        if not args.local_qwen:
            parser.error("--public-origin requires --local-qwen (a public instance must not use the cloud model)")
        public_origin = f"https://{parts.hostname}" + (f":{port}" if port is not None else "")
    try:
        boundary = load_boundary(BOUNDARY)
        mains = release_paths()
        source = live_source(boundary, mains, STATE)
        source.capture()
        archives = raw_archives()
        pin_query = live_pin_query(mains, archives, STATE, presale_points=args.presale_points,
                                   model_path=args.pin_model, registry=args.pin_registry)
        model = load_hedonic(args.hedonic)
        if args.hedonic is not None and model is None:
            print("WARNING: 估價模型無法使用，估價功能停用。", file=sys.stderr)
        from app.analysis_history import history_inputs
        history = history_inputs(args.history) if args.history is not None else None
        live = LiveAnalysis(mains, archives, STATE, boundary, model=model, rents=release_paths(RENT_RELEASES),
                            history=history)
        live._book(taipei_today())  # build the deal book now so the first pin of the day does not wait for it
        trace = ChatTrace()
        if args.local_qwen:
            conversation = Conversation(qwen.interpret_local, live, taipei_today, model=qwen.MODEL, trace=trace)
        else:
            conversation = Conversation(interpret_question, live, taipei_today, trace=trace)
    except BuildError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    except HTTPException as error:
        print(f"ERROR: {error.detail}", file=sys.stderr)
        return 1
    except Exception as error:
        print(f"ERROR: P0b 資料無法載入（{type(error).__name__}）。", file=sys.stderr)
        return 1
    classifier = (lambda question_id: IntentResult(intent=question_id)) if args.local_qwen else classify_chat
    uvicorn.run(create_app(source, boundary, classifier, pin_query=pin_query, conversation=conversation,
                           pin_overview=live.overview, deals=deal_lookup(source, mains), public_origin=public_origin),
                host="127.0.0.1", port=args.port,
                proxy_headers=False, access_log=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
