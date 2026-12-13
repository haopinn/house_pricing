"""Run inside a clean git archive with PYTHONPATH=.:tests. Only synthetic data."""
import re
from pathlib import Path
from tempfile import TemporaryDirectory

import uvicorn
from fastapi.testclient import TestClient

import app.p0b as p0b
from app.analysis_chat import Conversation
from app.analysis_query import LiveAnalysis
from scripts.moa_villages import load_boundary
from test_analysis_chat import patch
from test_analysis_query import TODAY, SQM_PER_PING, source_row, write_batches
from test_p0b_data import P_V1, P_V2, boundary, geocode, wgs
from test_p0b_service import A, B, ORIGIN, FakeClassifier

QUESTIONS = {
    "1500萬能涵蓋多少？": patch(analysis="budget", budget_wan=1500),
    "只看住宅大樓": patch(building_types=["highrise"]),
    "那這裡呢？": patch(),
    "40坪10年3房住宅大樓合理價？": patch(analysis="estimate", building_types=["highrise"],
                                     area_ping=40, rooms=3, age_years=10),
    "近一年走勢": patch(analysis="trend", months=12),
    "房價真的漲，還是新建案占比改變？": patch(analysis="new_build"),
}


def check_questions(cards):
    errors = []
    required = set()
    sections = re.split(r"^## ", cards, flags=re.MULTILINE)[1:]
    for role in ("P1", "P2", "P3"):
        matches = [section for section in sections if section.startswith(role + " ")]
        if len(matches) != 1:
            errors.append(f"{role} 角色卡缺少或重複")
            continue
        questions = set(re.findall(r"問「([^」\n]+)」", matches[0]))
        if not questions:
            errors.append(f"{role} 未指定試用問題")
        required.update(questions)
        errors.extend(f"{role} 缺少解析：{q}" for q in sorted(questions - QUESTIONS.keys()))
    errors.extend(f"產品角色卡缺少問題：{q}" for q in sorted(QUESTIONS.keys() - required))
    if errors:
        raise ValueError("\n".join(errors))


def interpret(question, _current):
    return QUESTIONS.get(question, patch(intent="unsupported", reason="out_of_scope"))


def preview(root):
    prepared = load_boundary(boundary(root / "boundary"))
    rows, sites = [], []
    for i, wan in enumerate(range(1100, 2000, 100)):
        x, y = P_V1 if i < 4 else P_V2
        sites.append(wgs(x + 15 * (i % 4 - 1), y))
        fields = {name: "" for name in p0b.DEAL_COLUMNS}
        fields.update(source_row(str(i), f"S{i}", 鄉鎮市區="中正區" if i < 4 else "大同區",
                                 總價元=str(wan * 10000), 單價元平方公尺=str(wan * 10000 / (40 * SQM_PER_PING))))
        if i < 2:
            fields["建物型態"] = "公寓(5樓含以下無電梯)"
        rows.append(fields)
    mains, archives = write_batches(root, [rows])
    state = root / "state.sqlite3"
    geocode(state, [(mains[0].parent.name, str(i), *site) for i, site in enumerate(sites)])
    p0b.taipei_today = lambda: TODAY
    source = p0b.live_source(prepared, mains, state)
    analysis = LiveAnalysis(mains, archives, state, prepared)
    return p0b.create_app(source, prepared, FakeClassifier(), deals=p0b.deal_lookup(source, mains),
                          pin_overview=analysis.overview, conversation=Conversation(interpret, analysis, p0b.taipei_today))


def check(app):
    with TestClient(app, base_url=ORIGIN["Origin"]) as client:
        for code, n, median in [(A, 4, None), (B, 5, "42.5")]:
            rows = client.get("/api/scope", params={"village_code": code}).json()["annual"]
            year = next(row for row in rows if row["year"] == 2026)
            assert (year["n"], year["ping_wan"]) == (n, median), year
        lon, lat = wgs(*P_V1)
        point = {"longitude": lon, "latitude": lat}
        assert client.post("/api/pin-overview", headers=ORIGIN, json=point).json()["n"] == 9
        data = client.post("/api/ask", headers=ORIGIN, json={**point, "question": "1500萬能涵蓋多少？"}).json()
        assert data["scopes"]["nearby"]["share_within_budget"] == round(5 / 9, 3)


if __name__ == "__main__":
    cards = Path(__file__).resolve().parents[1] / "references" / "reviewers.md"
    check_questions(cards.read_text(encoding="utf-8"))
    with TemporaryDirectory() as tmp:
        app = preview(Path(tmp))
        check(app)
        print("Map centers", wgs(*P_V1), wgs(*P_V2), flush=True)
        uvicorn.run(app, host="127.0.0.1", port=0, access_log=False)
