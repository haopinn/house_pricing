"""Build P0b village-coded transactions and WGS84 village polygons from pinned inputs."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import duckdb
import polars as pl

from scripts.geocode_moa_locations import STATE, read_snapshot, release_paths
from scripts.geocode_moa_parcels import xy
from scripts.p0a_data import digest

ROOT = Path(__file__).resolve().parents[1]
BOUNDARY = ROOT / "data/reference/nlsc/village_boundaries/1150817-39a62d1208a8/villages-epsg3826.parquet"
BOUNDARY_VERSION = "2026-08-17"
SCHEMA_VERSION = 1
YEARS = (2022, 2026)
REAL_ESTATE = "房地(土地+建物)"
TAIPEI = timezone(timedelta(hours=8))
DISPLAY_TOLERANCE_M = 20.0
COORD_GRID = 1e-6
EXCLUDED_COUNTIES = ("金門縣", "澎湖縣", "連江縣")
EXCLUDED_TOWNS = (("臺東縣", "蘭嶼鄉"), ("臺東縣", "綠島鄉"), ("屏東縣", "琉球鄉"))
# 龜山島 shares 頭城鎮龜山里 with a mainland piece, so cut it by lon/lat box, not by village.
GUISHAN_ISLAND_BBOX = (121.90, 24.80, 122.00, 24.88)
LINEAGE = {"source_release_id", "source_file", "source_row_number", "source_row_id",
           "source_area_description", "parser_version", "ingested_at_utc"}
REQUIRED = {"source_release_id", "source_row_id", "source_area_description", "鄉鎮市區",
            "交易標的", "交易年月日", "單價元平方公尺", "編號"}
EXCLUSION_REASONS = ("invalid_date", "not_real_estate", "out_of_period", "invalid_price", "missing_area", "excluded_area")
STATUSES = ("assigned", "unlocated", "no_hit", "multiple", "unnamed")
TX_SCHEMA = {"source_release_id": pl.String, "source_row_id": pl.String, "county": pl.String, "town": pl.String,
             "year": pl.Int32, "price": pl.Float64, "longitude": pl.Float64, "latitude": pl.Float64,
             "village_code": pl.String, "status": pl.String}
VILLAGE_SCHEMA = {"village_code": pl.String, "county": pl.String, "town": pl.String, "name": pl.String,
                  "geojson": pl.String, "min_lon": pl.Float64, "min_lat": pl.Float64,
                  "max_lon": pl.Float64, "max_lat": pl.Float64}


class BuildError(ValueError):
    """Fail-closed problem. Messages never include source addresses or transaction values."""


def _text(value) -> str:
    return "" if value is None else str(value).strip()


def _norm(value) -> str:
    return _text(value).replace("台", "臺")


def excluded_area(county: str, town: str) -> bool:
    return county in EXCLUDED_COUNTIES or (county, town) in EXCLUDED_TOWNS


def _sql_excluded() -> str:
    counties = ", ".join(f"'{c}'" for c in EXCLUDED_COUNTIES)
    towns = " OR ".join(f"(county = '{c}' AND town = '{t}')" for c, t in EXCLUDED_TOWNS)
    return f"county IN ({counties}) OR {towns}"


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def taipei_today() -> date:
    return datetime.now(TAIPEI).date()


def _manifest_digest(path: Path) -> str:
    """Return the SHA-256 that the adjacent manifest.json records for this file."""
    try:
        manifest = json.loads((path.parent / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise BuildError("Boundary manifest is missing or unreadable") from None
    files = manifest.get("files", manifest) if isinstance(manifest, dict) else None
    if isinstance(files, list):
        files = {e.get("name", e.get("file", e.get("path"))): e for e in files if isinstance(e, dict)}
    value = files.get(path.name) if isinstance(files, dict) else None
    if isinstance(value, dict):
        value = value.get("sha256")
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
        raise BuildError("Boundary manifest has no SHA-256 for the main layer")
    return value


def verify_boundary(path: Path) -> str:
    if not path.is_file():
        raise BuildError("Boundary GeoParquet is missing")
    sha = digest(path)
    if sha != _manifest_digest(path):
        raise BuildError("Boundary SHA-256 does not match its manifest")
    return sha


def _covers(tree, points):
    import numpy as np
    if tree is None or len(points) == 0:
        return np.zeros((2, 0), dtype=np.intp)
    return tree.query(points, predicate="covered_by")


def load_villages(path: Path) -> tuple[list[dict], list, object]:
    """Return named villages (metric + WGS84 display polygons), unnamed polygons and the layer CRS."""
    import geopandas as gpd
    import shapely

    gdf = gpd.read_parquet(path)
    crs = gdf.crs
    if crs is None or not crs.is_projected:
        raise BuildError("Boundary layer lacks a projected embedded CRS")
    if not {"VILLCODE", "VILLNAME", "TOWNNAME", "COUNTYNAME"} <= set(gdf.columns):
        raise BuildError("Boundary layer lacks required village fields")
    island = gpd.GeoSeries([shapely.box(*GUISHAN_ISLAND_BBOX)], crs=4326).to_crs(crs).iloc[0]
    named: dict[str, dict] = {}
    unnamed: list = []
    labels = gdf[["VILLCODE", "VILLNAME", "TOWNNAME", "COUNTYNAME"]].fillna("")
    for code, name, town, county, geom in zip(labels["VILLCODE"], labels["VILLNAME"], labels["TOWNNAME"],
                                              labels["COUNTYNAME"], gdf.geometry):
        county_n, town_n = _norm(county), _norm(town)
        if excluded_area(county_n, town_n):
            continue
        if geom is None or geom.is_empty:
            raise BuildError("Boundary feature has no geometry")
        if geom.intersects(island):
            geom = geom.difference(island)
            if geom.is_empty:
                continue
        code_n = _text(code)
        if not code_n:
            raise BuildError("Boundary feature lacks a village code")
        name_n = _text(name)
        if not name_n:
            unnamed.append(geom if geom.is_valid else shapely.make_valid(geom))
            continue
        entry = named.setdefault(code_n, {"county": county_n, "town": town_n, "name": name_n, "geoms": []})
        if (entry["county"], entry["town"], entry["name"]) != (county_n, town_n, name_n):
            raise BuildError("Village code maps to conflicting names")
        entry["geoms"].append(geom)

    villages = []
    for code in sorted(named):
        entry = named[code]
        metric = shapely.union_all(entry["geoms"])
        if not metric.is_valid:
            metric = shapely.make_valid(metric)
        display = shapely.simplify(metric, DISPLAY_TOLERANCE_M, preserve_topology=True)
        villages.append({"code": code, "county": entry["county"], "town": entry["town"], "name": entry["name"],
                         "metric": metric, "display_metric": display})
    if not villages:
        return villages, unnamed, crs

    wgs = gpd.GeoSeries([v["display_metric"] for v in villages], crs=crs).to_crs(4326)
    for village, geom in zip(villages, wgs):
        geom = shapely.set_precision(geom, COORD_GRID)
        if not geom.is_valid:
            geom = shapely.make_valid(geom)
        if geom.geom_type == "GeometryCollection":
            geom = shapely.union_all([p for p in geom.geoms if p.geom_type in ("Polygon", "MultiPolygon")])
        if geom.is_empty or geom.geom_type not in ("Polygon", "MultiPolygon") or not geom.is_valid:
            raise BuildError("Could not build a valid display polygon")
        village["display"] = geom
    return villages, unnamed, crs


def assign(longitude, latitude, villages: list[dict], unnamed: list, crs) -> tuple:
    """Return village_code and status arrays. Points use the layer's original metric CRS."""
    import numpy as np
    import shapely
    from pyproj import Transformer
    from shapely import STRtree

    located = np.flatnonzero(~np.isnan(longitude) & ~np.isnan(latitude))
    x, y = Transformer.from_crs(4326, crs, always_xy=True).transform(longitude[located], latitude[located])
    points = shapely.points(np.asarray(x, dtype=float), np.asarray(y, dtype=float))
    named_tree = STRtree([v["metric"] for v in villages]) if villages else None
    unnamed_tree = STRtree(unnamed) if unnamed else None
    named_hits = _covers(named_tree, points)
    unnamed_hits = _covers(unnamed_tree, points)
    n_named = np.bincount(named_hits[0], minlength=len(points))
    n_unnamed = np.bincount(unnamed_hits[0], minlength=len(points))
    codes = np.array([v["code"] for v in villages], dtype=object)
    single = np.full(len(points), None, dtype=object)
    single[named_hits[0]] = codes[named_hits[1]]
    hit_count = n_named + n_unnamed
    assigned = (n_named == 1) & (hit_count == 1)
    located_status = np.where(assigned, "assigned",
                              np.where(hit_count > 1, "multiple",
                                       np.where(n_unnamed > 0, "unnamed", "no_hit")))
    status = np.full(len(longitude), "unlocated", dtype=object)
    village = np.full(len(longitude), None, dtype=object)
    status[located] = located_status
    village[located] = np.where(assigned, single, None)
    return village, status


def _matched_geocodes(state: Path, releases: list[str]) -> list[tuple[str, str, float, float]]:
    """One read transaction over the private geocode state; only address/matched coordinates."""
    rows = []
    with read_snapshot(state) as db:
        for release in releases:
            for row_id, method, status, lon, lat in db.execute(
                    """SELECT l.source_row_id, g.method, g.status, g.longitude, g.latitude
                       FROM source_links l LEFT JOIN locations g ON l.location_key = g.location_key
                       WHERE l.source_release_id = ?""", (release,)).fetchall():
                if method != "address" or status != "matched":
                    continue
                try:
                    lon_f, lat_f = xy((lon, lat))
                except (TypeError, ValueError, OverflowError):
                    raise BuildError("Invalid matched coordinate in geocode state") from None
                rows.append((release, row_id, lon_f, lat_f))
    return rows


def _transactions(mains: list[Path], as_of: date, state: Path) -> tuple[dict, pl.DataFrame]:
    if not mains or any(p.name != "main.parquet" for p in mains):
        raise BuildError("Transaction inputs must be main.parquet files")
    paths = {str(p.resolve()): p.parent.name for p in mains}
    if len(set(paths.values())) != len(mains):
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

    with duckdb.connect() as db:
        db.read_parquet(list(paths), filename=True).create_view("raw")
        if set(db.execute("SELECT DISTINCT filename, source_release_id FROM raw").fetchall()) != set(paths.items()):
            raise BuildError("Transaction file must contain exactly its release")
        if db.execute("SELECT EXISTS (SELECT 1 FROM raw WHERE source_row_id IS NULL OR source_row_id = '')").fetchone()[0]:
            raise BuildError("Missing transaction key")
        if db.execute("SELECT EXISTS (SELECT 1 FROM raw GROUP BY source_release_id, source_row_id HAVING count(*) > 1)").fetchone()[0]:
            raise BuildError("Duplicate transaction keys")
        source_rows = db.execute("SELECT count(*) FROM raw").fetchone()[0]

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
        reasons = dict(db.execute("SELECT reason, count(*) FROM scored GROUP BY reason").fetchall())

        geo = _matched_geocodes(state, list(paths.values()))
        db.execute("CREATE TEMP TABLE geo (source_release_id VARCHAR, source_row_id VARCHAR, longitude DOUBLE, latitude DOUBLE)")
        if geo:
            db.executemany("INSERT INTO geo VALUES (?, ?, ?, ?)", geo)
        if db.execute("SELECT EXISTS (SELECT 1 FROM geo GROUP BY source_release_id, source_row_id HAVING count(*) > 1)").fetchone()[0]:
            raise BuildError("Duplicate geocode links")

        db.execute("""CREATE TEMP TABLE eligible AS SELECT s.*, g.longitude, g.latitude,
            CASE WHEN s.record_id IS NULL THEN 'K' || s.source_release_id || chr(31) || s.source_row_id
                 ELSE 'R' || s.county || chr(31) || s.record_id END AS gid
            FROM scored s LEFT JOIN geo g USING (source_release_id, source_row_id)
            WHERE s.reason = 'eligible'""")
        db.execute("""CREATE TEMP TABLE gstats AS SELECT gid, count(*) AS n,
            count(DISTINCT source_release_id) AS releases, count(DISTINCT business_hash) AS variants
            FROM eligible GROUP BY gid""")
        conflict = "releases > 1 AND (releases < n OR variants > 1)"
        conflict_rows, conflict_groups = db.execute(
            f"SELECT count(*), count(DISTINCT gid) FROM eligible JOIN gstats USING (gid) WHERE {conflict}").fetchone()
        db.execute(f"""CREATE TEMP TABLE resolved AS SELECT e.*, row_number() OVER (PARTITION BY
            CASE WHEN s.releases > 1 THEN e.gid ELSE 'K' || e.source_release_id || chr(31) || e.source_row_id END
            ORDER BY (e.longitude IS NOT NULL) DESC, e.source_release_id, e.source_row_id) AS rn
            FROM eligible e JOIN gstats s USING (gid) WHERE NOT ({conflict})""")
        exact_duplicates = db.execute("SELECT count(*) FROM resolved WHERE rn > 1").fetchone()[0]
        records = db.execute("""SELECT source_release_id, source_row_id, county, town, year(trade_date) AS year,
            price, longitude, latitude FROM resolved WHERE rn = 1
            ORDER BY source_release_id, source_row_id""").fetchall()
        frame = pl.DataFrame(records, schema={k: TX_SCHEMA[k] for k in list(TX_SCHEMA)[:8]}, orient="row")

    counts = {
        "source_rows": source_rows,
        "source_eligible": reasons.get("eligible", 0),
        "exclusions": {r: reasons.get(r, 0) for r in EXCLUSION_REASONS},
        "future": reasons.get("future", 0),
        "exact_duplicates": exact_duplicates,
        "conflicts": {"groups": conflict_groups, "rows": conflict_rows},
    }
    return counts, frame


def _village_table(villages: list[dict]) -> pl.DataFrame:
    from shapely.geometry import mapping

    records = []
    for v in villages:
        geom = v["display"]
        min_lon, min_lat, max_lon, max_lat = geom.bounds
        records.append({
            "village_code": v["code"], "county": v["county"], "town": v["town"], "name": v["name"],
            "geojson": json.dumps(mapping(geom), ensure_ascii=False, separators=(",", ":")),
            "min_lon": min_lon, "min_lat": min_lat, "max_lon": max_lon, "max_lat": max_lat,
        })
    return pl.DataFrame(records, schema=VILLAGE_SCHEMA)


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
    """Write transactions.parquet, villages.parquet and manifest.json into a new private directory."""
    output = Path(output)
    as_of = as_of or taipei_today()
    mains = [Path(p) for p in (release_paths() if releases is None else releases)]
    boundaries = Path(boundaries)
    if output.exists() or output.is_symlink():
        raise BuildError("Output directory already exists")
    if not output.parent.is_dir():
        raise BuildError("Output parent directory does not exist")

    boundary_sha = verify_boundary(boundaries)
    villages, unnamed, crs = load_villages(boundaries)
    counts, frame = _transactions(mains, as_of, Path(state))
    release_hashes = {p.parent.name: digest(p) for p in mains}

    village, status = assign(frame["longitude"].fill_null(float("nan")).to_numpy(),
                             frame["latitude"].fill_null(float("nan")).to_numpy(), villages, unnamed, crs)
    tx = frame.select(
        "source_release_id", "source_row_id", "county", "town",
        pl.col("year").cast(pl.Int32), pl.col("price").cast(pl.Float64),
        pl.col("longitude").cast(pl.Float64), pl.col("latitude").cast(pl.Float64),
    ).with_columns(pl.Series("village_code", village.tolist(), dtype=pl.String),
                   pl.Series("status", status.tolist(), dtype=pl.String)).select(list(TX_SCHEMA)).cast(TX_SCHEMA)
    vt = _village_table(villages)

    quality = {
        **counts,
        "output_rows": tx.height,
        "villages": vt.height,
        "assignment": {s: tx.filter(pl.col("status") == s).height for s in STATUSES},
    }
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "as_of": as_of.isoformat(),
        "boundary_version": BOUNDARY_VERSION,
        "boundary_sha256": boundary_sha,
        "releases": release_hashes,
        "quality": quality,
    }
    return _write(output, {"transactions.parquet": tx, "villages.parquet": vt}, manifest)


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
