"""Multi-turn chart regression tests for the pin chat: create_chart runs inside analyze on the same connection."""
import re

import pytest

from app.charts import ChartRequest
from app.analysis_chat import ChartPatch, DEFAULT_QUERY, Patch, chart_answer, chart_problem, evidence, merge, merge_chart
from test_analysis_chat import LAT, LON, patch, section, talk

LINE = {"kind": "line", "x": "time", "y": "price_wan_ping", "scope": "district"}


def nodes(reply):
    return [step["node"] for step in section(reply, "Execution Trace")["steps"]]


def test_year_chart_then_one_year_follow_up_is_quarterly():
    chat, _ = talk(patch(analysis="chart", chart=LINE, months=60), patch(months=12))
    first = chat.ask(None, "畫年度單價走勢", LON, LAT)
    assert first["chart"]["grain"] == "year"
    assert nodes(first) == ["interpret", "merge", "create_chart", "respond"]
    second = chat.ask(first["thread_id"], "改近一年", LON, LAT)
    assert second["chart"]["grain"] == "quarter" and second["status"] == "answered"
    assert second["query"]["chart"] == first["query"]["chart"]      # the follow-up keeps the spec
    assert second["changed"] == ["months"]


def test_chart_type_switch_keeps_the_other_fields():
    chat, _ = talk(patch(analysis="chart", chart=LINE, months=60),
                   patch(chart={"kind": "bars", "x": "building_type"}))
    first = chat.ask(None, "畫年度單價走勢", LON, LAT)
    second = chat.ask(first["thread_id"], "改成各屋型的長條圖", LON, LAT)
    assert second["status"] == "answered" and second["chart"]["kind"] == "bars"
    assert second["chart"]["x_label"] == "屋型"
    assert second["query"]["chart"] == {"kind": "bars", "x": "building_type", "y": "price_wan_ping", "scope": "district"}
    assert set(second["changed"]) == {"chart"}


def test_histogram_follow_up_answers_without_a_line_chart():
    chat, _ = talk(patch(analysis="chart", chart=LINE, months=60),
                   patch(chart={"kind": "hist", "x": "total_wan", "scope": "district"}))
    first = chat.ask(None, "畫年度單價走勢", LON, LAT)
    second = chat.ask(first["thread_id"], "改成總價直方圖", LON, LAT)
    assert second["status"] == "answered" and second["chart"]["kind"] == "hist"
    assert second["chart"]["bin_width"] == 500.0


def test_invalid_chart_is_refused_and_the_previous_good_state_stays():
    chat, _ = talk(patch(analysis="chart", chart=LINE, months=60),
                   patch(chart={"x": "age_years"}),        # line charts need x=time
                   patch(months=24))
    first = chat.ask(None, "畫年度單價走勢", LON, LAT)
    refused = chat.ask(first["thread_id"], "折線圖的 x 改成屋齡", LON, LAT)
    assert refused["status"] == "clarify" and refused["chart"] == {"kind": "none"}
    assert "折線圖的 x 必須是 time" in refused["answer"] and "上一張圖維持不變" in refused["answer"]
    assert refused["query"] == first["query"] and refused["changed"] == []
    assert refused["turn"] == first["turn"] + 1 and refused["scopes"] is None
    assert section(refused, "Generated SQL")["sql"] == []
    assert nodes(refused) == ["interpret", "merge", "create_chart", "respond"]
    after = chat.ask(first["thread_id"], "改兩年", LON, LAT)
    assert after["status"] == "answered" and after["query"] == {**first["query"], "months": 24}


def test_regional_comparison_without_complete_years_is_refused():
    county = {"kind": "scatter", "x": "price_wan_ping", "y": "rent_per_ping", "scope": "county"}
    chat, _ = talk(patch(analysis="chart", chart=county))
    reply = chat.ask(None, "比較縣市單價與租金", LON, LAT)
    assert reply["status"] == "clarify" and reply["chart"] == {"kind": "none"}
    assert "完整年份不足" in reply["answer"]


def test_regional_comparison_is_resale_only():
    county = {"kind": "scatter", "x": "price_wan_ping", "y": "rent_per_ping", "scope": "county"}
    chat, _ = talk(patch(analysis="chart", kind="rent", chart=county))
    reply = chat.ask(None, "租金的縣市比較", LON, LAT)
    assert reply["status"] == "clarify" and "只支援成屋" in reply["answer"]


def test_forecast_chart_is_refused_as_unsupported():
    chat, _ = talk(patch(intent="unsupported", reason="forecast"))
    reply = chat.ask(None, "畫未來三年的預測單價", LON, LAT)
    assert reply["status"] == "unsupported" and reply["chart"] == {"kind": "none"}
    assert "不預測未來價格" in reply["answer"]


def test_chart_evidence_keeps_scope_and_logs_revision_privately(caplog):
    caplog.set_level("INFO", logger="uvicorn.error")
    chat, _ = talk(patch(analysis="chart", chart=LINE, months=60))
    reply = chat.ask(None, "畫年度單價走勢", LON, LAT)
    log = next(record.getMessage() for record in caplog.records if "chart_revision=" in record.getMessage())
    assert re.search(r"turn=1 chart=line scope=district chart_revision=[0-9a-f]{12}$", log)
    assert not any(value in log for value in ("畫年度單價走勢", reply["thread_id"], str(LON), str(LAT)))
    assert "revision" not in reply["chart"] and "圖表版本" not in reply["answer"]
    scope = {item["label"]: item["value"] for item in section(reply, "Spatial Scope")["items"]}
    assert scope["圖表範圍"] == reply["chart"]["scope_label"] and "圖釘" not in scope
    assert scope["半徑"] == "不適用（範圍不是圖釘周圍）"
    freshness = {item["label"]: item["value"] for item in section(reply, "Data Freshness")["items"]}
    assert "圖表版本" not in freshness
    assert any(entry["name"] == "time" for entry in section(reply, "Generated SQL")["sql"])


def test_chart_fields_match_the_tool_request():
    assert set(ChartPatch.model_fields) == set(ChartRequest.model_fields)
    assert "chart" in DEFAULT_QUERY and "chart" in Patch.model_fields


def test_chart_problem_drops_the_pydantic_wrapper():
    with pytest.raises(ValueError) as caught:
        ChartRequest.model_validate({"kind": "line", "x": "time", "y": "foo"})  # unknown field in a formula
    text = chart_problem(caught.value)
    assert text.startswith("公式不能使用「foo」") and "Value error" not in text


def test_partial_chart_patch_leaves_other_fields_unset():
    assert ChartPatch(x="time").model_dump(exclude_none=True) == {"x": "time"}


def test_line_to_histogram_drops_inherited_value_axis_and_grain():
    old = {"kind": "line", "x": "time", "y": "price_wan_ping", "scope": "district", "grain": "year", "color": "county"}
    assert merge_chart(old, {"kind": "hist", "x": "total_wan"}) == {"kind": "hist", "x": "total_wan", "scope": "district"}


def test_line_to_bars_on_building_type_keeps_y_and_drops_grain():
    old = {"kind": "line", "x": "time", "y": "price_wan_ping", "scope": "district", "grain": "year"}
    assert merge_chart(old, {"kind": "bars", "x": "building_type"}) == \
        {"kind": "bars", "x": "building_type", "y": "price_wan_ping", "scope": "district"}


def test_count_stat_drops_inherited_y_but_keeps_a_named_one():
    old = {"kind": "bars", "x": "town", "y": "price_wan_ping", "scope": "district"}
    assert merge_chart(old, {"stat": "count"}) == {"kind": "bars", "x": "town", "scope": "district", "stat": "count"}
    assert merge_chart(old, {"stat": "count", "y": "total_wan"})["y"] == "total_wan"


def test_user_named_invalid_field_is_kept_for_refusal():
    old = {"kind": "line", "x": "time", "y": "price_wan_ping", "scope": "district", "grain": "year"}
    assert merge_chart(old, {"x": "age_years"})["x"] == "age_years"


def test_leaving_the_chart_analysis_clears_the_saved_chart():
    chart_query = {**DEFAULT_QUERY, "analysis": "chart", "chart": {"kind": "line", "x": "time", "y": "price_wan_ping"}}
    current, changed = merge(chart_query, patch(analysis="summary"))
    assert current["chart"] is None and "chart" in changed


def test_switching_chart_kind_drops_only_inherited_fields_the_new_kind_cannot_use():
    line = {"kind": "line", "x": "time", "y": "price_wan_ping", "scope": "nearby", "grain": "year", "stat": "mean", "color": "scope"}
    assert merge_chart(line, {"kind": "scatter", "x": "age_years", "y": "price_wan_ping"}) == \
        {"kind": "scatter", "x": "age_years", "y": "price_wan_ping", "scope": "nearby"}
    hist = {"kind": "hist", "x": "total_wan", "scope": "nearby", "bin_width": 500, "percent": True}
    assert merge_chart(hist, {"kind": "bars", "x": "building_type", "y": "price_wan_ping"}) == \
        {"kind": "bars", "x": "building_type", "y": "price_wan_ping", "scope": "nearby"}


def test_color_none_removes_the_saved_color_and_is_never_passed_on():
    assert ChartPatch(color="none").model_dump(exclude_none=True) == {"color": "none"}
    line = {"kind": "line", "x": "time", "y": "price_wan_ping", "scope": "nearby", "grain": "year", "color": "scope"}
    assert merge_chart(line, {"color": "none"}) == {"kind": "line", "x": "time", "y": "price_wan_ping", "scope": "nearby", "grain": "year"}


def test_leaving_a_regional_scope_drops_its_area_fields_and_scope():
    area = {"kind": "scatter", "x": "price_cagr", "y": "gross_rental_yield", "scope": "county"}
    assert merge_chart(area, {"scope": "district"}) == {"kind": "scatter", "scope": "district"}
    assert merge_chart(area, {"kind": "hist", "x": "total_wan"}) == {"kind": "hist", "x": "total_wan"}
    assert merge_chart(area, {"scope": "nearby", "kind": "scatter", "x": "price_cagr"})["x"] == "price_cagr"  # named: kept


REGIONAL = {**DEFAULT_QUERY, "analysis": "chart",
            "chart": {"kind": "scatter", "x": "price_cagr", "y": "gross_rental_yield", "scope": "county"}}


def chart_result(chart: dict) -> dict:
    scopes = {"nearby": {"label": "圖釘周圍 1 公里", "n": 9, "flag": None, "median": None},
              "district": {"label": "臺北市信義區", "n": 7, "flag": None, "median": None}}
    return {"analysis": "chart", "releases": 16, "captured_on": "2026-12-01", "points_checked_at": "2026-12-10",
            "latest_trade_date": "2026-11-30", "window_months": 60, "coverage": None, "missing_age": 0, "excluded": 0,
            "place": {"county": "臺北市", "town": "信義區", "latitude": 25.03, "longitude": 121.56},
            "scopes": scopes, "presale": {"district": {"n": 0}}, "sql": [], "chart": chart}


def evidence_of(query: dict, result: dict) -> dict:
    state = {"current": query, "result": result, "changed": [], "touched": [], "patch": patch(analysis="chart").model_dump()}
    return {section_["title"]: section_ for section_ in evidence(state, [])}


def items_of(sections: dict, title: str) -> dict:
    return {item["label"]: item["value"] for item in sections[title]["items"]}


def test_regional_evidence_has_no_coordinate_source():
    chart = {"kind": "scatter", "scope": "county", "scope_label": "臺北市", "n": 1, "missing": 0, "estimate": True,
             "rows": [{"x": 3.2, "y": 4.1, "n": 1, "color": None}], "x_label": "成交單價中位數（期末年）", "y_label": "年化房價增幅",
             "x_unit": "萬元/坪", "y_unit": "%", "title": "臺北市：成交單價中位數（期末年） 與 年化房價增幅（估計值）",
             "warnings": [], "sql": [], "grain": None, "bin_width": None, "percent": False,
             "window": {"start_year": 2022, "end_year": 2025}, "revision": "rev-1"}
    sections = evidence_of(REGIONAL, chart_result(chart))
    sources = items_of(sections, "Data Sources & Tables")
    assert sources["市場"] == "成屋與整戶租賃" and "座標來源" not in sources
    assert "座標最後更新" not in items_of(sections, "Data Freshness")
    spatial = items_of(sections, "Spatial Scope")
    assert spatial["圖表範圍"] == "臺北市" and "選取圖釘" not in spatial
    filters = {item["label"]: item["origin"] for item in sections["Applied Filters"]["items"]}
    assert filters["有效年度"] == "分析規則"


def test_scope_comparison_names_both_scopes_even_when_asked_for_district():
    chart = {"kind": "bars", "scope": "district", "scope_label": "臺北市信義區", "n": None, "missing": None, "estimate": False,
             "rows": [{"x": "圖釘周圍 1 公里", "y": 10.0, "n": 5, "color": None},
                      {"x": "臺北市信義區（有座標）", "y": 9.0, "n": 4, "color": None}],
             "x_label": "範圍", "y_label": "成交單價中位數", "x_unit": "", "y_unit": "萬元/坪",
             "title": "圖釘周圍 1 公里 與 臺北市信義區（有座標）：各範圍的中位數", "warnings": [], "sql": [],
             "grain": None, "bin_width": None, "percent": False, "stat": "median",
             "window": {"start": "2022-12-13", "end": "2026-12-13", "months": 48}, "revision": "rev-2"}
    query = {**DEFAULT_QUERY, "analysis": "chart", "chart": {"kind": "bars", "x": "scope", "y": "price_wan_ping", "scope": "district"}}
    result = chart_result(chart)
    assert "圖釘周圍 1 公里 與 臺北市信義區（有座標）" in chart_answer(result, query)
    spatial = items_of(evidence_of(query, result), "Spatial Scope")
    assert spatial["圖表範圍"] == "圖釘周圍 1 公里 與 臺北市信義區（有座標）" and spatial["選取圖釘"]


@pytest.mark.parametrize("spec", [
    {"kind": "line", "x": "time", "y": "price_wan_ping"},
    {"kind": "bars", "x": "building_type", "stat": "count"},
    {"kind": "hist", "x": "total_wan"},
    {"kind": "scatter", "x": "area_ping", "y": "total_wan"},
])
def test_unspecified_chart_scope_stays_within_pin_even_for_thin_samples(spec):
    chat, _ = talk(patch(analysis="chart", chart=spec, months=12), patch(radius_m=500))
    first = chat.ask(None, "畫圖", LON, LAT)
    second = chat.ask(first["thread_id"], "縮小到五百公尺", LON, LAT)
    for reply, count, radius in [(first, 3, "1 公里"), (second, 2, "500 公尺")]:
        chart = reply["chart"]
        assert chart["scope"] == "nearby" and chart["n"] == count
        assert radius in chart["scope_label"] and radius in reply["answer"]


def test_radius_after_county_comparison_keeps_metrics_and_uses_local_grid(monkeypatch):
    from datetime import date
    from app import analysis_query, chart_regions
    from test_analysis_query import PLACE, X, Y, book, deal, points

    rows, located = [], []
    for distance in (10, 750):
        for year, price, market in [(2023, 100, "resale"), (2025, 121, "resale"), (2025, 0.1, "rent")]:
            for _ in range(20):
                i = len(rows) + 1
                rows.append(deal(i, "大安區", "highrise", date(year, 2, 1), 30 * price, price, market=market))
                located.append(("r1", str(i), X + distance, Y))
    data = book(rows, ())
    monkeypatch.setattr(analysis_query, "locate_pin", lambda *_: PLACE)
    monkeypatch.setattr(analysis_query, "read_points", lambda *_: (points(located), None))
    monkeypatch.setattr(analysis_query.LiveAnalysis, "_book", lambda *_: data)
    monkeypatch.setattr(chart_regions, "complete_years", lambda *_: (2023, 2025))
    live = analysis_query.LiveAnalysis([], [], "unused", None)
    spec = {**REGIONAL["chart"], "color": "county"}
    chat, _ = talk(patch(analysis="chart", chart=spec), patch(radius_m=1000), patch(radius_m=500), query=live)
    district = chat.ask(None, "本縣市各區分色", LON, LAT)
    assert district["chart"]["n"] == 1 and district["chart"]["scope"] == "county"
    nearby = chat.ask(district["thread_id"], "改看一公里", LON, LAT)
    assert nearby["chart"]["n"] == 2 and "方格" in nearby["answer"]
    assert "color" not in nearby["query"]["chart"]
    assert all(r["x"] == pytest.approx(10) and r["y"] == pytest.approx(120 / 121) for r in nearby["chart"]["rows"])
    assert section(nearby, "Generated SQL")["sql"][0]["name"] == "grid_deals"
    sections = {s["title"]: s for s in nearby["evidence"]}
    sources = items_of(sections, "Data Sources & Tables")
    assert sources["市場"] == "成屋與整戶租賃" and sources["座標來源"] == "MOA 門牌定位"
    assert items_of(sections, "Spatial Scope")["半徑"] == "1 公里"
    smaller = chat.ask(nearby["thread_id"], "再縮小到五百公尺", LON, LAT)
    assert smaller["chart"]["n"] == 1 and smaller["chart"]["rows"][0]["selected"]
