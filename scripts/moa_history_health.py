"""Read-only progress and geometry checks for the MOA history service."""
from __future__ import annotations

import json
import sqlite3
from collections import Counter
from contextlib import closing
from itertools import pairwise
from math import ceil, fsum
from pathlib import Path
from time import time

from .geocode_moa_parcels import CACHE_PATH, VERSION, WKID, xy


def polygon_ok(version, wkid, x, y, raw) -> bool:
    if (version, wkid) != (VERSION, WKID):
        return False
    try:
        xy((x, y))
        rings = json.loads(raw)["rings"]
        if not isinstance(rings, list) or not rings:
            return False
        for ring in rings:
            if not isinstance(ring, list) or len(ring) < 4:
                return False
            points = [xy(point) for point in ring]
            if points[0] != points[-1] or len(set(points)) < 3:
                return False
            x0, y0 = points[0]
            if fsum((ax - x0) * (by - y0) - (bx - x0) * (ay - y0)
                    for (ax, ay), (bx, by) in pairwise(points)) == 0:
                return False
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return False
    return True


def cache_report(path: Path, now: float) -> str:
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("BEGIN")
        total = db.execute("SELECT COUNT(*) FROM parcels").fetchone()[0]
        retry, failures, blocked, in_flight = db.execute(
            "SELECT retry_at, failures, blocked, in_flight FROM gate WHERE singleton=1"
        ).fetchone()
        # shortcut: check the latest checkpoints; use a separate offline audit for the full history.
        rows = db.execute("""SELECT status, requested_version, wkid, x, y, arcgis_polygon, checked_epoch
                            FROM parcels ORDER BY rowid DESC LIMIT 50""").fetchall()

    counts = Counter(row[0] for row in rows)
    checked = counts["matched"]
    healthy = sum(polygon_ok(*row[1:6]) for row in rows if row[0] == "matched")
    latest = f"{max(0, now - rows[0][-1]):.0f}s ago" if rows else "none yet"
    outcomes = " ".join(f"{status}={counts[status]}" for status in ("matched", "no_match", "review", "rejected"))
    other = len(rows) - sum(counts[status] for status in ("matched", "no_match", "review", "rejected"))
    geometry = f"{healthy}/{checked} passed; {checked - healthy} flagged" if checked else "no matched polygons to check"
    return "\n".join((
        f"Checkpoints: {total:,} | latest: {latest}",
        f"API gate: in_flight={in_flight} failures={failures} retry_in={ceil(max(0, retry - now))}s "
        f"access_blocked={'yes' if blocked else 'no'}",
        f"Recent {len(rows)} outcomes: {outcomes} other={other}",
        f"Recent polygon structure: {geometry}",
    ))


if __name__ == "__main__":
    try:
        print(cache_report(CACHE_PATH, time()))
    except sqlite3.Error as exc:
        raise SystemExit(f"Could not read the MOA cache: {exc}") from None
