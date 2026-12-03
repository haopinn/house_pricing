"""Build P0b village-coded transactions and WGS84 village polygons from pinned inputs or the live MOA state."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import duckdb
import polars as pl

from scripts.geocode_moa_locations import STATE, read_snapshot, release_paths
from scripts.geocode_moa_parcels import xy
from scripts.moa_villages import (  # noqa: F401  (re-exported for existing callers and tests)
    BOUNDARY, EXCLUDED_COUNTIES, EXCLUDED_TOWNS, Boundary, BuildError, assign, excluded_area, load_boundary,
    load_villages, verify_boundary,
)
from scripts.p0a_data import digest, read_matched, stage_matched

ROOT = Path(__file__).resolve().parents[1]
BOUNDARY_VERSION = "2026-08-17"
SCHEMA_VERSION = 1
YEARS = (2022, 2026)
REAL_ESTATE = "房地(土地+建物)"
TAIPEI = timezone(timedelta(hours=8))
LINEAGE = {"source_release_id", "source_file", "source_row_number", "source_row_id",
           "source_area_description", "parser_version", "ingested_at_utc"}
REQUIRED = {"source_release_id", "source_row_id", "source_area_description", "鄉鎮市區",
            "交易標的", "交易年月日", "單價元平方公尺", "編號"}
EXCLUSION_REASONS = ("invalid_date", "not_real_estate", "out_of_period", "invalid_price", "missing_area", "excluded_area")
STATUSES = ("assigned", "unlocated", "no_hit", "multiple", "unnamed")
TX_SCHEMA = {"source_release_id": pl.String, "source_row_id": pl.String, "county": pl.String, "town": pl.String,
             "year": pl.Int32, "price": pl.Float64, "longitude": pl.Float64, "latitude": pl.Float64,
             "village_code": pl.String, "status": pl.String}
GEO_COLUMNS = "source_release_id, source_row_id, county, town, year, price, longitude, latitude"
# (release, row_id, x, y, cached village_code or None, cached status or None)
Located = tuple[str, str, float, float, str | None, str | None]


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def taipei_today() -> date:
    return datetime.now(TAIPEI).date()


def _sql_excluded() -> str:
    counties = ", ".join(f"'{c}'" for c in EXCLUDED_COUNTIES)
    towns = " OR ".join(f"(county = '{c}' AND town = '{t}')" for c, t in EXCLUDED_TOWNS)
    return f"county IN ({counties}) OR {towns}"


def _matched_geocodes(state: Path, releases: list[str]) -> list[tuple[str, str, float, float]]:
    """One read transaction over the private geocode state; only address/matched coordinates."""
    try:
        return read_matched(state, releases)
    except ValueError as error:
        raise BuildError(str(error)) from None


def read_located(state: Path, releases: list[str], sha: str,
                 bounds: tuple[float, float, float, float] | None = None) -> list[Located]:
    """One committed read: matched address links with the cached village for this boundary SHA and coordinates.

    `bounds` = (west, south, east, north) in WGS84 limits the read to matched points inside that box.
    The cache columns are NULL unless a location_villages row matches this SHA and the exact coordinates.
    Index hints are used only when the index exists: locations_matched_address, else locations_status.
    Older or test schemas fall back to the plain query, which still applies the bounds.
    """
    if not releases:
        return []
    placeholders = ", ".join("?" for _ in releases)
    box, box_params = "", []
    if bounds is not None:
        west, south, east, north = bounds
        box = " AND g.longitude BETWEEN ? AND ? AND g.latitude BETWEEN ? AND ?"
        box_params = [west, east, south, north]
    with read_snapshot(state) as db:
        names = {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'index')")}
        if "source_links_location_key" in names:
            if "locations_matched_address" in names:
                locations = " INDEXED BY locations_matched_address"
            elif "locations_status" in names:
                locations = " INDEXED BY locations_status"
            else:
                locations = ""
            joins = (f"locations g{locations} CROSS JOIN source_links s INDEXED BY source_links_location_key"
                     " ON g.location_key = s.location_key")
        else:
            joins = "source_links s JOIN locations g ON g.location_key = s.location_key"
        if "location_villages" in names:
            columns = "v.village_code, v.status"
            cache = (" LEFT JOIN location_villages v ON v.location_key = g.location_key AND v.boundary_sha256 = ?"
                     " AND v.longitude = g.longitude AND v.latitude = g.latitude")
            params: list = [sha]
        else:
            columns, cache, params = "NULL, NULL", "", []
        rows = db.execute(f"""SELECT s.source_release_id, s.source_row_id, g.longitude, g.latitude, {columns}
            FROM {joins}{cache}
            WHERE g.status = 'matched' AND g.method = 'address'{box}
              AND s.source_release_id IN ({placeholders})
            ORDER BY s.source_release_id, s.source_row_id""", [*params, *box_params, *releases]).fetchall()
    located: list[Located] = []
    for release, row_id, lon, lat, code, status in rows:
        try:
            x, y = xy((lon, lat))
        except (TypeError, ValueError, OverflowError):
            raise ValueError("Invalid matched coordinate in geocode state") from None
        located.append((release, row_id, x, y, code, status))
    return located


class TransactionCohort:
    """Scored LVR rows for one Taipei as_of day, prepared once.

    Normalized eligible rows, cross-release group statistics and partition keys are built here. Conflicts are
    decided over ALL eligible rows before any geocode filter, so a rejected group stays rejected even when only
    one of its occurrences is matched.
    """

    def __init__(self, mains: list[Path], as_of: date):
        if not mains or any(p.name != "main.parquet" for p in mains):
            raise BuildError("Transaction inputs must be main.parquet files")
        self.as_of = as_of
        self.paths = {str(p.resolve()): p.parent.name for p in mains}
        if len(set(self.paths.values())) != len(mains):
            raise BuildError("Expected a nonempty set of unique LVR releases")
        columns = None
        for p in mains:
            fields = pl.read_parquet_schema(p)
            if not REQUIRED <= set(fields) or any(fields[c] != pl.String for c in fields if c not in LINEAGE):
                raise BuildError("Invalid LVR source schema")
            if columns is None:
                columns = list(fields)
            elif list(fields) != columns:
                raise BuildError("LVR releases have different columns")
        business = [c for c in columns if c not in LINEAGE]
        fingerprint = "sha256(to_json(list_value(" + ", ".join(_q(c) for c in business) + ")))"
        roc = f"trim({_q('交易年月日')})"

        self.db = duckdb.connect()
        db = self.db
        db.read_parquet(list(self.paths), filename=True).create_view("raw")
        if set(db.execute("SELECT DISTINCT filename, source_release_id FROM raw").fetchall()) != set(self.paths.items()):
            raise BuildError("Transaction file must contain exactly its release")
        if db.execute("SELECT EXISTS (SELECT 1 FROM raw WHERE source_row_id IS NULL OR source_row_id = '')").fetchone()[0]:
            raise BuildError("Missing transaction key")
        if db.execute("SELECT EXISTS (SELECT 1 FROM raw GROUP BY source_release_id, source_row_id HAVING count(*) > 1)").fetchone()[0]:
            raise BuildError("Duplicate transaction keys")
        self.source_rows = db.execute("SELECT count(*) FROM raw").fetchone()[0]

        db.execute(f"""CREATE TEMP TABLE base AS SELECT source_release_id, source_row_id,
            trim(regexp_replace(replace(trim(source_area_description), '台', '臺'), '不動產買賣$', '')) AS county,
            replace(trim({_q('鄉鎮市區')}), '台', '臺') AS town,
            trim({_q('交易標的')}) AS transaction_object,
            CASE WHEN regexp_full_match({roc}, '[0-9]{{7}}') THEN try_strptime(
                CAST(CAST(substr({roc}, 1, 3) AS INTEGER) + 1911 AS VARCHAR) || substr({roc}, 4, 4), '%Y%m%d')::DATE
            END AS trade_date,
            try_cast(nullif(replace(trim({_q('單價元平方公尺')}), ',', ''), '') AS DOUBLE) AS price,
            nullif(trim({_q('編號')}), '') AS record_id,
            {fingerprint} AS business_hash
            FROM raw""")
        db.execute(f"""CREATE TEMP TABLE scored AS SELECT *, CASE
            WHEN trade_date IS NULL THEN 'invalid_date'
            WHEN transaction_object <> '{REAL_ESTATE}' THEN 'not_real_estate'
            WHEN year(trade_date) NOT BETWEEN {YEARS[0]} AND {YEARS[1]} THEN 'out_of_period'
            WHEN price IS NULL OR NOT isfinite(price) OR price <= 0 THEN 'invalid_price'
            WHEN coalesce(county, '') = '' THEN 'missing_area'
            WHEN ({_sql_excluded()}) THEN 'excluded_area'
            WHEN trade_date > DATE '{as_of.isoformat()}' THEN 'future'
            ELSE 'eligible' END AS reason
            FROM base""")
        self.reasons = dict(db.execute("SELECT reason, count(*) FROM scored GROUP BY reason").fetchall())

        # Prepared once per as_of: eligible rows, group statistics, partition keys and conflict flags.
        db.execute("""CREATE TEMP TABLE eligible AS SELECT source_release_id, source_row_id, county, town,
            year(trade_date) AS year, price, business_hash,
            CASE WHEN record_id IS NULL THEN 'K' || source_release_id || chr(31) || source_row_id
                 ELSE 'R' || county || chr(31) || record_id END AS gid
            FROM scored WHERE reason = 'eligible'""")
        db.execute("""CREATE TEMP TABLE gstats AS SELECT gid, count(*) AS n,
            count(DISTINCT source_release_id) AS releases, count(DISTINCT business_hash) AS variants
            FROM eligible GROUP BY gid""")
        db.execute("""CREATE TEMP TABLE partitions AS SELECT e.source_release_id, e.source_row_id, e.county, e.town,
            e.year, e.price, e.gid,
            CASE WHEN g.releases > 1 THEN e.gid ELSE 'K' || e.source_release_id || chr(31) || e.source_row_id END AS part,
            g.releases > 1 AND (g.releases < g.n OR g.variants > 1) AS conflict
            FROM eligible e JOIN gstats g USING (gid)""")
        conflict_rows, conflict_groups = db.execute(
            "SELECT count(*), count(DISTINCT gid) FROM partitions WHERE conflict").fetchone()
        self.conflicts = {"groups": conflict_groups, "rows": conflict_rows}
        db.execute("CREATE TEMP TABLE candidates_base AS SELECT * FROM partitions WHERE NOT conflict")
        self.exact_duplicates = db.execute("SELECT count(*) - count(DISTINCT part) FROM candidates_base").fetchone()[0]

    @property
    def releases(self) -> list[str]:
        return list(self.paths.values())

    def eligible_rows(self) -> list[tuple[str, str]]:
        """(release, row_id) of every eligible row outside a conflict group."""
        return self.db.execute("SELECT source_release_id, source_row_id FROM candidates_base").fetchall()

    def close(self) -> None:
        self.db.close()

    def publish(self, matched: list[tuple[str, str, float, float]]) -> tuple[dict, pl.DataFrame]:
        """Offline: counts and winner rows for every eligible group, including unlocated rows (before assignment)."""
        db = self.db
        stage_matched(db, matched)
        if db.execute("SELECT EXISTS (SELECT 1 FROM geo GROUP BY source_release_id, source_row_id HAVING count(*) > 1)").fetchone()[0]:
            raise BuildError("Duplicate geocode links")
        # Geocoded occurrences win first, then the lowest release and row, as before.
        db.execute("""CREATE OR REPLACE TEMP TABLE winners AS SELECT p.source_release_id, p.source_row_id, p.county,
            p.town, p.year, p.price, g.longitude, g.latitude
            FROM candidates_base p LEFT JOIN geo g USING (source_release_id, source_row_id)
            QUALIFY row_number() OVER (PARTITION BY p.part
                ORDER BY (g.longitude IS NOT NULL) DESC, p.source_release_id, p.source_row_id) = 1""")
        records = db.execute(f"SELECT {GEO_COLUMNS} FROM winners ORDER BY source_release_id, source_row_id").fetchall()
        frame = pl.DataFrame(records, schema={k: TX_SCHEMA[k] for k in list(TX_SCHEMA)[:8]}, orient="row")

        reasons = self.reasons
        counts = {
            "source_rows": self.source_rows,
            "source_eligible": reasons.get("eligible", 0),
            "exclusions": {r: reasons.get(r, 0) for r in EXCLUSION_REASONS},
            "future": reasons.get("future", 0),
            "exact_duplicates": self.exact_duplicates,
            "conflicts": self.conflicts,
        }
        return counts, frame

    def publish_located(self, boundary: Boundary, located: list[Located]) -> pl.DataFrame:
        """Live: only matched candidates join the prepared partitions; cached villages are reused when current."""
        db = self.db
        stage_matched(db, [(release, row_id, x, y) for release, row_id, x, y, _code, _status in located])
        if db.execute("SELECT EXISTS (SELECT 1 FROM geo GROUP BY source_release_id, source_row_id HAVING count(*) > 1)").fetchone()[0]:
            raise BuildError("Duplicate geocode links")
        # Every candidate here is geocoded, so the winner is the lowest release and row among matched occurrences.
        db.execute("""CREATE OR REPLACE TEMP TABLE winners AS SELECT p.source_release_id, p.source_row_id, p.county,
            p.town, p.year, p.price, g.longitude, g.latitude
            FROM candidates_base p JOIN geo g USING (source_release_id, source_row_id)
            QUALIFY row_number() OVER (PARTITION BY p.part ORDER BY p.source_release_id, p.source_row_id) = 1""")
        records = db.execute(f"SELECT {GEO_COLUMNS} FROM winners ORDER BY source_release_id, source_row_id").fetchall()

        cached = {(release, row_id): (code, status) for release, row_id, _x, _y, code, status in located}
        assigned: list[tuple[str | None, str | None]] = [(None, None)] * len(records)
        pending: list[int] = []
        for index, record in enumerate(records):
            hit = cached.get((record[0], record[1]))
            if hit is not None and hit[1] is not None:
                assigned[index] = hit
            else:
                pending.append(index)
        # Polygon tests only for missing or stale cache entries; cached no_hit/multiple/unnamed never re-test.
        results = boundary.assigner.assign_pairs([(records[i][6], records[i][7]) for i in pending])
        for index, result in zip(pending, results):
            assigned[index] = result

        frame = pl.DataFrame(records, schema={k: TX_SCHEMA[k] for k in list(TX_SCHEMA)[:8]}, orient="row")
        return frame.with_columns(
            pl.Series("village_code", [code for code, _ in assigned], dtype=pl.String),
            pl.Series("status", [status for _, status in assigned], dtype=pl.String),
        ).select(list(TX_SCHEMA)).cast(TX_SCHEMA)


def publish(boundary: Boundary, cohort: TransactionCohort, matched) -> tuple[dict, pl.DataFrame]:
    """Offline: join committed matches, assign villages with the prepared boundary, return counts and transactions."""
    counts, frame = cohort.publish(matched)
    village, status = boundary.assigner.assign(frame["longitude"].fill_null(float("nan")).to_numpy(),
                                               frame["latitude"].fill_null(float("nan")).to_numpy())
    tx = frame.with_columns(pl.Series("village_code", village.tolist(), dtype=pl.String),
                            pl.Series("status", status.tolist(), dtype=pl.String)).select(list(TX_SCHEMA)).cast(TX_SCHEMA)
    return counts, tx


def _write(output: Path, tables: dict[str, pl.DataFrame], manifest: dict) -> dict:
    staging = Path(tempfile.mkdtemp(prefix=f".{output.name}.", dir=output.parent))
    reserved = False
    try:
        os.chmod(staging, 0o700)
        files = {}
        for name, frame in tables.items():
            target = staging / name
            frame.write_parquet(target, compression="zstd")
            os.chmod(target, 0o600)
            files[name] = digest(target)
        manifest = {**manifest, "files": files}
        target = staging / "manifest.json"
        target.write_text(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(target, 0o600)
        try:
            output.mkdir(mode=0o700)
        except FileExistsError:
            raise BuildError("Output directory already exists") from None
        reserved = True
        os.rename(staging, output)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        if reserved:
            output.rmdir()
        raise
    return manifest


def build(output: Path, *, as_of: date | None = None, state: Path = STATE, boundaries: Path = BOUNDARY,
          releases: list[Path] | None = None) -> dict:
    """Write transactions.parquet, villages.parquet and manifest.json into a new private directory (offline)."""
    output = Path(output)
    as_of = as_of or taipei_today()
    mains = [Path(p) for p in (release_paths() if releases is None else releases)]
    if output.exists() or output.is_symlink():
        raise BuildError("Output directory already exists")
    if not output.parent.is_dir():
        raise BuildError("Output parent directory does not exist")

    boundary = load_boundary(Path(boundaries))
    cohort = TransactionCohort(mains, as_of)
    try:
        counts, tx = publish(boundary, cohort, _matched_geocodes(Path(state), cohort.releases))
    finally:
        cohort.close()
    release_hashes = {p.parent.name: digest(p) for p in mains}

    quality = {
        **counts,
        "output_rows": tx.height,
        "villages": boundary.table.height,
        "assignment": {s: tx.filter(pl.col("status") == s).height for s in STATUSES},
    }
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "as_of": as_of.isoformat(),
        "boundary_version": BOUNDARY_VERSION,
        "boundary_sha256": boundary.sha,
        "releases": release_hashes,
        "quality": quality,
    }
    return _write(output, {"transactions.parquet": tx, "villages.parquet": boundary.table}, manifest)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("build")
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--as-of", type=date.fromisoformat, default=None)
    p.add_argument("--state", type=Path, default=STATE)
    p.add_argument("--boundaries", type=Path, default=BOUNDARY)
    args = parser.parse_args(argv)
    try:
        manifest = build(args.output, as_of=args.as_of, state=args.state, boundaries=args.boundaries)
    except BuildError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"ERROR: P0b build failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    print(json.dumps({"as_of": manifest["as_of"], "quality": manifest["quality"]}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
