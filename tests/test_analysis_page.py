"""Static contract of the multi-turn question panel. Rendering is checked in a real browser by the reviewer."""
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.p0b as p0b
from scripts.moa_villages import load_boundary
from test_p0b_service import ORIGIN, live_world

STATIC = Path(p0b.ASSETS) / "static"


@pytest.fixture
def page(tmp_path):
    boundary_path, main_path, state = live_world(tmp_path)
    prepared = load_boundary(boundary_path)
    with TestClient(p0b.create_app(p0b.live_source(prepared, [main_path], state), prepared),
                    base_url=ORIGIN["Origin"]) as session:
        yield session, session.get("/").text


def test_panel_markup(page):
    session, html = page
    panel = html[html.index('id="pin-panel"'):]
    for removed in ("pin-form", "pin-center", "用地圖中心", "近五年的成交", "送出查詢"):
        assert removed not in html
    overview = panel[panel.index('id="pin-overview"'):]     # shown by itself once a pin is placed
    for kept in ('id="pin-summary"', 'id="pin-chart"', 'id="pin-years"', "年度"):
        assert kept in overview
    assert re.search(r'<p[^>]*id="pin-status"[^>]*role="status"', panel) and "非正式鑑價" in panel
    textarea = re.search(r'<textarea[^>]*id="ask-input"[^>]*>', panel).group()
    assert 'maxlength="200"' in textarea and "required" in textarea
    assert re.search(r'<label[^>]*for="ask-input"', panel)
    assert re.search(r'<p[^>]*id="ask-status"[^>]*role="status"', panel)
    assert re.search(r'<ol[^>]*id="ask-log"', panel) and 'id="ask-reset"' in panel
    assert "OpenAI" in panel and "座標不會外送" in panel
    for path in ("/static/p0b-ask.js", "/static/p0b-ask.css"):
        assert path in html and session.get(path).status_code == 200
    assert html.index("p0b-pin.js") < html.index("p0b-ask.js")


def test_deal_details_are_wired_and_never_inject_markup(page):
    _, html = page
    assert html.index("p0b-deals.js") < html.index("/static/p0b.js") and "點一下看明細" in html and "雙擊" not in html
    script = (STATIC / "p0b-deals.js").read_text(encoding="utf-8")
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "setHTML", "document.write", "eval("):
        assert banned not in script
    assert "/api/deals" in script and "雙擊" not in script
    for name in ("p0b-deals.js", "p0b.js", "p0b-pin.js"):     # one click opens the details, with no wait for a second
        assert "dblclick" not in (STATIC / name).read_text(encoding="utf-8")
    if node := shutil.which("node"):
        for name in ("p0b-deals.js", "p0b.js"):
            assert subprocess.run([node, "--check", str(STATIC / name)], capture_output=True).returncode == 0


def test_rows_chart_contract(page):
    _, html = page
    assert 'id="ask-hint"' in html and "畫" in html
    script = (STATIC / "p0b-ask.js").read_text(encoding="utf-8")
    # create_chart rows are routed by shape; the older kinds keep their own renderers.
    assert "Array.isArray(chart.rows)" in script and "askRowsFigure" in script
    for kept in ("chart.series", "chart.bins", "chart.groups", "chart.points", "ASK_CHARTS"):
        assert kept in script
    assert "chart.revision" not in script and "樣本不足" in script
    assert "open = false" in script and "chart.excluded" in script
    for name in ("phase-path.md", "north-star.md"):
        assert "create_chart" in (Path(__file__).resolve().parents[1] / "docs" / name).read_text(encoding="utf-8")


def test_feedback_controls_contract(page):
    _, html = page
    assert "問題、圖釘位置、查詢紀錄與回饋內容會保存在本服務的主機上" in html
    script = (STATIC / "p0b-ask.js").read_text(encoding="utf-8")
    for kept in ("/api/feedback", "aria-pressed", "data.thread_id", "data.turn", "這輪回答有幫助", "這輪回答有問題",
                 "請勿填寫個資", "500", "無法送出回饋。"):
        assert kept in script
    # The codes are the stored contract; the labels are what the reader sees.
    for code, label in [("wrong_numbers", "數字或結果有誤"), ("misunderstood", "誤解問題（範圍、期間、屋型不對）"),
                        ("bad_chart", "圖表不對或看不懂"), ("wrongly_refused", "不該拒答或追問"), ("slow", "回答太慢")]:
        assert code in script and label in script


def test_scripts_never_inject_markup_and_parse():
    script = (STATIC / "p0b-ask.js").read_text(encoding="utf-8")
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert banned not in script
    assert "/api/ask" in script and "pinInvestigation" in script
    assert re.search(r"\bpin\s*:\s*\(\)\s*=>", (STATIC / "p0b-pin.js").read_text(encoding="utf-8"))
    if node := shutil.which("node"):
        for name in ("p0b-ask.js", "p0b-pin.js"):
            assert subprocess.run([node, "--check", str(STATIC / name)], capture_output=True).returncode == 0
