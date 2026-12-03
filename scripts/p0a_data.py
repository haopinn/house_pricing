"""Read P0a transaction slices and their local geocode snapshots."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
from pathlib import Path

import duckdb
import polars as pl

from scripts.geocode_moa_locations import STATE, WKID, read_snapshot
from scripts.geocode_moa_parcels import xy

ROOT = Path(__file__).resolve().parents[1]
FILES = {
    "geocodes.parquet": (f"SELECT location_key, method, {WKID} AS wkid, status, longitude, latitude, checked_epoch FROM locations",
                         {"location_key": pl.String, "method": pl.String, "wkid": pl.Int64, "status": pl.String, "longitude": pl.Float64, "latitude": pl.Float64, "checked_epoch": pl.Float64}),
    "links.parquet": ("SELECT source_release_id, source_row_id, location_key, input_status FROM source_links",
                      {"source_release_id": pl.String, "source_row_id": pl.String, "location_key": pl.String, "input_status": pl.String}),
}


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def pin(state: Path, destination: Path, release: str) -> None:
    destination.mkdir(mode=0o700, parents=False, exist_ok=False)
    try:
        with read_snapshot(state) as db:
            for name, (sql, schema) in FILES.items():
                target = destination / name
                target.touch(mode=0o600, exist_ok=False)
                if name == "links.parquet":
                    sql += " WHERE source_release_id = ?"
                else:
                    sql += " WHERE location_key IN (SELECT location_key FROM source_links WHERE source_release_id = ?)"
                pl.read_database(sql, db, schema_overrides=schema, execute_options={"parameters": [release]}).write_parquet(target)
        manifest = {name: digest(destination / name) for name in FILES}
        (destination / "manifest.json").write_text(json.dumps(manifest, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(destination / "manifest.json", 0o600)
    except BaseException:
        shutil.rmtree(destination)
        raise


def summarize(main: Path, snapshot: Path, release: str) -> dict:
    return _read_slice({main: release}, snapshot, (2022, 2022), include_points=False)[0]


def load_slice(main: Path, snapshot: Path, release: str) -> tuple[dict, list[tuple[float, float]]]:
    """Return aggregates and one validated position per matched transaction."""
    return _read_slice({main: release}, snapshot, (2022, 2022), include_points=True)


def load_explorer(mains: list[Path], state: Path) -> tuple[dict, list[tuple[float, float]]]:
    """Read one consistent SQLite snapshot of the configured 2022–2026 slice."""
    return _read_slice({path: path.parent.name for path in mains}, None, (2022, 2026),
                       include_points=True, state=state)


def _read_slice(mains: dict[Path, str], snapshot: Path | None, years: tuple[int, int], *,
                include_points: bool, state: Path = STATE) -> tuple[dict, list[tuple[float, float]]]:
    if not mains or len(set(mains.values())) != len(mains):
        raise ValueError("Expected a nonempty set of unique LVR releases")
    if snapshot is not None:
        manifest = json.loads((snapshot / "manifest.json").read_text(encoding="utf-8"))
        if set(manifest) != set(FILES) or any(digest(snapshot / f) != manifest[f] for f in FILES):
            raise ValueError("Geocode snapshot manifest or hashes do not match")
    start_year, end_year = years
    date_range = [f"{start_year}-01-01", f"{end_year + 1}-01-01"]
    with duckdb.connect() as db:
        releases = {str(path.resolve()): release for path, release in mains.items()}
        db.read_parquet(list(releases), filename=True).create_view("raw")
        if set(db.execute("SELECT DISTINCT filename, source_release_id FROM raw").fetchall()) != set(releases.items()):
            raise ValueError("Transaction file must contain exactly the selected release")
        staging = (ROOT / "dbt/models/staging/stg_lvr__main.sql").read_text(encoding="utf-8")
        db.execute("CREATE TEMP VIEW staged AS " + staging.replace("{{ source('lvr_raw', 'main') }}", "raw"))
        _unique(db, "staged", "source_release_id, source_row_id")
        if db.execute("SELECT EXISTS (SELECT 1 FROM staged WHERE source_row_id IS NULL OR source_row_id = '')").fetchone()[0]:
            raise ValueError("Missing transaction key")
        db.execute("""CREATE TEMP TABLE candidates AS
            SELECT *, CASE WHEN regexp_full_match(trade_date_roc_raw, '[0-9]{7}')
              THEN try_strptime(CAST(CAST(substr(trade_date_roc_raw,1,3) AS INTEGER)+1911 AS VARCHAR)
                                || substr(trade_date_roc_raw,4,4), '%Y%m%d')::DATE END AS trade_date
            FROM staged WHERE replace(source_area_description, '台', '臺') = '臺北市不動產買賣'
              AND district = '中山區' AND transaction_object = '房地(土地+建物)'""")
        quality = db.execute("""SELECT count(*) FILTER (WHERE trade_date IS NULL),
            count(*) FILTER (WHERE trade_date >= ?::DATE AND trade_date < ?::DATE
              AND (reported_unit_price_ntd_per_sqm IS NULL OR NOT isfinite(reported_unit_price_ntd_per_sqm) OR reported_unit_price_ntd_per_sqm <= 0))
            FROM candidates""", date_range).fetchone()
        db.execute("""CREATE TEMP TABLE cohort AS SELECT * FROM candidates
            WHERE trade_date >= ?::DATE AND trade_date < ?::DATE
            AND reported_unit_price_ntd_per_sqm > 0 AND isfinite(reported_unit_price_ntd_per_sqm)""", date_range)
        if snapshot is None:
            if db.execute("""SELECT EXISTS (SELECT 1 FROM cohort WHERE lvr_record_number IS NOT NULL
                    GROUP BY lvr_record_number HAVING count(DISTINCT source_release_id) > 1)""").fetchone()[0]:
                raise ValueError("Transaction identifiers overlap across the selected releases")
            manifest = _join_live(db, state)
        else:
            db.execute("CREATE TEMP TABLE links AS SELECT * FROM read_parquet(?)", [str(snapshot / "links.parquet")])
            db.execute("CREATE TEMP TABLE geo AS SELECT * FROM read_parquet(?)", [str(snapshot / "geocodes.parquet")])
            _unique(db, "links", "source_release_id, source_row_id")
            _unique(db, "geo", "location_key")
            coordinates = ", g.wkid, g.longitude, g.latitude" if include_points else ""
            db.execute(f"""CREATE TEMP VIEW joined AS SELECT c.*, g.method, g.status{coordinates}
                FROM cohort c LEFT JOIN links l USING (source_release_id, source_row_id)
                LEFT JOIN geo g ON l.location_key=g.location_key""")
        total, matched = db.execute("SELECT count(*), count(*) FILTER (WHERE method='address' AND status='matched') FROM joined").fetchone()
        if total != db.execute("SELECT count(*) FROM cohort").fetchone()[0]:
            raise ValueError("Join changed the transaction count")
        rows = db.execute("""SELECT quarter(trade_date), count(*), median(reported_unit_price_ntd_per_sqm)
            FROM joined WHERE method='address' AND status='matched' GROUP BY 1 ORDER BY 1""").fetchall()
        points = []
        if include_points:
            for wkid, lon, lat in db.execute("""SELECT wkid, longitude, latitude FROM joined
                WHERE method='address' AND status='matched' ORDER BY source_release_id, source_row_id""").fetchall():
                try:
                    if wkid != WKID:
                        raise ValueError
                    points.append(xy((lon, lat)))
                except (ValueError, OverflowError):
                    raise ValueError("Invalid matched coordinate in pinned geocode snapshot") from None
        quarters = {q: (n, median) for q, n, median in rows}
        source_metadata = (
            {"source_release_ids": list(mains.values()),
             "main_sha256": {release: digest(path) for path, release in mains.items()}}
            if snapshot is None else
            {"source_release_id": next(iter(mains.values())), "main_sha256": digest(next(iter(mains)))}
        )
        period = {"start_year": start_year, "end_year": end_year} if snapshot is None else {"year": start_year}
        price_key = f"invalid_price_{start_year}" if start_year == end_year else "invalid_price_in_period"
        warnings = ["Prices describe address-matched transactions only, not all transactions or an appraisal."]
        if snapshot is not None:
            warnings.append("A single release is not necessarily a complete view of all 2022 transactions.")
        warnings.append("Historical public availability has not been verified.")
        return {"scope": {"city": "臺北市", "district": "中山區", **period,
                          "transaction_object": "房地(土地+建物)", "unit": "NTD/m²",
                          "coverage_denominator": "Transactions in scope with a valid positive finite reported unit price"},
                **source_metadata, "geocode_snapshot": manifest,
                "valid_price_geocode_coverage": {"matched_address": matched, "eligible": total, "ratio": matched / total if total else None,
                             "in_scope_before_price_filter": total + quality[1]},
                "quarters": [{"quarter": q, "n": quarters.get(q, (0, None))[0],
                              "median": quarters.get(q, (0, None))[1]} for q in range(1, 5)],
                "quality": {"invalid_date_candidates": quality[0], price_key: quality[1]},
                "warnings": warnings}, points


def _unique(db: duckdb.DuckDBPyConnection, table: str, keys: str) -> None:
    if db.execute(f"SELECT EXISTS (SELECT 1 FROM {table} GROUP BY {keys} HAVING count(*) > 1)").fetchone()[0]:
        raise ValueError(f"Duplicate keys in {table}")


def _join_live(db: duckdb.DuckDBPyConnection, state: Path) -> dict:
    keys = db.execute("SELECT source_release_id, source_row_id FROM cohort ORDER BY 1, 2").fetchall()
    with read_snapshot(state) as cache:
        rows = []
        for key in keys:
            match = cache.execute("""SELECT g.method, g.status, g.longitude, g.latitude, g.checked_epoch
                FROM source_links l LEFT JOIN locations g ON l.location_key=g.location_key
                WHERE l.source_release_id=? AND l.source_row_id=?""", key).fetchone()
            if match is not None:
                rows.append((*key, *match))
    db.execute("""CREATE TEMP TABLE geo (source_release_id VARCHAR, source_row_id VARCHAR,
        method VARCHAR, status VARCHAR, longitude DOUBLE, latitude DOUBLE, checked_epoch DOUBLE)""")
    if rows:
        db.executemany("INSERT INTO geo VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    db.execute(f"""CREATE TEMP VIEW joined AS SELECT c.*, g.method, g.status,
        {WKID} AS wkid, g.longitude, g.latitude FROM cohort c LEFT JOIN geo g USING (source_release_id, source_row_id)""")
    return {"location_rows_sha256": hashlib.sha256(json.dumps(rows).encode()).hexdigest()}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("pin")
    p.add_argument("destination", type=Path)
    p.add_argument("release")
    p.add_argument("--state", type=Path, default=STATE)
    p = sub.add_parser("summary")
    p.add_argument("main", type=Path)
    p.add_argument("snapshot", type=Path)
    p.add_argument("release")
    args = parser.parse_args()
    if args.command == "pin":
        pin(args.state, args.destination, args.release)
    else:
        print(json.dumps(summarize(args.main, args.snapshot, args.release), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
