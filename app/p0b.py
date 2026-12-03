"""Serve the P0b village explorer from one verified snapshot over loopback."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Callable, Literal, TypedDict

import polars as pl
import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape
from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.p0a import (ChatFailure, apply_private_headers, pi_classify, require_same_origin_json, schema_json)

ASSETS = Path(__file__).resolve().parent
SCHEMA_VERSION = 1
BOUNDARY_VERSION = "2026-08-17"
YEARS = tuple(range(2022, 2027))
MIN_MEDIAN_N = 5
MAX_BBOX_SPAN = 3.0
FILES = ("transactions.parquet", "villages.parquet")
MANIFEST_KEYS = {"schema_version", "as_of", "boundary_version", "boundary_sha256", "releases", "quality", "files"}
TX_COLUMNS = {"village_code": pl.String, "status": pl.String, "year": pl.Int32, "price": pl.Float64,
              "longitude": pl.Float64, "latitude": pl.Float64}
VILLAGE_COLUMNS = {"village_code": pl.String, "county": pl.String, "town": pl.String, "name": pl.String,
                   "geojson": pl.String, "min_lon": pl.Float64, "min_lat": pl.Float64,
                   "max_lon": pl.Float64, "max_lat": pl.Float64}
STATUSES = ("assigned", "unlocated", "no_hit", "multiple", "unnamed")
HEX64 = re.compile(r"[a-f0-9]{64}")
CODE = re.compile(r"[0-9A-Za-z_-]{1,32}")
Question = Literal["count", "annual_median"]
QUESTIONS: dict[Question, str] = {"count": "已定位成交有幾筆？", "annual_median": "各年申報單價中位數？"}
PHRASES: dict[Question, str] = {"count": "這個範圍的已定位成交筆數？", "annual_median": "各年度申報單價中位數？"}
PROMPT = ("你是查詢路由器。只分類問題，不回答或計算。已定位成交筆數回傳 count；"
          "各年度申報單價中位數回傳 annual_median；其他回傳 unsupported。依指定 JSON schema 輸出。")


class SnapshotError(ValueError):
    """Snapshot failed verification. Messages never include paths, addresses or transaction values."""


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    village_code: str = Field(min_length=1, max_length=32)
    snapshot: str = Field(min_length=1, max_length=128)
    question_id: Question


class IntentResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    intent: Literal["count", "annual_median", "unsupported"]


INTENT_SCHEMA = schema_json(IntentResult)


class ChatState(TypedDict, total=False):
    village_code: str
    question_id: Question
    result: IntentResult
    answer: str


@dataclass(frozen=True)
class Snapshot:
    id: str
    as_of: str
    names: dict[str, dict]
    villages: pl.DataFrame
    assigned: pl.DataFrame
    annual: dict[tuple[str, int], tuple[int, float | None]]
    overview: bytes


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _hex(value: object) -> bool:
    return isinstance(value, str) and HEX64.fullmatch(value) is not None


def check_manifest(manifest: object) -> dict:
    if not isinstance(manifest, dict) or set(manifest) != MANIFEST_KEYS:
        raise SnapshotError("Manifest schema is invalid")
    quality, files, releases = manifest["quality"], manifest["files"], manifest["releases"]
    try:
        date.fromisoformat(manifest["as_of"])
    except (TypeError, ValueError):
        raise SnapshotError("Manifest as_of is invalid") from None
    valid = (
        type(manifest["schema_version"]) is int and manifest["schema_version"] == SCHEMA_VERSION
        and manifest["boundary_version"] == BOUNDARY_VERSION and _hex(manifest["boundary_sha256"])
        and isinstance(releases, dict) and bool(releases) and all(_hex(v) for v in releases.values())
        and isinstance(quality, dict) and type(quality.get("output_rows")) is int
        and type(quality.get("villages")) is int
        and isinstance(files, dict) and set(files) == set(FILES) and all(_hex(v) for v in files.values())
    )
    if not valid:
        raise SnapshotError("Manifest schema is invalid")
    return manifest


def _read(path: Path, columns: dict) -> pl.DataFrame:
    try:
        fields = pl.read_parquet_schema(path)
        if any(name not in fields or fields[name] != dtype for name, dtype in columns.items()):
            raise SnapshotError("Snapshot Parquet schema is invalid")
        return pl.read_parquet(path, columns=list(columns))
    except SnapshotError:
        raise
    except Exception:
        raise SnapshotError("Snapshot Parquet is unreadable") from None


def _validate(tx: pl.DataFrame, villages: pl.DataFrame, manifest: dict) -> pl.DataFrame:
    quality = manifest["quality"]
    if tx.height != quality["output_rows"] or villages.height != quality["villages"]:
        raise SnapshotError("Snapshot row counts do not match manifest")
    if villages["village_code"].null_count() or villages["village_code"].n_unique() != villages.height:
        raise SnapshotError("Village codes must be unique")
    if not all(CODE.fullmatch(code) for code in villages["village_code"].to_list()):
        raise SnapshotError("Village code format is invalid")
    if tx["status"].null_count() or not tx["status"].is_in(list(STATUSES)).all():
        raise SnapshotError("Transaction status is invalid")
    assigned = tx.filter(pl.col("status") == "assigned")
    codes = villages["village_code"].to_list()
    bad = assigned.filter(
        pl.col("village_code").is_null() | pl.col("longitude").is_null() | pl.col("latitude").is_null()
        | ~pl.col("longitude").is_between(-180, 180) | ~pl.col("latitude").is_between(-90, 90)
        | pl.col("price").is_null() | ~pl.col("price").is_finite() | (pl.col("price") <= 0)
        | pl.col("year").is_null() | ~pl.col("year").is_between(YEARS[0], YEARS[-1])
        | ~pl.col("village_code").is_in(codes))
    if bad.height:
        raise SnapshotError("Assigned transactions are inconsistent with villages")
    return assigned


def _annual(assigned: pl.DataFrame) -> dict[tuple[str, int], tuple[int, float | None]]:
    grouped = assigned.group_by(["village_code", "year"]).agg(
        pl.len().alias("n"), pl.col("price").median().alias("median"))
    return {(code, int(year)): (int(n), float(median) if n >= MIN_MEDIAN_N else None)
            for code, year, n, median in grouped.iter_rows()}


def point_collection(frame: pl.DataFrame) -> dict:
    return {"type": "FeatureCollection", "features": [
        {"type": "Feature", "geometry": {"type": "Point", "coordinates": [lon, lat]}, "properties": {}}
        for lon, lat in frame.select("longitude", "latitude").iter_rows()
    ]}


def load_snapshot(directory: Path) -> Snapshot:
    directory = Path(directory)
    if not directory.is_dir():
        raise SnapshotError("Snapshot directory is missing")
    try:
        raw = (directory / "manifest.json").read_bytes()
        parsed = json.loads(raw)
    except (OSError, ValueError):
        raise SnapshotError("Manifest is missing or unreadable") from None
    manifest = check_manifest(parsed)
    for name, expected in manifest["files"].items():
        try:
            actual = _sha256(directory / name)
        except OSError:
            raise SnapshotError("Snapshot file is missing") from None
        if actual != expected:
            raise SnapshotError("Snapshot file hash does not match manifest")
    tx = _read(directory / "transactions.parquet", TX_COLUMNS)
    villages = _read(directory / "villages.parquet", VILLAGE_COLUMNS)
    assigned = _validate(tx, villages, manifest)
    names = {row["village_code"]: {"county": row["county"], "town": row["town"], "name": row["name"]}
             for row in villages.iter_rows(named=True)}
    snapshot_id = hashlib.sha256(raw).hexdigest()
    overview = {"snapshot": snapshot_id, "boundary_version": BOUNDARY_VERSION,
                "points": point_collection(assigned), "count": assigned.height}
    return Snapshot(
        id=snapshot_id, as_of=manifest["as_of"], names=names, villages=villages.select(list(VILLAGE_COLUMNS)),
        assigned=assigned, annual=_annual(assigned),
        overview=json.dumps(overview, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
    )


def check_bbox(west: float, south: float, east: float, north: float) -> None:
    values = (west, south, east, north)
    if not all(math.isfinite(v) for v in values):
        raise HTTPException(422, "範圍無效。")
    if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
        raise HTTPException(422, "範圍無效。")
    if east - west > MAX_BBOX_SPAN or north - south > MAX_BBOX_SPAN:
        raise HTTPException(422, "範圍過大。")


def bbox_view(source: Snapshot, west: float, south: float, east: float, north: float) -> dict:
    hits = source.villages.filter(
        (pl.col("min_lon") <= east) & (pl.col("max_lon") >= west)
        & (pl.col("min_lat") <= north) & (pl.col("max_lat") >= south))
    features = [
        {"type": "Feature", "id": code, "geometry": json.loads(geojson),
         "properties": {"village_code": code, "county": county, "town": town, "name": name}}
        for code, county, town, name, geojson in hits.select("village_code", "county", "town", "name", "geojson").iter_rows()
    ]
    return {"type": "FeatureCollection", "features": features}


def ping_wan(median: float | None) -> str | None:
    """Median TWD/m² as 萬 TWD per 坪 (400/121 m²), one decimal, rounded half up."""
    if median is None:
        return None
    return str((Decimal(str(median)) * 400 / (121 * 10000)).quantize(Decimal("0.1"), ROUND_HALF_UP))


def scope_view(source: Snapshot, code: str) -> dict:
    rows = source.assigned.filter(pl.col("village_code") == code)
    annual = []
    for year in YEARS:
        n, median = source.annual.get((code, year), (0, None))
        annual.append({"year": year, "n": n, "median": median, "ping_wan": ping_wan(median)})
    return {"village": {"code": code, **source.names[code]}, "snapshot": source.id,
            "points": point_collection(rows), "located": rows.height, "annual": annual}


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


def report_view(source: Snapshot, scope: dict) -> dict:
    village = scope["village"]
    return {
        "scope": f"{village['county']}{village['town']}{village['name']}",
        "vintage": f"資料截止 {source.as_of}｜資料年度 2022–2026｜村里界 {BOUNDARY_VERSION}",
        "snapshot": scope["snapshot"],
        "located": scope["located"],
        "annual": [{"year": row["year"], "n": row["n"], "label": row["ping_wan"] or annual_label(row)}
                   for row in scope["annual"]],
        "filename": f"p0b-{village['code']}.html",
        "warnings": [
            "只納入唯一落入村里界的已定位成交；未定位、多里命中與無命中的列不計入。",
            f"n 以來源成交列計，同一座標的多筆成交分別計入；樣本少於 {MIN_MEDIAN_N} 筆不顯示中位數。",
            "未驗證歷史首次公開時間；統計推估，非正式鑑價。",
        ],
    }


def classify_chat(question_id: Question) -> IntentResult:
    return pi_classify(PROMPT, f"{PHRASES[question_id]}\n{INTENT_SCHEMA}", IntentResult)


def create_app(source: Snapshot, classifier: Callable[[Question], IntentResult] | None = None) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    app.mount("/static", StaticFiles(directory=ASSETS / "static"), name="static")
    templates = Environment(loader=FileSystemLoader(ASSETS / "templates"), autoescape=select_autoescape(("html",)))

    def check_snapshot(snapshot_id: str) -> None:
        if snapshot_id != source.id:
            raise HTTPException(409, "快照已更新，請重新整理頁面。")

    def require_village(code: str) -> None:
        if code not in source.names:
            raise HTTPException(404, "找不到村里。")

    def classify(state: ChatState) -> ChatState:
        if classifier is None:
            raise ChatFailure(503, "尚未設定分類器。")
        result = classifier(state["question_id"])
        if not isinstance(result, IntentResult) or result.intent != state["question_id"]:
            raise ChatFailure(502, "模型分類與固定問題不符。")
        return {"result": result}

    def answer(state: ChatState) -> ChatState:
        return {"answer": answer_text(scope_view(source, state["village_code"]), state["question_id"])}

    graph = (StateGraph(ChatState).add_node("classify", classify).add_node("answer", answer)
             .add_edge(START, "classify").add_edge("classify", "answer").add_edge("answer", END).compile())

    @app.middleware("http")
    async def private_response(request: Request, call_next):
        response = await call_next(request)
        apply_private_headers(response, request.url.path == "/")
        return response

    @app.get("/", response_class=HTMLResponse)
    def page():
        return templates.get_template("p0b.html").render(questions=QUESTIONS)

    @app.get("/api/overview")
    def overview():
        return Response(source.overview, media_type="application/json")

    @app.get("/api/villages")
    def villages(west: float = Query(...), south: float = Query(...),
                 east: float = Query(...), north: float = Query(...)):
        check_bbox(west, south, east, north)
        return bbox_view(source, west, south, east, north)

    @app.get("/api/scope")
    def scope(village_code: str = Query(..., min_length=1, max_length=32),
              snapshot: str = Query(..., min_length=1, max_length=128)):
        check_snapshot(snapshot)
        require_village(village_code)
        return scope_view(source, village_code)

    @app.get("/report.html", response_class=HTMLResponse)
    def report(village_code: str = Query(..., min_length=1, max_length=32),
               snapshot: str = Query(..., min_length=1, max_length=128)):
        check_snapshot(snapshot)
        require_village(village_code)
        view = report_view(source, scope_view(source, village_code))
        return HTMLResponse(templates.get_template("p0b_report.html").render(report=view),
                            headers={"Content-Disposition": f'attachment; filename="{view["filename"]}"'})

    @app.post("/api/chat")
    def chat(body: ChatRequest, request: Request):
        require_same_origin_json(request)
        check_snapshot(body.snapshot)
        require_village(body.village_code)
        try:
            with tracing_context(enabled=False):
                reply = graph.invoke({"village_code": body.village_code, "question_id": body.question_id})["answer"]
        except ChatFailure as error:
            raise HTTPException(error.status, str(error)) from None
        return {"answer": reply, "snapshot": source.id, "village_code": body.village_code}

    return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Serve the P0b village explorer over loopback.")
    parser.add_argument("--snapshot", type=Path, required=True, help="Directory written by scripts.p0b_data build.")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    try:
        source = load_snapshot(args.snapshot)
    except SnapshotError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    uvicorn.run(create_app(source, classify_chat), host="127.0.0.1", port=args.port,
                proxy_headers=False, access_log=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
