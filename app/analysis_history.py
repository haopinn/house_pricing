"""Read the approved 2017-2022 history inputs (the Silver build matches their addresses to existing MOA points)."""
from __future__ import annotations

import json
from pathlib import Path

from scripts.geocode_moa_locations import SOURCE_ROOT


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
