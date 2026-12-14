"""Prepare P0b market inputs from existing immutable quarterly snapshots."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from scripts.backfill_lvr_sales import DEFAULT_RAW_ROOT, iter_seasons
from scripts.geocode_moa_locations import RENT_RELEASES, SOURCE_ROOT, release_paths
from scripts.pin_valuation_data import raw_archives
from scripts.prepare_lvr_parquet import convert_archive_to_parquet

HISTORY_MANIFEST = SOURCE_ROOT / "p0b_history.json"


def prepare(output: Path) -> None:
    older = {}
    for season in iter_seasons("106S1", "111S4"):
        choices = list((DEFAULT_RAW_ROOT / f"season={season}").glob("sha256-*.zip"))
        if len(choices) != 1:
            raise ValueError(f"{season}: expected exactly one validated historical snapshot")
        older[season] = choices[0]
    pinned_sales = release_paths()
    pinned_rents = {path.parent.name: path for path in release_paths(RENT_RELEASES)}
    archives = {path.stem: path for path in raw_archives()}
    inputs: dict[str, list[str]] = {"sales": [], "presale": [], "rent": []}
    for season, archive in [*older.items(), *((p.parent.parent.name.removeprefix("season="),
                                               archives[p.parent.name]) for p in pinned_sales if "season=" in p.as_posix())]:
        for market in inputs:
            cohort = "sales_main" if market == "sales" else market
            if market == "sales" and season not in older:
                continue
            if market == "rent" and archive.stem in pinned_rents:
                path = pinned_rents[archive.stem]
            else:
                root = SOURCE_ROOT / ("sales_history" if market == "sales" else f"{market}_history") / f"season={season}"
                built = convert_archive_to_parquet(archive, root, cohort=cohort)
                path = Path(built["output_dir"]) / "main.parquet"
                print(f"{season} {market}: {built['status']} rows={built['manifest']['tables']['main']['rows']}", flush=True)
            inputs[market].append(str(path.relative_to(SOURCE_ROOT)))
    content = json.dumps(inputs, ensure_ascii=False, indent=2) + "\n"
    if output.exists():
        if output.read_text() != content:
            raise ValueError("history manifest already exists with different inputs")
    else:
        with output.open("x", encoding="utf-8") as file:
            file.write(content)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=HISTORY_MANIFEST)
    args = parser.parse_args()
    prepare(args.output)


if __name__ == "__main__":
    main()
