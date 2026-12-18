"""Run download -> Parquet snapshot -> DuckDB/dbt build for MOI sales data."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from scripts.download_lvr_sales import DEFAULT_OUTPUT_DIR, download_latest
from scripts.prepare_lvr_parquet import DEFAULT_PARQUET_ROOT, convert_archive_to_parquet

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DBT_PROJECT_DIR = PROJECT_ROOT / "dbt"
DEFAULT_WAREHOUSE = PROJECT_ROOT / "data/warehouse/house_pricing.duckdb"


def run_dbt_build(
    parquet_dir: Path,
    warehouse_path: Path = DEFAULT_WAREHOUSE,
    dbt_project_dir: Path = DBT_PROJECT_DIR,
) -> None:
    """Run dbt debug and build with a temporary, machine-local DuckDB profile."""
    dbt_executable = shutil.which("dbt")
    if dbt_executable is None:
        raise RuntimeError("dbt executable is unavailable; run this command through `uv run`")

    parquet_dir = Path(parquet_dir).resolve()
    warehouse_path = Path(warehouse_path).resolve()
    warehouse_path.parent.mkdir(parents=True, exist_ok=True)
    dbt_project_dir = Path(dbt_project_dir).resolve()
    profile_name = "house_pricing"
    profile = {
        profile_name: {
            "target": "local",
            "outputs": {
                "local": {
                    "type": "duckdb",
                    "path": warehouse_path.as_posix(),
                    "schema": "main",
                    "threads": 1,
                }
            },
        }
    }
    with tempfile.TemporaryDirectory(prefix="house-pricing-dbt-profile-") as profile_dir_name:
        profile_dir = Path(profile_dir_name)
        (profile_dir / "profiles.yml").write_text(
            _as_yaml_profile(profile), encoding="utf-8"
        )
        env = os.environ.copy()
        env["LVR_PARQUET_DIR"] = parquet_dir.as_posix()
        common = [
            dbt_executable,
            "--project-dir",
            str(dbt_project_dir),
            "--profiles-dir",
            str(profile_dir),
        ]
        subprocess.run([*common[:1], "debug", *common[1:]], cwd=PROJECT_ROOT, env=env, check=True)
        subprocess.run([*common[:1], "build", "--exclude", "tag:silver", *common[1:]], cwd=PROJECT_ROOT, env=env, check=True)


def _as_yaml_profile(profile: dict[str, Any]) -> str:
    # JSON quoted scalars are valid YAML strings and safely preserve paths.
    name, content = next(iter(profile.items()))
    target = content["target"]
    output_name, output = next(iter(content["outputs"].items()))
    return "\n".join(
        [
            f"{name}:",
            f"  target: {target}",
            "  outputs:",
            f"    {output_name}:",
            f"      type: {output['type']}",
            f"      path: {json.dumps(output['path'])}",
            f"      schema: {output['schema']}",
            f"      threads: {output['threads']}",
            "",
        ]
    )


def run_pipeline(
    *,
    archive_path: Path | None = None,
    download_dir: Path = DEFAULT_OUTPUT_DIR,
    parquet_root: Path = DEFAULT_PARQUET_ROOT,
    warehouse_path: Path = DEFAULT_WAREHOUSE,
) -> dict[str, Any]:
    if archive_path is None:
        download_result = download_latest(output_dir=download_dir)
        archive_path = Path(download_result["archive_path"])
    else:
        archive_path = Path(archive_path)
        download_result = None

    parquet_result = convert_archive_to_parquet(archive_path, parquet_root)
    run_dbt_build(Path(parquet_result["output_dir"]), warehouse_path)
    return {
        "download": download_result,
        "parquet": parquet_result,
        "warehouse_path": str(Path(warehouse_path).resolve()),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, help="use an existing ZIP instead of downloading latest")
    parser.add_argument("--download-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--parquet-root", type=Path, default=DEFAULT_PARQUET_ROOT)
    parser.add_argument("--warehouse", type=Path, default=DEFAULT_WAREHOUSE)
    args = parser.parse_args(argv)
    try:
        result = run_pipeline(
            archive_path=args.archive,
            download_dir=args.download_dir,
            parquet_root=args.parquet_root,
            warehouse_path=args.warehouse,
        )
    except subprocess.CalledProcessError as exc:
        print(f"ERROR: command failed with exit code {exc.returncode}: {exc.cmd}", file=sys.stderr)
        return exc.returncode or 1
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    parquet = result["parquet"]
    if result["download"] is not None:
        print(f"download: {result['download']['status']}")
    print(f"Parquet status: {parquet['status']}")
    print(f"release: {parquet['manifest']['source_release_id']}")
    print(f"Parquet: {parquet['output_dir']}")
    print(f"DuckDB: {result['warehouse_path']}")
    print("dbt debug and dbt build: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
