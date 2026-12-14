"""Read approved history inputs and join exact historical addresses to existing local matches."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import polars as pl

from scripts.geocode_moa_locations import SOURCE_ROOT, classify, district_places, in_district, location_key, read_snapshot
from scripts.pin_valuation_data import TAIPEI, _county, ALL_COUNTIES, _TO_3826


def history_inputs(manifest: Path) -> tuple[list[Path], list[Path], list[Path]]:
    data = json.loads(manifest.read_text(encoding="utf-8"))
    if set(data) != {"sales", "presale", "rent"}:
        raise ValueError("unexpected history manifest markets")
    paths = []
    root = SOURCE_ROOT.resolve()
    for market in ("sales", "presale", "rent"):
        sources = [(root / relative).resolve() for relative in data[market]]
        if (not sources or len(set(sources)) != len(sources)
                or any(not p.is_relative_to(root) or p.name != "main.parquet" or not p.is_file() for p in sources)):
            raise ValueError(f"invalid or missing history input for {market}")
        paths.append(sources)
    return tuple(paths)


def matched_history_points(paths, state: Path, boundary, today, schema) -> pl.DataFrame:
    """Only reuse still-current, district-checked, exact building matches. No writes to the queue."""
    with read_snapshot(state) as db:
        existing = db.execute("""
            SELECT g.location_key, g.query, g.longitude, g.latitude, g.checked_epoch, v.village_code, v.status
            FROM locations AS g JOIN location_villages AS v USING (location_key)
            WHERE g.status = 'matched' AND g.method = 'address' AND v.status = 'assigned'
              AND v.boundary_sha256 = ? AND g.longitude = v.longitude AND g.latitude = v.latitude
              AND g.checked_epoch IS NOT NULL
            """, (boundary.sha,)).fetchall()
    places = district_places(boundary.villages)
    lookup = {key: (lon, lat) for key, address, lon, lat, epoch, code, status in existing
              if datetime.fromtimestamp(epoch, TAIPEI).date() <= today and in_district(address, code, status, places)}
    matches = []
    columns = ("source_release_id", "source_row_id", "土地位置建物門牌", "source_area_description", "鄉鎮市區")
    for path in paths:
        frame = pl.read_parquet(path, columns=columns)
        for release, row, raw, area, district in frame.iter_rows():
            county = _county(area or "", ALL_COUNTIES)
            if county is None:
                continue
            kind, address = classify(raw, county, district)
            if kind == "address" and (point := lookup.get(location_key(kind, address))) is not None:
                matches.append((release, row, *point))
    if not matches:
        return pl.DataFrame(schema=schema)
    releases, rows, lons, lats = zip(*matches)
    x, y = _TO_3826.transform(lons, lats)
    return pl.DataFrame(dict(release=releases, row_id=rows, x=x, y=y), schema=schema)
