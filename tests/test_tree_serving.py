"""Acceptance tests for serving the tree model: the estimate, what the answer claims, and when it abstains."""
import json
import math

import pytest

from app.analysis_query import analyze
from scripts.tree_model import fit, predict_log
from test_analysis_chat import LAT, LON, patch, section, talk
from test_analysis_query import PLACE, TODAY, X, Y, book, points, query
from test_hedonic_model import DEALS, MODEL as RIDGE, WANTED
from test_tree_model import homes, target

HOMES = homes(6000, price=lambda log_price, x, presale: log_price + (0.0 if x is None else (x - 302_500) / 10_000))
MODEL = json.loads(json.dumps({
    "kind": "tree_hgb", "status": "experimental", "version": "fedcba654321", "as_of": "2026-12-10",
    "model": fit(HOMES, coords=True), "half_width_log": {"default": math.log(1.25), "counties": {}},
    "metrics": {"mae": 6.29, "ridge_mae": 8.33, "n_test": 2636, "coverage": 0.763, "counties": {"臺北市": 13.82}},
    "effects": RIDGE["effects"]}))


def run(model=MODEL, place=PLACE, **changes):
    return analyze(book(DEALS, ()), points([]), query(**{**WANTED, **changes}), place, TODAY, model)


def expected(place=PLACE):
    row = target(area_ping=25.0, age_years=20.0, rooms=2, trade_date=TODAY, x=place["x"], y=place["y"])
    return float(predict_log(MODEL["model"], row)[0])


def test_the_estimate_comes_from_the_tree_at_the_pin():
    result = run()
    log_price = expected()
    assert result["estimate"] == {
        "price": round(math.exp(log_price), 1), "low": round(math.exp(log_price) / 1.25, 1),
        "high": round(math.exp(log_price) * 1.25, 1), "total": round(math.exp(log_price) * 25, 1),
        "total_low": round(math.exp(log_price) / 1.25 * 25, 1), "total_high": round(math.exp(log_price) * 1.25 * 25, 1),
        "level": 0.8}
    west = run(place={**PLACE, "x": X - 3000})
    assert west["estimate"]["price"] < result["estimate"]["price"] * 0.9          # same district, cheaper spot
    assert result["comparables"] == {"n": 5, "p25": 45.0, "median": 50.0, "p75": 55.0}
    json.dumps(result, allow_nan=False)


def test_a_county_with_its_own_interval_width_uses_it():
    wide = run({**MODEL, "half_width_log": {"default": math.log(1.25), "counties": {"臺北市": math.log(1.5)}}})["estimate"]
    assert wide["high"] == round(math.exp(expected()) * 1.5, 1) and wide["low"] == round(math.exp(expected()) / 1.5, 1)


def test_the_error_shown_is_the_countys_own_when_there_is_one():
    assert run()["model_metrics"]["mae"] == 13.82
    assert run({**MODEL, "metrics": {**MODEL["metrics"], "counties": {}}})["model_metrics"]["mae"] == 6.29
    assert MODEL["metrics"]["mae"] == 6.29                                        # the loaded model is not changed
    assert run()["model_version"] == "樹模型 fedcba654321（2026-12-10）"


def test_the_effect_chart_says_it_is_a_regression():
    assert run()["chart"]["title"] == "各變數對單價的影響（全臺回歸，其他條件相同）"
    assert [g["label"] for g in run()["chart"]["groups"]] == ["屋齡多 1 年", "坪數多 10%"]
    assert run(RIDGE)["chart"]["title"] == "各變數對單價的影響（其他條件相同）"


@pytest.mark.parametrize("change", [{"town": "烏來區"}, {"county": "新北市"}])
def test_a_place_the_model_has_never_seen_gets_comparables_only(change):
    result = run(place={**PLACE, **change})
    assert result["estimate"] is None and result["model_version"] is None and result["chart"] == {"kind": "none"}


def answer(model, **changes):
    def run_query(q, longitude, latitude, today):
        place = {"county": "臺北市", "town": "信義區", "longitude": longitude, "latitude": latitude, "x": X, "y": Y,
                 "radius_m": q["radius_m"]}
        return {**analyze(book(DEALS, ()), points([]), q, PLACE, today, model), "releases": 1, "captured_on": None,
                "points_checked_at": None, "place": place}

    chat, _ = talk(patch(**{**WANTED, **changes}), query=run_query)
    return chat.ask(None, "？", LON, LAT)


def test_the_answer_says_what_the_tree_knows():
    reply = answer(MODEL)
    for fragment in ("實驗性", "已納入圖釘位置，未納入樓層和屋況。", "13.8 萬元/坪", "非正式鑑價", "不含車位"):
        assert fragment in reply["answer"], fragment
    assert "平均水準" not in reply["answer"] and "偏窄" not in reply["answer"]
    assert section(reply, "Model Version")["items"][1]["value"] == "樹模型 fedcba654321（2026-12-10）"


def test_a_thinly_tested_county_is_told_so():
    thin = answer({**MODEL, "metrics": {**MODEL["metrics"], "counties": {}}})["answer"]
    assert "這個縣市的回測樣本不足 100 筆，區間可能偏窄。" in thin and "6.3 萬元/坪" in thin


def test_the_ridge_answer_is_unchanged():
    text = answer(RIDGE)["answer"]
    assert "這是臺北市信義區的平均水準，未納入路段、樓層和屋況。" in text and "圖釘位置" not in text and "偏窄" not in text
