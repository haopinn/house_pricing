"""Build a research-only national resale snapshot (2022–2023) for an approved offline Taiwan experiment.

Reads local pinned LVR resale main.parquet releases and the committed MOA address/matched links (one read-only
SQLite snapshot). Writes a new directory with transactions.parquet and manifest.json. Never serving data:
no production COUNTIES or BBOX, no release-date or geocode-date cutoff, no network access.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path

import polars as pl

from scripts.geocode_moa_locations import STATE, read_snapshot, release_paths
from scripts.moa_villages import BuildError
from research.national_resale_fields import CANCEL, CANCEL_NONE, _economics, _in_scope, _metres, _text, roc_date
from scripts.prepare_lvr_parquet import sha256_file

SCHEMA_VERSION = 1
DATASET = "national_resale_2022_2023"
MARKET = "resale"
START, END = date(2022, 1, 1), date(2023, 12, 31)  # trade_date window, both endpoints inclusive
AVAILABLE_DAYS = 90
REMARK = "備註"  # remark column; a release without it fails closed
REMARK_MARKERS = ("特殊關係", "親屬", "債權債務", "急買急賣", "瑕疵物件", "持分買賣", "政府機關標讓售", "未登記建物")
TAIWAN_BOX = (118.0, 21.5, 122.5, 26.6)  # west, south, east, north (WGS84): main island, Penghu, Kinmen, Matsu, Lanyu, Green/Orchid
COUNTY = re.compile(r"[㐀-鿿]{1,3}[縣市]")
COUNTY_SUFFIX = "不動產買賣"
REQUIRED = ("source_release_id", "source_row_id", "source_area_description", "交易標的", "主要用途",
            "建物型態", "交易年月日", "編號", "總價元", "建物移轉總面積平方公尺", "車位總價元",
            "車位移轉總面積平方公尺", "建築完成年月", "建物現況格局-房", REMARK)
COLUMN_TYPES = {
    "market": pl.String, "county": pl.String, "record_key": pl.String,
    "trade_date": pl.Date, "available_on": pl.Date, "building_type": pl.String,
    "area_ping": pl.Float64, "rooms": pl.Int64, "age_years": pl.Float64,
    "price_wan_ping": pl.Float64, "x": pl.Float64, "y": pl.Float64,
    "location_group": pl.String, "source_release_id": pl.String,
}


def _digest(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()


def _county(description: str) -> str | None:
    """Normalise 台→臺 and strip the 不動產買賣 suffix; only 縣/市 labels are accepted."""
    text = description.strip().replace("台", "臺")
    if text.endswith(COUNTY_SUFFIX):
        text = text[: -len(COUNTY_SUFFIX)].strip()
    return text if COUNTY.fullmatch(text) else None


def _in_taiwan(longitude: float, latitude: float) -> bool:
    west, south, east, north = TAIWAN_BOX
    return (math.isfinite(longitude) and math.isfinite(latitude)
            and west <= longitude <= east and south <= latitude <= north)


def _point(link) -> tuple[float, float, str] | None:
    """(x, y, location_key) in EPSG:3826 for a valid matched link; None for anything unverifiable."""
    if link is None:
        return None
    longitude, latitude, key = link
    try:
        lon, lat = float(longitude), float(latitude)
    except (TypeError, ValueError):
        return None
    if not _in_taiwan(lon, lat):
        return None
    try:
        x, y = _metres(lon, lat)
    except (TypeError, ValueError, OverflowError):
        return None
    return x, y, key


def _validate_mains(mains) -> list[Path]:
    paths = [Path(p) for p in mains]
    if (not paths or any(p.name != "main.parquet" or not re.fullmatch(r"sha256-[a-f0-9]{64}", p.parent.name)
                         for p in paths) or len({p.parent.name for p in paths}) != len(paths)):
        raise BuildError("Expected a nonempty set of unique LVR release main.parquet files")
    return paths


def _require(fields, release: str) -> None:
    missing = sorted(set(REQUIRED) - set(fields))
    if missing:
        raise BuildError(f"source schema fault in {release}: missing {missing}")
    if any("解約" in name and name != CANCEL for name in fields):
        raise BuildError(f"source schema fault in {release}: unknown cancellation column")
    if any(fields[name] != pl.String for name in [*REQUIRED, *([CANCEL] if CANCEL in fields else [])]):
        raise BuildError(f"source schema fault in {release}: required columns must be text")


def _candidate(row: dict, county: str, release: str, has_status: bool, links: dict) -> dict:
    """One in-scope source row. `blocker` marks a cancelled or flagged occurrence that blocks its whole record."""
    cand = {"county": county, "release": release, "row_id": str(row["source_row_id"]),
            "record_id": _text(row, "編號"), "trade_date": roc_date(_text(row, "交易年月日")),
            "reason": None, "blocker": None, "point": None, "signature": None,
            "building_type": None, "area_ping": None, "rooms": None, "age_years": None, "price_wan_ping": None}
    trade = cand["trade_date"]
    if not cand["record_id"]:
        cand["reason"] = "missing_record_id"
    elif trade is None:
        cand["reason"] = "invalid_date"
    elif not START <= trade <= END:
        cand["reason"] = "out_of_window"
    elif has_status and _text(row, CANCEL) not in CANCEL_NONE:
        cand["blocker"] = cand["reason"] = "cancelled"
    elif any(marker in _text(row, REMARK) for marker in REMARK_MARKERS):
        cand["blocker"] = cand["reason"] = "remark_excluded"
    else:
        _economics(row, cand)
        if cand["reason"] is None and cand["rooms"] is None:
            cand["reason"] = "invalid_rooms"
    cand["point"] = _point(links.get((release, cand["row_id"])))
    return cand


def _release_candidates(path: Path, links: dict, stats: Counter) -> list[dict]:
    release = path.parent.name
    try:
        fields = pl.read_parquet_schema(path)
    except (OSError, pl.exceptions.PolarsError):
        raise BuildError(f"source schema fault: unreadable {release}") from None
    _require(fields, release)
    has_status = CANCEL in fields
    try:
        frame = pl.read_parquet(path, columns=list(REQUIRED) + ([CANCEL] if has_status else []))
    except (OSError, pl.exceptions.PolarsError):
        raise BuildError(f"source read fault: unreadable {release}") from None
    if not frame.height:
        raise BuildError(f"source lineage fault in {release}: empty source")
    if set(frame["source_release_id"].unique().to_list()) - {release}:
        raise BuildError(f"source lineage fault in {release}: foreign release id")
    if (frame["source_row_id"].null_count() or "" in frame["source_row_id"]
            or frame["source_row_id"].n_unique() != frame.height):
        raise BuildError(f"source lineage fault in {release}: non-unique row id")
    kept = _in_scope(frame, stats)
    out = []
    for row in kept.iter_rows(named=True):
        county = _county(_text(row, "source_area_description"))
        if county is None:
            stats["out_of_county"] += 1
            continue
        out.append(_candidate(row, county, release, has_status, links))
    return out


def _select(candidates: list[dict]) -> None:
    """Decide per (county, source record number). Cancelled or flagged occurrences block the record; conflicts drop it.

    Runs before location is considered, so an unlocated occurrence cannot hide a cancellation or conflict.
    """
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for cand in candidates:
        if cand["reason"] is None or cand["blocker"]:
            groups[(cand["county"], cand["record_id"])].append(cand)
    for members in groups.values():
        valid = [c for c in members if c["reason"] is None]
        blockers = sorted({c["blocker"] for c in members if c["blocker"]})
        if blockers:
            for c in valid:
                c["reason"] = blockers[0]
            continue
        if len({c["signature"] for c in valid}) > 1:
            for c in valid:
                c["reason"] = "conflict"
            continue
        ranked = sorted(valid, key=lambda c: (c["point"] is None, c["release"], c["row_id"]))
        for c in ranked[1:]:
            c["reason"] = "duplicate"


def _matched_links(state: Path) -> dict:
    """Read committed matched address coordinates and their source links once."""
    with read_snapshot(state) as db:
        rows = db.execute("""
            SELECT s.source_release_id, s.source_row_id, g.longitude, g.latitude, g.location_key
            FROM source_links AS s JOIN locations AS g ON g.location_key = s.location_key
            WHERE g.status = 'matched' AND g.method = 'address'
        """).fetchall()
    links = {}
    for release, row_id, longitude, latitude, key in rows:
        if (release, row_id) in links:
            raise BuildError("Duplicate geocode links")
        links[(release, row_id)] = (longitude, latitude, key)
    return links


def _geocode_digest(winners: list[dict], links: dict) -> str:
    """Canonical digest of the matched links behind the output rows; no addresses are included."""
    rows = []
    for c in winners:
        longitude, latitude, key = links[(c["release"], c["row_id"])]
        rows.append([c["release"], c["row_id"], key, float(longitude), float(latitude)])
    payload = json.dumps(sorted(rows), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _frame(winners: list[dict]) -> pl.DataFrame:
    columns: dict[str, list] = {name: [] for name in COLUMN_TYPES}
    for c in winners:
        x, y, _key = c["point"]
        trade = c["trade_date"]
        values = {
            "market": MARKET, "county": c["county"],
            "record_key": _digest("national-resale-record", c["county"], c["record_id"]),
            "trade_date": trade, "available_on": trade + timedelta(days=AVAILABLE_DAYS),
            "building_type": c["building_type"], "area_ping": c["area_ping"], "rooms": c["rooms"],
            "age_years": c["age_years"], "price_wan_ping": c["price_wan_ping"], "x": x, "y": y,
            "location_group": _digest("national-resale-location", f"{round(x)},{round(y)}"),
            "source_release_id": c["release"],
        }
        for name in COLUMN_TYPES:
            columns[name].append(values[name])
    return pl.DataFrame(columns, schema=COLUMN_TYPES)


def _publish(destination: Path, frame: pl.DataFrame, manifest: dict) -> dict:
    """Write into a sibling staging directory, verify by read-back, then rename into a newly reserved path."""
    staging = Path(tempfile.mkdtemp(prefix=f".{destination.name}.", dir=destination.parent))
    reserved = False
    try:
        os.chmod(staging, 0o700)
        target = staging / "transactions.parquet"
        frame.write_parquet(target, compression="zstd", statistics=True)
        check = pl.read_parquet(target)
        if dict(check.schema) != COLUMN_TYPES or check.height != frame.height:
            raise BuildError("Transactions Parquet failed read-back verification")
        os.chmod(target, 0o600)
        manifest = {**manifest, "transactions_sha256": sha256_file(target)}
        meta = staging / "manifest.json"
        meta.write_text(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(meta, 0o600)
        try:
            destination.mkdir(mode=0o700)
        except FileExistsError:
            raise FileExistsError("Output directory already exists") from None
        reserved = True
        os.rename(staging, destination)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        if reserved:
            destination.rmdir()
        raise
    return manifest


def build_snapshot(mains: list[Path], state: Path, output: Path) -> dict:
    """Write transactions.parquet and manifest.json into a new directory. Reads only; never downloads."""
    output = Path(output)
    if output.exists() or output.is_symlink():
        raise FileExistsError("Output directory already exists")
    if not output.parent.is_dir():
        raise BuildError("Output parent directory does not exist")
    paths = _validate_mains(mains)
    releases = [{"source_release_id": p.parent.name, "main_parquet_sha256": sha256_file(p)} for p in paths]
    links = _matched_links(Path(state))

    stats: Counter = Counter()
    candidates: list[dict] = []
    for path in paths:
        candidates += _release_candidates(path, links, stats)
    _select(candidates)
    for cand in candidates:
        if cand["reason"] is None and cand["point"] is None:
            cand["reason"] = "unmatched"  # only after conflicts and cancellations were decided
        stats[cand["reason"] or "output"] += 1

    winners = sorted((c for c in candidates if c["reason"] is None),
                     key=lambda c: (c["county"], c["record_id"], c["release"], c["row_id"]))
    frame = _frame(winners)
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "dataset": DATASET,
        "market": MARKET,
        "rows": frame.height,
        "trade_date_window": {"start": START.isoformat(), "end": END.isoformat()},
        "building_types": ["highrise", "midrise"],
        "coordinate_crs": "EPSG:3826",
        "availability_rule": (f"available_on = trade_date + {AVAILABLE_DAYS} calendar days; "
                              "no release-date or geocode-date cutoff"),
        "geocode_source": "committed MOA address/matched links, read once through a read-only snapshot",
        "geocode_sha256": _geocode_digest(winners, links),
        "releases": sorted(releases, key=lambda r: r["source_release_id"]),
        "output_by_county": dict(sorted(Counter(c["county"] for c in winners).items())),
        "quality": {key: value for key, value in sorted(stats.items())},
    }
    return _publish(output, frame, manifest)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="new directory to create")
    parser.add_argument("--state", type=Path, default=STATE, help="committed MOA location SQLite")
    parser.add_argument("--main", type=Path, action="append", dest="mains", default=None,
                        help="local main.parquet; repeat for each release (default: pinned releases)")
    args = parser.parse_args(argv)
    mains = args.mains if args.mains else release_paths()
    try:
        manifest = build_snapshot(mains, args.state, args.output)
    except FileExistsError:
        print("ERROR: output directory already exists", file=sys.stderr)
        return 1
    except BuildError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    except Exception as error:
        print(f"ERROR: national resale build failed ({type(error).__name__})", file=sys.stderr)
        return 1
    print(json.dumps({"rows": manifest["rows"], "quality": manifest["quality"]}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
