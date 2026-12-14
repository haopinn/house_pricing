"""Convert one validated MOI sales ZIP snapshot into release-scoped Parquet."""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import tempfile
import zipfile
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import polars as pl

from scripts.download_lvr_sales import DEFAULT_OUTPUT_DIR, canonical_header, validate_archive

DEFAULT_PARQUET_ROOT = Path("data/parquet/moi_lvr/sales")
# Rent stays out of the sales tree: sales readers glob sales*/ and expect the four sales tables.
DEFAULT_RENT_ROOT = Path("data/parquet/moi_lvr/rent")
PARSER_VERSION = "0.1.0"
TABLE_SCHEMA = {
    "main": "schema-main.csv",
    "build": "schema-build.csv",
    "land": "schema-land.csv",
    "park": "schema-park.csv",
}
TABLE_FILES = {"main": "main.parquet", "build": "build.parquet", "land": "land.parquet", "park": "park.parquet"}
COHORTS = {
    # Regular resale (買賣) files; presale (_b) and rent (_c) never match this pattern.
    "sales": (r"[a-z]_lvr_land_a(?:_(?:build|land|park))?\.csv", TABLE_SCHEMA, TABLE_FILES),
    "sales_main": (r"[a-z]_lvr_land_a\.csv", {"main": "schema-main.csv"}, {"main": "main.parquet"}),
    "presale": (r"[a-z]_lvr_land_b\.csv", {"main": "schema-main-sale.csv"}, {"main": "main.parquet"}),
    # Rent (租賃) main table only.
    "rent": (r"[a-z]_lvr_land_c\.csv", {"main": "schema-main-rent.csv"}, {"main": "main.parquet"}),
}
RESERVED_COLUMNS = {
    "source_release_id",
    "source_file",
    "source_row_number",
    "source_row_id",
    "source_area_description",
    "parser_version",
    "ingested_at_utc",
}


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _table_type(filename: str) -> str:
    stem = Path(filename).stem.casefold()
    for kind in ("build", "land", "park"):
        if stem.endswith(f"_{kind}"):
            return kind
    return "main"


def _is_cohort_file(filename: str, file_regex: str) -> bool:
    return re.fullmatch(file_regex, Path(filename).name, flags=re.IGNORECASE) is not None


def _load_manifest(archive: zipfile.ZipFile) -> list[dict[str, str]]:
    manifest_name = next(
        name for name in archive.namelist()
        if Path(name).name.casefold() == "manifest.csv"
    )
    reader = csv.DictReader(io.StringIO(archive.read(manifest_name).decode("utf-8-sig"), newline=""))
    fields = {name.strip().casefold(): name for name in (reader.fieldnames or [])}
    if "name" not in fields:
        raise ValueError("validated archive Manifest unexpectedly lacks a name field")
    name_col = fields["name"]
    description_col = fields.get("description")
    return [
        {
            "name": (row.get(name_col) or "").strip(),
            "schema": (row.get(fields.get("schema")) or "").strip() if fields.get("schema") else "",
            "description": (row.get(description_col) or "").strip() if description_col else "",
        }
        for row in reader
    ]


def _load_schema_fields(archive: zipfile.ZipFile, schema_filename: str) -> list[str]:
    member = next(
        name for name in archive.namelist()
        if Path(name).name.casefold() == schema_filename.casefold()
    )
    reader = csv.DictReader(io.StringIO(archive.read(member).decode("utf-8-sig"), newline=""))
    fields = {name.strip().casefold(): name for name in (reader.fieldnames or [])}
    return [(row.get(fields["name"]) or "").strip() for row in reader]


def _read_table_file(
    archive: zipfile.ZipFile,
    filename: str,
    schema_fields: list[str],
    source_release_id: str,
    description: str,
    ingested_at_utc: str,
    skipped: list[int] | None = None,
) -> pl.DataFrame:
    if RESERVED_COLUMNS.intersection(schema_fields):
        raise ValueError(f"source schema collides with generated lineage columns: {filename}")
    member = next(name for name in archive.namelist() if Path(name).name.casefold() == filename.casefold())
    records: list[list[str]] = []
    row_numbers: list[int] = []
    with archive.open(member) as binary:
        reader = csv.reader(io.TextIOWrapper(binary, encoding="utf-8-sig", newline=""))
        header = next(reader)
        _english_header = next(reader)  # second line is the English alias header, not a data row
        # Some historical presale files omit the trailing project name from their own schema.
        if (re.fullmatch(r"[a-z]_lvr_land_b\.csv", filename, re.I)
                and schema_fields[-1:] == ["建案名稱"] and header == schema_fields[:-1]):
            schema_fields = schema_fields[:-1]
        if canonical_header(header) != canonical_header(schema_fields):
            raise ValueError(f"source header changed after validation: {filename}")
        if len(_english_header) != len(header):
            raise ValueError(f"{filename} has mismatched header widths")
        schema_fields = canonical_header(schema_fields)
        for record_number, row in enumerate(reader, start=1):
            if len(row) != len(header):
                if skipped is not None:
                    skipped.append(record_number)
                    continue
                raise ValueError(f"{filename} record {record_number} has an unexpected number of fields")
            records.append(row)
            row_numbers.append(record_number)

    frame = pl.DataFrame(
        records,
        schema={name: pl.String for name in schema_fields},
        orient="row",
    )
    source_file = Path(filename).name
    return frame.with_columns(
        pl.lit(source_release_id).alias("source_release_id"),
        pl.lit(source_file).alias("source_file"),
        pl.Series("source_row_number", row_numbers, dtype=pl.UInt32),
        pl.Series(
            "source_row_id",
            [f"{source_file}:{number}" for number in row_numbers],
            dtype=pl.String,
        ),
        pl.lit(description).alias("source_area_description"),
        pl.lit(PARSER_VERSION).alias("parser_version"),
        pl.lit(ingested_at_utc).alias("ingested_at_utc"),
    )


def _verify_existing(output_dir: Path, source_sha256: str, cohort: str) -> dict[str, Any]:
    manifest_path = output_dir / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"existing Parquet release manifest is unreadable: {manifest_path}") from exc
    if manifest.get("source_sha256") != source_sha256:
        raise RuntimeError(f"existing Parquet release has a different source hash: {output_dir}")
    # Releases written before the cohort field existed are all sales; one ZIP must not serve two cohorts.
    if manifest.get("cohort", "sales") != cohort:
        raise RuntimeError(f"existing Parquet release has a different cohort: {output_dir}")
    for table, record in manifest.get("tables", {}).items():
        parquet_path = output_dir / record["file"]
        if not parquet_path.is_file() or sha256_file(parquet_path) != record.get("sha256"):
            raise RuntimeError(f"existing Parquet file is missing or corrupt: {parquet_path}")
    return {"status": "unchanged", "output_dir": str(output_dir), "manifest": manifest}


def convert_archive_to_parquet(
    archive_path: Path,
    parquet_root: Path | None = None,
    cohort: str = "sales",
) -> dict[str, Any]:
    """Validate the ZIP, convert each Manifest CSV to a typed-string Parquet table."""
    if cohort not in COHORTS:
        raise ValueError(f"unknown cohort {cohort!r}; expected one of {sorted(COHORTS)}")
    file_regex, table_schema, table_files = COHORTS[cohort]
    archive_path = Path(archive_path)
    source_sha256 = sha256_file(archive_path)
    source_release_id = f"sha256-{source_sha256}"
    default_root = {"sales": DEFAULT_PARQUET_ROOT, "rent": DEFAULT_RENT_ROOT}.get(
        cohort, DEFAULT_PARQUET_ROOT.with_name(cohort))
    parquet_root = Path(parquet_root or default_root)
    parquet_root.mkdir(parents=True, exist_ok=True)
    output_dir = parquet_root / source_release_id
    if output_dir.exists():
        return _verify_existing(output_dir, source_sha256, cohort)

    with archive_path.open("rb") as archive_file:
        archive_summary = validate_archive(archive_file, regular_sales_only=True, sales_main_only=cohort != "sales")

    staging_dir = Path(tempfile.mkdtemp(prefix=f".{source_release_id}.", dir=parquet_root))
    try:
        frames: dict[str, list[pl.DataFrame]] = defaultdict(list)
        schemas: dict[str, list[str]] = {}
        table_sources: dict[str, list[str]] = defaultdict(list)
        quarantined: dict[str, list[int] | str] = {}
        with zipfile.ZipFile(archive_path) as archive:
            manifest_rows = _load_manifest(archive)
            for table, schema_filename in table_schema.items():
                schemas[table] = _load_schema_fields(archive, schema_filename)

            ingested_at_utc = datetime.now(timezone.utc).isoformat()
            for item in manifest_rows:
                filename = item["name"]
                if Path(filename).suffix.casefold() != ".csv" or not _is_cohort_file(filename, file_regex):
                    continue
                table = _table_type(filename)
                expected_schema = table_schema[table]
                if item["schema"].casefold() != expected_schema.casefold():
                    raise ValueError(
                        f"{cohort} file {filename!r} references {item['schema']!r}; "
                        f"expected {expected_schema!r}"
                    )
                skipped = [] if cohort == "presale" else None
                try:
                    frame = _read_table_file(
                        archive, filename, schemas[table], source_release_id, item["description"],
                        ingested_at_utc, skipped,
                    )
                except csv.Error:
                    if skipped is None:
                        raise
                    quarantined[filename] = "unreadable_csv"
                    continue
                if skipped:
                    quarantined[filename] = skipped
                frames[table].append(frame)
                table_sources[table].append(filename)

        table_manifest: dict[str, Any] = {}
        for table, parquet_filename in table_files.items():
            table_frames = frames.get(table, [])
            if not table_frames:
                raise ValueError(f"no source CSV files found for required table {table!r}")
            combined = pl.concat(table_frames, how="vertical")
            parquet_path = staging_dir / parquet_filename
            combined.write_parquet(parquet_path, compression="zstd", statistics=True)
            # Read back the artifact so the manifest describes persisted contents.
            persisted = pl.read_parquet(parquet_path)
            table_manifest[table] = {
                "file": parquet_filename,
                "rows": persisted.height,
                "columns": persisted.columns,
                "source_files": sorted(table_sources[table]),
                "bytes": parquet_path.stat().st_size,
                "sha256": sha256_file(parquet_path),
            }

        release_manifest = {
            "source_release_id": source_release_id,
            "source_archive": archive_path.name,
            "source_sha256": source_sha256,
            "parser_version": PARSER_VERSION,
            "cohort": cohort,
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "archive_validation": archive_summary,
            "tables": table_manifest,
            "quarantined": quarantined,
        }
        (staging_dir / "manifest.json").write_text(
            json.dumps(release_manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(staging_dir, output_dir)
        return {"status": "created", "output_dir": str(output_dir), "manifest": release_manifest}
    except Exception:
        if staging_dir.exists():
            import shutil
            shutil.rmtree(staging_dir, ignore_errors=True)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, help="validated source ZIP; defaults to the newest local ZIP")
    parser.add_argument("--parquet-root", type=Path, help="defaults to the cohort's own root")
    parser.add_argument("--cohort", choices=list(COHORTS), default="sales")
    args = parser.parse_args(argv)
    archive_path = args.archive
    if archive_path is None:
        candidates = sorted(DEFAULT_OUTPUT_DIR.glob("sha256-*.zip"), key=lambda path: path.stat().st_mtime)
        if not candidates:
            parser.error("no local source ZIP; run scripts/download_lvr_sales.py first or pass --archive")
        archive_path = candidates[-1]
    result = convert_archive_to_parquet(archive_path, args.parquet_root, cohort=args.cohort)
    manifest = result["manifest"]
    print(f"status: {result['status']}")
    print(f"release: {manifest['source_release_id']}")
    print(f"output: {result['output_dir']}")
    for table, info in manifest["tables"].items():
        print(f"{table}: {info['rows']} rows, {len(info['columns'])} columns, {info['bytes']} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
