"""Acceptance tests for the evaluation protocol in scripts.tree_model: what each model may see, and when it may replace Ridge."""
import hashlib
import json
import math
from datetime import date, timedelta

import numpy as np
import polars as pl
import pytest

from scripts import tree_model
from scripts.hedonic_model import load_hedonic, save
from scripts.tree_model import (ARMS, CHOSEN, CONFIRM, SELECT, VERIFY, block_folds, choose, compare, evaluate,
                                evaluation_frame, fit, gate, half_widths, main, paired_interval, publish, release_days,
                                split, verdict, verify)
from test_analysis_query import TODAY, book, deal, points

ORIGIN, END = CONFIRM


def test_the_protocol_is_the_approved_one():
    assert SELECT == ((date(2025, 1, 1), date(2025, 7, 1)), (date(2025, 7, 1), date(2025, 12, 29)))
    assert CONFIRM == (date(2026, 1, 1), date(2026, 6, 10))          # later trades had been looked at before
    assert ARMS == {"tree": (False, False), "tree_presale": (False, True), "tree_coords": (True, False),
                    "tree_presale_coords": (True, True)}             # arm -> (coords, presale)


def archive(folder, payload):
    folder.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(payload).hexdigest()
    path = folder / f"sha256-{digest}.zip"
    path.write_bytes(payload)
    path.with_suffix(".json").write_text(json.dumps({"downloaded_at_utc": "2026-11-24T20:00:00+00:00"}))
    return path


def test_a_season_is_public_on_its_last_day_and_the_newest_package_when_downloaded(tmp_path):
    paths = [archive(tmp_path / f"season={name}", name.encode()) for name in ("114S1", "114S2", "114S3", "114S4")]
    latest = archive(tmp_path / "sales", b"latest")
    days = release_days([*paths, latest])
    assert [days[p.stem] for p in paths] == [date(2025, 3, 31), date(2025, 6, 30), date(2025, 9, 30), date(2025, 12, 31)]
    assert days[latest.stem] == date(2026, 11, 25)                   # 04:00 the next day in Taipei


def test_a_deal_is_known_after_ninety_days_and_not_before_it_was_first_published():
    deals = [deal(1, "信義區", "highrise", date(2025, 2, 1), 1000, 50),
             deal(2, "信義區", "highrise", date(2022, 3, 1), 1000, 60, None, True),
             deal(3, "信義區", "highrise", date(2025, 2, 1), 1000, 70)]
    data = book(deals, ((1, "r2", "9"), (2, "r2", "8")))
    data = type(data)(deals=data.deals, members=data.members.filter(~((pl.col("deal_id") == 2) & (pl.col("release") == "r1"))),
                      releases=2, captured_on=None)
    frame = evaluation_frame(data, points([("r2", "9", 1.0, 2.0)]), {"r1": date(2025, 3, 31), "r2": date(2025, 6, 30)})
    rows = {row["deal_id"]: row for row in frame.iter_rows(named=True)}
    assert len(rows) == frame.height == 3
    assert rows[1]["available_on"] == date(2025, 5, 2)               # trade + 90 days; r1 is the first release
    assert rows[2]["available_on"] == date(2025, 6, 30)              # presale: public only once handed over
    assert (rows[1]["x"], rows[1]["y"]) == (1.0, 2.0) and rows[3]["x"] is None


def rows_for_split():
    cut = ORIGIN - timedelta(days=91)
    cases = [  # available_on, trade_date, age, presale
        (cut, date(2025, 1, 1), 5.0, False), (cut, date(2025, 1, 1), None, False), (cut, date(2022, 1, 1), None, True),
        (cut + timedelta(days=1), date(2025, 2, 1), 5.0, False), (ORIGIN, date(2025, 2, 1), 5.0, False),
        (ORIGIN, date(2025, 2, 1), None, False), (ORIGIN, date(2022, 2, 1), None, True),
        (ORIGIN + timedelta(days=1), date(2025, 3, 1), 5.0, False),
        (date(2026, 9, 30), ORIGIN, 5.0, False), (date(2026, 9, 30), END, 5.0, False),
        (date(2026, 9, 30), END + timedelta(days=1), 5.0, False), (date(2026, 9, 30), ORIGIN, None, False),
        (date(2026, 9, 30), ORIGIN, None, True)]
    return pl.DataFrame([{"deal_id": i, "available_on": a, "trade_date": t, "age_years": age, "presale": p}
                         for i, (a, t, age, p) in enumerate(cases)])


def test_split_uses_only_what_was_public():
    parts = split(rows_for_split(), ORIGIN, END)
    # Presale and unknown ages may train a model, but calibration and test are existing homes with an age.
    assert [part["deal_id"].to_list() for part in parts] == [[0, 1, 2], [3, 4], [8, 9]]


def synthetic(n=5000, seed=11):
    """The price depends on the place (x) inside one town, which a town-level Ridge cannot see."""
    rng = np.random.default_rng(seed)
    rows = []
    for i in range(n):
        county, town = (("臺北市", "信義區"), ("新北市", "板橋區"), ("臺中市", "西屯區"))[i % 3]
        presale = bool(rng.random() < 0.2)
        trade = date(2022, 7, 1) + timedelta(days=int(rng.integers(0, 1440)))
        age = None if presale else float(rng.uniform(0, 40))
        x, located = 200_000 + 100_000 * (i % 3) + float(rng.uniform(0, 12_000)), rng.random() < 0.7
        log_price = 4 + 0.3 * (i % 3) + (x % 100_000) / 12_000 - 0.01 * (age or 0) + float(rng.normal(0, 0.1))
        rows.append({"deal_id": i, "county": county, "town": town, "building_type": "highrise", "trade_date": trade,
                     "area_ping": float(rng.uniform(15, 60)), "rooms": int(rng.integers(1, 5)), "age_years": age,
                     "price_wan_ping": math.exp(log_price), "presale": presale, "x": x if located else None,
                     "y": 2_700_000 + float(rng.uniform(0, 12_000)) if located else None,
                     "available_on": trade + timedelta(days=700 if presale else 90)})
    return pl.DataFrame(rows, schema_overrides={"x": pl.Float64, "y": pl.Float64, "age_years": pl.Float64})


def test_prices_that_were_not_public_cannot_change_a_model():
    frame = synthetic()
    cut = ORIGIN - timedelta(days=91)
    tampered = frame.with_columns(pl.when(pl.col("available_on") > cut).then(pl.col("price_wan_ping") * 10)
                                  .otherwise("price_wan_ping"))
    before, after = (fit(split(f, ORIGIN, END)[0], coords=True, presale=True) for f in (frame, tampered))
    assert before == after


def test_held_out_blocks_never_share_a_two_kilometre_square_with_training():
    frame = synthetic().filter(pl.col("x").is_not_null())
    test = frame.sample(800, seed=1)
    block = lambda f: set(zip((f["x"] / 2000).floor().to_list(), (f["y"] / 2000).floor().to_list()))
    seen = []
    folds = list(block_folds(frame, test))
    assert len(folds) == 5
    for training, held_out in folds:
        assert held_out.height and not block(training) & block(held_out)
        seen += held_out["deal_id"].to_list()
    assert sorted(seen) == sorted(test["deal_id"].to_list())
    assert [h["deal_id"].to_list() for _t, h in block_folds(frame, test)] == [h["deal_id"].to_list() for _t, h in folds]


def test_interval_widths_fall_back_to_the_whole_island_where_calibration_is_thin():
    residuals = np.concatenate([np.full(100, 0.1), np.full(99, 5.0), np.full(801, -0.3)])
    counties = ["臺東縣"] * 100 + ["南投縣"] * 99 + ["新北市"] * 801
    found = half_widths(residuals, counties)
    assert found["default"] == pytest.approx(0.3)                    # 80% quantile of the absolute residuals
    assert found["counties"] == pytest.approx({"臺東縣": 0.1, "新北市": 0.3})


def test_the_paired_interval_resamples_whole_towns():
    assert paired_interval(np.full(50, -1.0), ["a", "b"] * 25) == pytest.approx((-1.0, -1.0))
    rng = np.random.default_rng(0)
    diff = np.concatenate([np.full(200, -1.0), np.full(200, 0.9)]) + rng.normal(0, 0.1, 400)
    few = paired_interval(diff, ["a"] * 200 + ["b"] * 200)           # two towns that disagree: no conclusion
    many = paired_interval(diff - 0.5, [str(i) for i in range(400)])
    assert few[0] < -0.8 and few[1] > 0.7 and many[1] < 0
    assert few == paired_interval(diff, ["a"] * 200 + ["b"] * 200)


def test_the_arm_with_the_lowest_average_error_is_chosen():
    assert choose({"tree": [5.0, 6.0], "tree_presale": [5.2, 5.6], "tree_coords": [4.0, 9.0]}) == "tree_presale"


PASSING = {"temporal": {"ridge": 8.0, "tree": 7.0, "interval": [-1.2, -0.8]}, "spatial": {"ridge": 8.0, "tree": 7.5},
           "spatiotemporal": {"ridge": 8.5, "tree": 8.4}, "taipei": {"ridge": 11.0, "tree": 10.0}, "coverage": 0.8}


@pytest.mark.parametrize("change", [
    {"temporal": {"ridge": 7.0, "tree": 7.0, "interval": [-1.2, -0.8]}}, {"spatial": {"ridge": 7.0, "tree": 7.5}},
    {"spatiotemporal": {"ridge": 8.4, "tree": 8.4}}, {"temporal": {"ridge": 8.0, "tree": 7.0, "interval": [-1.2, 0.0]}},
    {"taipei": {"ridge": 10.0, "tree": 10.0}}, {"coverage": 0.749}, {"coverage": 0.851}])
def test_one_failed_condition_is_enough_to_keep_ridge(change):
    assert gate(PASSING) == []
    assert gate({**PASSING, "coverage": 0.75}) == gate({**PASSING, "coverage": 0.85}) == []
    assert len(gate({**PASSING, **change})) == 1


def test_evaluation_runs_end_to_end_and_explains_itself(monkeypatch):
    monkeypatch.setattr(tree_model, "MIN_TEST", 20)
    result = evaluate(synthetic())
    json.dumps(result, allow_nan=False)
    assert result["chosen"] in ("tree_coords", "tree_presale_coords")          # the place explains most of the price
    assert set(result["selection"]) == set(ARMS) and all(len(v) == 2 for v in result["selection"].values())
    confirm = result["confirm"]
    for protocol in ("temporal", "spatial", "spatiotemporal", "taipei"):
        assert confirm[protocol]["n"] > 0 and confirm[protocol]["tree"] < confirm[protocol]["ridge"], protocol
    assert confirm["temporal"]["all"]["n"] > confirm["temporal"]["n"]          # every row, not only those with a point
    assert {row["county"] for row in confirm["counties"]} == {"臺北市", "新北市", "臺中市"}
    assert result["failures"] == gate(confirm) and result["passed"] == (not result["failures"])


def test_too_few_test_deals_is_an_error_not_a_verdict():
    with pytest.raises(ValueError):
        evaluate(synthetic(300))


def test_the_final_check_uses_the_chosen_arm_on_deals_after_the_confirm_window():
    assert CHOSEN == "tree_coords" and VERIFY == (date(2026, 6, 11), date(2026, 12, 10))
    assert VERIFY[0] > CONFIRM[1]


def test_the_interval_is_calibrated_on_located_deals_only(monkeypatch):
    monkeypatch.setattr(tree_model, "MIN_TEST", 20)
    frame = synthetic()
    noise = pl.Series(np.exp(np.random.default_rng(5).normal(0, 1.0, frame.height)))
    frame = frame.with_columns(pl.when(pl.col("x").is_null()).then(pl.col("price_wan_ping") * noise)
                               .otherwise("price_wan_ping"))     # deals without a point are ten times noisier
    assert 0.6 < compare(frame, "tree_coords", *CONFIRM)["coverage"] < 0.95        # all rows would give almost 1


def test_the_verdict_needs_a_lower_error_and_an_honest_interval():
    assert verdict(8.0, 7.0, 0.8) == verdict(8.0, 7.0, 0.75) == verdict(8.0, 7.0, 0.85) == []
    for bad in ((7.0, 7.0, 0.8), (8.0, 7.0, 0.749), (8.0, 7.0, 0.851)):
        assert len(verdict(*bad)) == 1, bad
    assert len(verdict(7.0, 8.0, 0.9)) == 2


def test_verify_compares_only_the_chosen_arm_with_ridge(monkeypatch):
    monkeypatch.setattr(tree_model, "MIN_TEST", 20)
    monkeypatch.setattr(tree_model, "VERIFY", CONFIRM)               # the synthetic deals end in June 2026
    result = verify(synthetic())
    json.dumps(result, allow_nan=False)
    assert result["temporal"]["n"] > 20 and result["taipei"]["n"] > 0 and result["counties"]
    assert result["failures"] == verdict(result["temporal"]["ridge"], result["temporal"]["tree"], result["coverage"])
    assert result["passed"] == (not result["failures"])
    with pytest.raises(ValueError):
        verify(synthetic(300).filter(pl.col("deal_id") < 0))


VERIFIED = {"temporal": {"n": 900, "ridge": 8.0, "tree": 6.5}, "coverage": 0.8, "failures": [], "passed": True,
            "counties": [{"county": "臺北市", "n": 500, "ridge": 16.0, "tree": 11.0, "coverage": 0.8, "thin": False},
                         {"county": "臺東縣", "n": 9, "ridge": 4.0, "tree": 3.0, "coverage": 0.7, "thin": True}]}


def test_a_published_model_is_complete_verified_and_point_in_time(tmp_path):
    as_of, frame = date(2026, 6, 10), synthetic()
    payload = publish(frame, VERIFIED, as_of)
    assert (payload["kind"], payload["status"], payload["as_of"], payload["schema_version"]) == (
        "tree_hgb", "experimental", "2026-06-10", 1)
    assert payload["model"] == fit(frame.filter(pl.col("available_on") <= as_of), coords=True)
    assert payload["metrics"] == {"mae": 6.5, "ridge_mae": 8.0, "n_test": 900, "coverage": 0.8,
                                  "counties": {"臺北市": 11.0}}          # a thin county has no figure of its own
    assert set(payload["half_width_log"]) == {"default", "counties"} and 0 < payload["half_width_log"]["default"] < 0.5
    assert payload["effects"][0]["name"] == "屋齡多 1 年" and payload["effects"][0]["pct"] < 0

    unseen = frame.with_columns(pl.when(pl.col("available_on") > as_of).then(pl.col("price_wan_ping") * 3)
                                .otherwise("price_wan_ping"))
    assert publish(unseen, VERIFIED, as_of) == payload

    path = tmp_path / "tree.json"
    save(payload, path)
    assert load_hedonic(path) == payload
    (tmp_path / "tampered.json").write_text(json.dumps({**payload, "half_width_log": {"default": 9.0, "counties": {}}}))
    assert load_hedonic(tmp_path / "tampered.json") is None


def test_a_failed_check_cannot_be_published(tmp_path):
    with pytest.raises(ValueError):
        publish(synthetic(), {**VERIFIED, "passed": False, "failures": ["x"]}, date(2026, 6, 10))
    failed, existing = tmp_path / "failed.json", tmp_path / "existing.json"
    failed.write_text(json.dumps({**VERIFIED, "passed": False}))
    existing.write_text("{}")
    assert main(["publish", "--verification", str(failed), "--output", str(tmp_path / "new.json")]) == 1
    assert main(["verify", "--output", str(existing)]) == main(
        ["publish", "--verification", str(failed), "--output", str(existing)]) == 1
    assert not (tmp_path / "new.json").exists() and existing.read_text() == "{}"
