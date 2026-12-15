"""Offline regressions for the opt-in P0b Qwen path."""
import json
from unittest.mock import Mock

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel

from app import qwen
from app.analysis_chat import DEFAULT_QUERY, Conversation, merge
from app.p0a import ChatFailure
from test_analysis_chat import LAT, LON, ORIGIN, TODAY, client, patch, run_query, section


def scripted(monkeypatch, **fields):
    classify = Mock(return_value=patch(**fields))
    monkeypatch.setattr(qwen, "qwen_classify", classify)
    return classify


def test_move_pin_cannot_change_conditions(monkeypatch):
    query = {**DEFAULT_QUERY, "analysis": "summary", "months": 12, "building_types": ["highrise"]}
    scripted(monkeypatch, analysis="trend", months=60, kind="rent", radius_m=500, building_types=["apartment"],
             area_ping=20, age_years=10, rooms=2, budget_wan=900)
    proposed = qwen.interpret_local("那這裡呢？", query)
    assert merge(query, proposed) == (query, [])


def test_period_is_independent_of_age_and_chart_grain(monkeypatch):
    scripted(monkeypatch, analysis="chart", chart={"kind": "line", "x": "time", "grain": "year"}, months=60)
    annual = qwen.interpret_local("畫一年半以來每年的單價走勢", None)
    assert annual.months == 18 and annual.chart.grain == "year"
    rolling = qwen.interpret_local("近三年房價趨勢圖", None)
    assert rolling.months == 36 and rolling.chart.grain is None
    assert qwen.period("這個行政區的年度單價走勢", 60) is None
    assert qwen.period("屋齡改成五年", 60) is None
    assert qwen.period("改成 2017 萬", 60) is None
    with pytest.raises(ChatFailure):
        qwen.period("近100個月", 60)


def test_radius_must_match_explicit_distance(monkeypatch):
    scripted(monkeypatch, analysis="summary", radius_m=1000)
    assert qwen.interpret_local("半公里內的行情", None).radius_m == 500
    assert qwen.interpret_local("0.5 km", None).radius_m == 500
    assert qwen.radius("一千公尺") == 1000
    with pytest.raises(ChatFailure):
        qwen.interpret_local("改成八百公尺", None)


def test_unrestricted_building_types_come_from_the_question(monkeypatch):
    query = {**DEFAULT_QUERY, "analysis": "total_hist", "building_types": ["highrise"], "radius_m": 500}
    scripted(monkeypatch, radius_m=1000)  # the model dropped "屋型不限"
    updated, changed = merge(query, qwen.interpret_local("改回 1 公里，屋型不限", query))
    assert updated == {**query, "radius_m": 1000, "building_types": DEFAULT_QUERY["building_types"]}


def test_district_and_building_comparisons_use_different_tools(monkeypatch):
    scripted(monkeypatch, analysis="by_type")
    assert qwen.interpret_local("圖釘和本區的價差", None).analysis == "vs_district"
    assert qwen.interpret_local("本區附近公寓和大樓的價差", None).analysis == "by_type"


def test_chart_edits_keep_unmentioned_query_and_axes(monkeypatch):
    spec = {"kind": "line", "x": "time", "y": "price_wan_ping", "scope": "district", "grain": "year"}
    query = {**DEFAULT_QUERY, "analysis": "chart", "chart": spec, "months": 12}
    classify = scripted(monkeypatch, analysis="chart", months=36, radius_m=500,
                        chart={"kind": "bars", "x": "building_type", "y": "rooms", "scope": "nearby"})
    updated, changed = merge(query, qwen.interpret_local("改成長條圖", query))
    assert classify.call_args.args[2] is qwen.ChartTurn
    assert changed == ["chart"] and updated["chart"] == {**spec, "kind": "bars"}
    updated, _ = merge(updated, qwen.interpret_local("x 軸改成屋型", updated))
    assert updated["chart"] == {"kind": "bars", "x": "building_type", "y": "price_wan_ping", "scope": "district"}


@pytest.mark.parametrize(("question", "market"), [
    ("估算這間預售華廈的合理價", "presale"), ("改回成屋", "resale"), ("同一間要出租呢？", "rent"),
    ("畫歷年已申報住宅租約走勢", "rent_reported"),
])
def test_market_comes_from_the_question(monkeypatch, question, market):
    scripted(monkeypatch, kind="rent" if market == "resale" else "resale")
    assert qwen.interpret_local(question, None).kind == market


def test_regional_yield_paired_with_resale(monkeypatch):
    scripted(monkeypatch, kind="rent", analysis="chart",
             chart={"kind": "scatter", "x": "price_cagr", "y": "gross_rental_yield"})
    assert qwen.interpret_local("畫附近年化漲幅與毛租金報酬率散點圖", None).kind == "resale"


def test_refusal_cannot_become_a_market_change(monkeypatch):
    scripted(monkeypatch, intent="unsupported", reason="other_place", kind="rent", analysis="estimate")
    answer = qwen.interpret_local("別的城市租金如何？", DEFAULT_QUERY)
    assert answer.intent == "unsupported" and answer.reason == "other_place" and answer.kind is None


def test_conflict_never_overwrites_a_saved_query(monkeypatch):
    classify = scripted(monkeypatch, analysis="summary", months=12)
    chat = Conversation(qwen.interpret_local, run_query, lambda: TODAY, model=qwen.MODEL)
    first = chat.ask(None, "最近一年房價", LON, LAT)
    with pytest.raises(ChatFailure) as error:
        chat.ask(first["thread_id"], "改成預售和成屋", LON, LAT)
    assert error.value.status == 422
    classify.return_value = patch(months=36, kind="rent", analysis="estimate")
    after = chat.ask(first["thread_id"], "近三年", LON, LAT)
    assert after["query"] == {**first["query"], "months": 36} and after["turn"] == 2


def test_local_ask_uses_correct_model_and_disclosure(tmp_path, monkeypatch):
    classify = scripted(monkeypatch, analysis="vs_district")
    chat = Conversation(qwen.interpret_local, run_query, lambda: TODAY, model=qwen.MODEL)
    with client(tmp_path, chat) as browser:
        page = browser.get("/").text
        assert "本機 Qwen" in page and "OpenAI" not in page
        data = browser.post("/api/ask", headers=ORIGIN, json={
            "question": "這附近比所在行政區貴多少？", "longitude": LON, "latitude": LAT,
        }).json()
    assert classify.call_args.args[2] is qwen.QueryTurn
    assert data["status"] == "answered" and data["query"]["analysis"] == "vs_district"
    assert section(data, "Model Version")["items"][0]["value"] == qwen.MODEL


def local_replies(monkeypatch, *replies):
    """The local model answers each request with the next reply; returns the user text each request carried."""
    seen = []

    def answer(messages, info):
        seen.append([part.content for message in messages for part in message.parts
                     if isinstance(part, UserPromptPart)])
        fields = replies[min(len(seen), len(replies)) - 1]
        body = {**dict.fromkeys(qwen.QueryTurn.model_fields), "intent": "query", **fields}
        return ModelResponse(parts=[TextPart(json.dumps(body))])

    monkeypatch.setattr(qwen, "qwen_model", lambda: FunctionModel(answer))
    return seen


def test_conflict_retries_once_then_guards_still_apply(monkeypatch):
    query = {**DEFAULT_QUERY, "analysis": "summary", "months": 12}
    seen = local_replies(monkeypatch, {"radius_m": 500}, {"radius_m": 500})  # a pin move must not shrink the radius
    updated, changed = merge(query, qwen.interpret_local("那這裡呢？", query))
    assert len(seen) == 2 and any("radius_m 應為 null" in text for text in seen[1])
    assert updated == query and changed == []


def test_agreeing_replies_and_unanswerable_questions_are_not_retried(monkeypatch):
    seen = local_replies(monkeypatch, {"analysis": "summary", "months": 12})
    assert qwen.interpret_local("最近一年房價", None).months == 12 and len(seen) == 1
    seen = local_replies(monkeypatch, {"analysis": "summary", "radius_m": 1000})
    with pytest.raises(ChatFailure) as error:
        qwen.interpret_local("改成八百公尺", None)
    assert error.value.status == 422 and len(seen) == 1


def test_invalid_local_replies_name_the_local_model(monkeypatch):
    monkeypatch.setattr(qwen, "qwen_model", lambda: FunctionModel(
        lambda messages, info: ModelResponse(parts=[TextPart('{"intent": "query"}')])))
    with pytest.raises(ChatFailure) as error:
        qwen.interpret_local("附近房價", None)
    assert error.value.status == 502 and str(error.value).startswith("本機 Qwen")
