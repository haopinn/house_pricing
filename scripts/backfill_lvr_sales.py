"""Backfill official quarterly regular-resale archives in order.

Archives and Parquet outputs are immutable/checksum-addressed by season. Re-running
checks each published URL again, making source revisions visible rather than silently
assuming a previous download is still current.
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path
from typing import Iterator

from scripts.download_lvr_sales import download_latest
from scripts.prepare_lvr_parquet import convert_archive_to_parquet

DEFAULT_RAW_ROOT = Path("data/raw/moi_lvr/sales_history")
DEFAULT_PARQUET_ROOT = Path("data/parquet/moi_lvr/sales_history")
SEASON_RE = re.compile(r"(?P<year>\d{3})S(?P<quarter>[1-4])")


def _parse_season(value: str) -> tuple[int, int]:
    match = SEASON_RE.fullmatch(value)
    if not match:
        raise ValueError(f"invalid season {value!r}; expected e.g. 112S1")
    return int(match.group("year")), int(match.group("quarter"))


def iter_seasons(start: str, end: str) -> Iterator[str]:
    """Yield inclusive ROC-year quarter codes without inventing any URL format."""
    start_year, start_quarter = _parse_season(start)
    end_year, end_quarter = _parse_season(end)
    if (start_year, start_quarter) > (end_year, end_quarter):
        raise ValueError("start season must not be later than end season")
    year, quarter = start_year, start_quarter
    while (year, quarter) <= (end_year, end_quarter):
        yield f"{year:03d}S{quarter}"
        if quarter == 4:
            year, quarter = year + 1, 1
        else:
            quarter += 1


def backfill(
    start: str = "112S1",
    end: str = "115S3",
    raw_root: Path = DEFAULT_RAW_ROOT,
    parquet_root: Path = DEFAULT_PARQUET_ROOT,
    main_only: bool = False,
) -> list[dict[str, object]]:
    results: list[dict[str, object]] = []
    for season in iter_seasons(start, end):
        url = (
            "https://plvr.land.moi.gov.tw/DownloadSeason"
            f"?season={season}&type=zip&fileName=lvr_landcsv.zip"
        )
        downloaded = download_latest(
            url,
            Path(raw_root) / f"season={season}",
            allow_octet_stream=True,
            regular_sales_only=True,
            **({"sales_main_only": True} if main_only else {}),
        )
        converted = convert_archive_to_parquet(
            Path(downloaded["archive_path"]),
            Path(parquet_root) / f"season={season}",
            **({"cohort": "sales_main"} if main_only else {}),
        )
        result: dict[str, object] = {
            "season": season,
            "download_status": downloaded["status"],
            "sha256": downloaded["sha256"],
            "bytes": downloaded["bytes"],
            "parquet_status": converted["status"],
            "archive": downloaded["archive_path"],
            "parquet_dir": converted["output_dir"],
            "tables": {
                table: record["rows"]
                for table, record in converted["manifest"]["tables"].items()
            },
        }
        results.append(result)
        counts = " ".join(f"{table}={rows}" for table, rows in result["tables"].items())
        print(
            f"{season}: download={result['download_status']} parquet={result['parquet_status']} "
            f"sha256={result['sha256']} {counts}"
        )
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", default="112S1", help="first quarter, default 112S1 (2023 Q1)")
    parser.add_argument("--end", default="115S3", help="last quarter, default 115S3 (latest verified catalog entry)")
    parser.add_argument("--raw-root", type=Path, default=DEFAULT_RAW_ROOT)
    parser.add_argument("--parquet-root", type=Path, default=DEFAULT_PARQUET_ROOT)
    parser.add_argument("--main-only", action="store_true", help="validate and convert only the sales main tables")
    args = parser.parse_args(argv)
    try:
        results = backfill(args.start, args.end, args.raw_root, args.parquet_root, **({"main_only": True} if args.main_only else {}))
    except Exception as exc:
        parser.exit(1, f"ERROR: {exc}\n")
    print(f"completed seasons: {len(results)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
