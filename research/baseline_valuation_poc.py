"""Leakage-conscious comparable-sales baseline for the housing valuation POC.

Run from the project root:
    .venv/bin/python research/baseline_valuation_poc.py

This is an empirical quantile baseline, not a trained ML model. It uses only
main.parquet fields and does not read addresses, parcel geometry, or detail
Parquets. Historical public-availability dates are unknown, so the 3-month
cutoff is an explicit approximation, not a faithful live replay.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import polars as pl

ROOT = Path(__file__).resolve().parents[1]
DATA_ROOT = ROOT / "data/parquet/moi_lvr/sales_history"
START_DATE = date(2023, 1, 1)
END_DATE_EXCLUSIVE = date(2026, 9, 1)
TEST_MONTH_COUNT = 6
PUBLICATION_LAG_MONTHS = 3
RECENT_WINDOW_MONTHS = 12
MIN_COMPARABLES = 20
PING_PER_SQM = 3.305785

REQUIRED_COLUMNS = [
    "交易年月日",
    "source_area_description",
    "鄉鎮市區",
    "交易標的",
    "主要用途",
    "建物型態",
    "單價元平方公尺",
    "建物移轉總面積平方公尺",
    "建築完成年月",
    "建物現況格局-房",
    "source_season",
]

# First fallback chain: administrative/time baseline without property matching.
ADMIN_TIERS = [
    ("district", ["county", "township"]),
    ("county", ["county"]),
    ("national", []),
]

# Comparable-sales chain adds building area, age, and bedroom-count buckets.
PROPERTY_TIERS = [
    ("district_area_age_rooms", ["county", "township", "area_band", "age_band", "bedroom_band"]),
    ("district_area_rooms", ["county", "township", "area_band", "bedroom_band"]),
    ("district_area", ["county", "township", "area_band"]),
    ("district", ["county", "township"]),
    ("county_area_age_rooms", ["county", "area_band", "age_band", "bedroom_band"]),
    ("county_area_rooms", ["county", "area_band", "bedroom_band"]),
    ("county_area", ["county", "area_band"]),
    ("county", ["county"]),
    ("national_area_rooms", ["area_band", "bedroom_band"]),
    ("national_area", ["area_band"]),
    ("national", []),
]


def shift_month(value: date, months: int) -> date:
    """Shift a month-start date by a whole number of calendar months."""
    month_index = value.year * 12 + value.month - 1 + months
    return date(month_index // 12, month_index % 12 + 1, 1)


def roc_date_expr(column: str) -> pl.Expr:
    """Parse 7-digit ROC YYYYMMDD text; leave other forms unparsed."""
    text = pl.col(column).str.strip_chars()
    year = (text.str.slice(0, 3).cast(pl.Int32, strict=False) + 1911).cast(pl.String).str.pad_start(4, "0")
    ymd = pl.concat_str([year, text.str.slice(3, 2), text.str.slice(5, 2)])
    return (
        pl.when(text.str.len_chars() == 7)
        .then(ymd.str.strptime(pl.Date, format="%Y%m%d", strict=False))
        .otherwise(None)
    )


def prepare_data() -> tuple[pl.DataFrame, int]:
    files = sorted(DATA_ROOT.glob("season=*/sha256-*/main.parquet"))
    if not files:
        raise FileNotFoundError(f"No historical main.parquet files found under {DATA_ROOT}")

    scans: list[pl.LazyFrame] = []
    for path in files:
        available = pl.scan_parquet(str(path)).collect_schema().names()
        missing = sorted(set(REQUIRED_COLUMNS[:-1]) - set(available))
        if missing:
            raise ValueError(f"{path} is missing required columns: {missing}")
        scans.append(
            pl.scan_parquet(str(path))
            .select(REQUIRED_COLUMNS[:-1])
            .with_columns(pl.lit(path.parent.parent.name).alias("source_season"))
        )

    raw = pl.concat(scans, how="vertical").with_columns(
        roc_date_expr("交易年月日").alias("trade_date"),
        pl.col("單價元平方公尺").cast(pl.Float64, strict=False).alias("unit_price"),
        pl.col("建物移轉總面積平方公尺").cast(pl.Float64, strict=False).alias("area_sqm"),
        pl.col("建物現況格局-房").cast(pl.Int32, strict=False).alias("bedrooms"),
    )

    cohort = raw.filter(
        (pl.col("交易標的") == "房地(土地+建物)")
        & (pl.col("主要用途") == "住家用")
        & (pl.col("建物型態") == "住宅大樓(11層含以上有電梯)")
        & pl.col("unit_price").is_finite()
        & (pl.col("unit_price") > 0)
        & pl.col("area_sqm").is_finite()
        & (pl.col("area_sqm") > 0)
    )
    unparsed_dates = cohort.filter(pl.col("trade_date").is_null()).select(pl.len()).collect().item()
    data = (
        cohort.filter(
            pl.col("trade_date").is_between(START_DATE, END_DATE_EXCLUSIVE, closed="left")
        )
        .collect()
        .with_columns(
            pl.col("source_area_description")
            .str.extract(r"^(.+?(?:縣|市))", 1)
            .alias("county"),
            pl.col("鄉鎮市區").alias("township"),
            (pl.col("area_sqm") / 20).floor().cast(pl.Int32).alias("area_band"),
            pl.when(pl.col("bedrooms").is_null() | (pl.col("bedrooms") < 0))
            .then(pl.lit("unknown"))
            .when(pl.col("bedrooms") >= 4)
            .then(pl.lit("4+"))
            .otherwise(pl.col("bedrooms").cast(pl.String))
            .alias("bedroom_band"),
        )
        .with_columns(
            pl.col("建築完成年月").str.strip_chars().alias("completion_text"),
        )
        .with_columns(
            (pl.col("completion_text").str.slice(0, 3).cast(pl.Int32, strict=False) + 1911)
            .alias("completion_year"),
            pl.col("completion_text").str.slice(3, 2).cast(pl.Int32, strict=False)
            .alias("completion_month"),
        )
        .with_columns(
            (
                pl.col("trade_date").dt.year()
                - pl.col("completion_year")
                - (pl.col("trade_date").dt.month() < pl.col("completion_month")).cast(pl.Int32)
            ).alias("age_years_raw")
        )
        .with_columns(
            pl.when(
                (pl.col("completion_text").str.len_chars() == 7)
                & pl.col("completion_month").is_between(1, 12)
                & pl.col("age_years_raw").is_between(0, 150)
            )
            .then((pl.col("age_years_raw") / 10).floor().cast(pl.Int32))
            .otherwise(-1)
            .alias("age_band")
        )
        .with_columns(
            pl.col("trade_date").dt.truncate("1mo").alias("trade_month")
        )
    )
    if data.filter(pl.col("county").is_null() | pl.col("鄉鎮市區").is_null()).height:
        raise ValueError("Some cohort rows could not be assigned an administrative-area key")
    return data, int(unparsed_dates)


def quantile_stats(train: pl.DataFrame, keys: list[str], suffix: str) -> pl.DataFrame:
    aggregations = [
        pl.len().alias(f"n_{suffix}"),
        pl.col("unit_price").quantile(0.1, interpolation="linear").alias(f"p10_{suffix}"),
        pl.col("unit_price").median().alias(f"p50_{suffix}"),
        pl.col("unit_price").quantile(0.9, interpolation="linear").alias(f"p90_{suffix}"),
    ]
    if keys:
        return train.group_by(keys).agg(aggregations)
    return train.select(aggregations)


def predict_month(
    test: pl.DataFrame,
    train: pl.DataFrame,
    tiers: list[tuple[str, list[str]]],
    model_name: str,
) -> pl.DataFrame:
    month_start = test.get_column("trade_month")[0]
    information_cutoff = shift_month(month_start, -PUBLICATION_LAG_MONTHS)
    recent_start = shift_month(information_cutoff, -RECENT_WINDOW_MONTHS)
    available = train.filter(pl.col("trade_date") < information_cutoff)
    recent = available.filter(pl.col("trade_date") >= recent_start)

    predictions = test.with_row_index("_test_row")
    predictions = predictions.with_columns(
        pl.lit(None, dtype=pl.Float64).alias("pred_p10"),
        pl.lit(None, dtype=pl.Float64).alias("pred_p50"),
        pl.lit(None, dtype=pl.Float64).alias("pred_p90"),
        pl.lit(None, dtype=pl.String).alias("match_tier"),
        pl.lit(None, dtype=pl.UInt32).alias("match_n"),
    )

    # Prefer the narrowest supported comparable group, using its recent-year
    # history first and all prior eligible history second.
    for tier_name, keys in tiers:
        for window_name, source in (("recent", recent), ("history", available)):
            suffix = f"{tier_name}_{window_name}"
            stats = quantile_stats(source, keys, suffix)
            if keys:
                predictions = predictions.join(stats, on=keys, how="left")
            else:
                predictions = predictions.join(stats, how="cross")
            n_col = f"n_{suffix}"
            p10_col, p50_col, p90_col = (f"p10_{suffix}", f"p50_{suffix}", f"p90_{suffix}")
            eligible = predictions.get_column(n_col) >= MIN_COMPARABLES
            predictions = predictions.with_columns(
                pl.when(pl.col("pred_p50").is_null() & eligible)
                .then(pl.col(p10_col)).otherwise(pl.col("pred_p10")).alias("pred_p10"),
                pl.when(pl.col("pred_p50").is_null() & eligible)
                .then(pl.col(p50_col)).otherwise(pl.col("pred_p50")).alias("pred_p50"),
                pl.when(pl.col("pred_p50").is_null() & eligible)
                .then(pl.col(p90_col)).otherwise(pl.col("pred_p90")).alias("pred_p90"),
                pl.when(pl.col("pred_p50").is_null() & eligible)
                .then(pl.lit(f"{tier_name}:{window_name}"))
                .otherwise(pl.col("match_tier"))
                .alias("match_tier"),
                pl.when(pl.col("pred_p50").is_null() & eligible)
                .then(pl.col(n_col)).otherwise(pl.col("match_n")).alias("match_n"),
            )

    return predictions.select(
        "_test_row", "trade_month", "unit_price", "pred_p10", "pred_p50", "pred_p90", "match_tier", "match_n"
    ).with_columns(pl.lit(model_name).alias("model"))


def summarize(predictions: pl.DataFrame) -> pl.DataFrame:
    valid = predictions.filter(pl.col("pred_p50").is_not_null())
    if valid.is_empty():
        raise RuntimeError("No test rows received a prediction")
    return valid.select(
        pl.len().alias("n_scored"),
        (pl.len() / predictions.height).alias("prediction_coverage"),
        (pl.col("pred_p50") - pl.col("unit_price")).abs().mean().alias("mae_sqm"),
        (pl.col("pred_p50") - pl.col("unit_price")).abs().median().alias("median_ae_sqm"),
        (pl.col("pred_p50") - pl.col("unit_price")).mean().alias("bias_sqm"),
        ((pl.col("unit_price") >= pl.col("pred_p10")) & (pl.col("unit_price") <= pl.col("pred_p90")))
        .mean()
        .alias("p10_p90_coverage"),
        (pl.col("pred_p90") - pl.col("pred_p10")).mean().alias("mean_interval_width_sqm"),
    ).with_columns(
        (pl.col("mae_sqm") * PING_PER_SQM).alias("mae_ping"),
        (pl.col("median_ae_sqm") * PING_PER_SQM).alias("median_ae_ping"),
        (pl.col("bias_sqm") * PING_PER_SQM).alias("bias_ping"),
        (pl.col("mean_interval_width_sqm") * PING_PER_SQM).alias("mean_interval_width_ping"),
    )


def main() -> None:
    data, unparsed_dates = prepare_data()
    months = sorted(data.get_column("trade_month").unique().to_list())
    test_months = months[-TEST_MONTH_COUNT:]
    print("Comparable-sales baseline POC (not a trained ML model)")
    print(f"Cohort rows: {data.height:,}; months: {len(months)}; window: {months[0]} to {months[-1]}")
    print(f"Unparsed transaction dates among otherwise eligible rows: {unparsed_dates}")
    print(f"County keys: {data.get_column('county').n_unique()}; township keys: {data.select(pl.struct(['county', '鄉鎮市區']).n_unique()).item()}")
    print(f"Test months: {', '.join(str(month) for month in test_months)}")
    print(
        f"Time rule: for each test month, train only on trade_date < month_start - {PUBLICATION_LAG_MONTHS} months; "
        f"prefer the preceding {RECENT_WINDOW_MONTHS} months, then all earlier history."
    )
    print(f"Comparable group minimum: {MIN_COMPARABLES}; no coordinates or address fields used.")

    all_predictions: list[pl.DataFrame] = []
    for month in test_months:
        test = data.filter(pl.col("trade_month") == month)
        train = data.filter(pl.col("trade_month") < month)
        all_predictions.append(predict_month(test, train, ADMIN_TIERS, "district_time"))
        all_predictions.append(predict_month(test, train, PROPERTY_TIERS, "district_time_property"))
    predictions = pl.concat(all_predictions, how="vertical")

    print("\nOverall metrics (unit-price target; error shown per m² and per ping):")
    for model in ("district_time", "district_time_property"):
        result = summarize(predictions.filter(pl.col("model") == model))
        print(f"\n{model}")
        print(result)
        print("Fallback tiers:")
        print(
            predictions.filter((pl.col("model") == model) & pl.col("pred_p50").is_not_null())
            .group_by("match_tier")
            .len()
            .sort("len", descending=True)
        )

    print("\nMonthly P50 MAE in TWD/ping:")
    monthly_rows: list[dict[str, object]] = []
    for model in ("district_time", "district_time_property"):
        for month in test_months:
            part = predictions.filter((pl.col("model") == model) & (pl.col("trade_month") == month))
            metrics = summarize(part).row(0, named=True)
            monthly_rows.append({"model": model, "month": str(month), "n": metrics["n_scored"], "MAE_ping": round(metrics["mae_ping"], 0)})
    print(pl.DataFrame(monthly_rows))
    print("\nInterpretation: P10/P90 are empirical comparable-group quantiles, not calibrated prediction guarantees.")
    print("No deduplication by 編號 was performed; that field is not assumed to be a cross-release key.")


if __name__ == "__main__":
    main()
