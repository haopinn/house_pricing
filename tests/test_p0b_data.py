import hashlib
import json
import sqlite3
import tempfile
from contextlib import closing
from datetime import date
from pathlib import Path

import polars as pl
import pytest
from hypothesis import given, settings, strategies as st

pytest.importorskip("duckdb")
gpd = pytest.importorskip("geopandas")
pytest.importorskip("pyarrow")
box = pytest.importorskip("shapely.geometry").box
pyproj = pytest.importorskip("pyproj")

import scripts.p0b_data as builder  # noqa: E402

AS_OF = date(2026, 12, 3)
COLUMNS = ("source_release_id", "source_row_id", "source_area_description", "鄉鎮市區",
           "交易標的", "交易年月日", "單價元平方公尺", "編號")
TO_WGS84 = pyproj.Transformer.from_crs(3826, 4326, always_xy=True)
P_V1 = (250050, 2770050)     # inside 1000101001 (named, 中正區 仁愛里)
P_V2 = (250250, 2770050)     # inside 1000102001 (same name, other code)
P_UNNAMED = (250450, 2770050)
P_OVERLAP = (250675, 2770050)  # inside two named villages
P_NONE = (250850, 2770050)   # inside no polygon


def wgs(x, y):
    lon, lat = TO_WGS84.transform(x, y)
    return float(lon), float(lat)


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def row(release, row_id, *, area="臺北市不動產買賣", town="中正區", kind="房地(土地+建物)",
        roc="1110115", price="100", record=None):
    return {"source_release_id": release, "source_row_id": row_id, "source_area_description": area,
            "鄉鎮市區": town, "交易標的": kind, "交易年月日": roc, "單價元平方公尺": price,
            "編號": record or f"{release}-{row_id}"}


def boundary(root: Path) -> Path:
    root.mkdir()
    spec = [
        ("1000101001", "臺北市", "中正區", "仁愛里", 250000),
        ("1000102001", "臺北市", "大同區", "仁愛里", 250200),
        ("1000103001", "臺北市", "中正區", "", 250400),          # unnamed polygon
        ("1000104001", "臺北市", "中山區", "甲里", 250600),
        ("1000105001", "臺北市", "中山區", "乙里", 250650),      # overlaps 甲里
        ("1000106001", "金門縣", "金城鎮", "丙里", 250900),      # excluded county
    ]
    gdf = gpd.GeoDataFrame({
        "VILLCODE": [s[0] for s in spec], "COUNTYNAME": [s[1] for s in spec],
        "TOWNNAME": [s[2] for s in spec], "VILLNAME": [s[3] for s in spec],
    }, geometry=[box(x, 2770000, x + 100, 2770100) for *_, x in spec], crs="EPSG:3826")
    path = root / "villages-epsg3826.parquet"
    gdf.to_parquet(path)
    (root / "manifest.json").write_text(json.dumps({"files": {path.name: sha(path)}}), encoding="utf-8")
    return path


def geocode(path: Path, links) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE request_gate (id INTEGER PRIMARY KEY);
            CREATE TABLE source_links (source_release_id TEXT, source_row_id TEXT, location_key TEXT,
                PRIMARY KEY (source_release_id, source_row_id));
            CREATE TABLE locations (location_key TEXT PRIMARY KEY, method TEXT, status TEXT,
                longitude REAL, latitude REAL, checked_epoch REAL);
        """)
        for number, (release_id, row_id, lon, lat) in enumerate(links):
            key = f"k{number}"
            db.execute("INSERT INTO locations VALUES (?, 'address', 'matched', ?, ?, 1)", (key, lon, lat))
            db.execute("INSERT INTO source_links VALUES (?, ?, ?)", (release_id, row_id, key))


def world(tmp_path: Path, releases):
    """releases: {release_id: [(row, point_or_None)]}; points are EPSG:3826 coordinates."""
    boundary_path = boundary(tmp_path / "boundary")
    state = tmp_path / "state.sqlite3"
    mains, links = [], []
    for release_id, items in releases.items():
        directory = tmp_path / "releases" / release_id
        directory.mkdir(parents=True)
        path = directory / "main.parquet"
        pl.DataFrame([r for r, _ in items], schema={c: pl.String for c in COLUMNS}).write_parquet(path)
        mains.append(path)
        links += [(release_id, r["source_row_id"], *wgs(*point)) for r, point in items if point is not None]
    geocode(state, links)
    return boundary_path, state, mains


def test_range_exclusions_and_geography_are_counted_separately(tmp_path):
    rows = [
        (row("rel1", "a"), P_V1),
        (row("rel1", "b", town="大同區"), P_V2),
        (row("rel1", "c"), P_UNNAMED),
        (row("rel1", "d"), P_OVERLAP),
        (row("rel1", "e"), None),
        (row("rel1", "f"), P_NONE),
        (row("rel1", "g", roc="1151301"), P_V1),              # invalid date
        (row("rel1", "h", kind="土地"), P_V1),                # not real estate
        (row("rel1", "i", roc="1091231"), P_V1),              # 2020: out of period
        (row("rel1", "j", roc="1160101"), P_V1),              # 2027: out of period
        (row("rel1", "k", roc="1151204"), P_V1),              # after as_of: future
        (row("rel1", "l", price="abc"), P_V1),                # invalid price
        (row("rel1", "m", price="0"), P_V1),                  # invalid price
        (row("rel1", "n", area=""), P_V1),                    # missing area
        (row("rel1", "o", area="金門縣不動產買賣"), P_V1),     # excluded county
        (row("rel1", "p", area="台北市不動產買賣", town="大同區", roc="1151203", price="1,200"), None),
    ]
    boundary_path, state, mains = world(tmp_path, {"rel1": rows})
    manifest = builder.build(tmp_path / "out", as_of=AS_OF, state=state, boundaries=boundary_path, releases=mains)
    quality = manifest["quality"]
    assert quality["source_rows"] == 16
    assert quality["source_eligible"] == 7
    assert quality["exclusions"] == {"invalid_date": 1, "not_real_estate": 1, "out_of_period": 2,
                                     "invalid_price": 2, "missing_area": 1, "excluded_area": 1}
    assert quality["future"] == 1
    assert quality["exact_duplicates"] == 0 and quality["conflicts"] == {"groups": 0, "rows": 0}
    assert quality["output_rows"] == 7
    assert quality["villages"] == 4
    assert quality["assignment"] == {"assigned": 2, "unlocated": 2, "no_hit": 1, "multiple": 1, "unnamed": 1}

    tx = pl.read_parquet(tmp_path / "out" / "transactions.parquet")
    assigned = tx.filter(pl.col("status") == "assigned")
    assert set(assigned["village_code"]) == {"1000101001", "1000102001"}
    assert tx.filter(pl.col("status") != "assigned")["village_code"].null_count() == 5
    assert sorted(tx["price"].to_list()) == [100.0] * 6 + [1200.0]


def test_exact_duplicates_collapse_and_conflicts_are_dropped(tmp_path):
    releases = {
        "rel1": [(row("rel1", "x1", record="R-dup"), P_V1), (row("rel1", "x2", record="R-conflict"), P_V2)],
        "rel2": [(row("rel2", "x1", record="R-dup"), P_V1),
                 (row("rel2", "x2", record="R-conflict", price="999"), P_V2)],
    }
    boundary_path, state, mains = world(tmp_path, releases)
    manifest = builder.build(tmp_path / "out", as_of=AS_OF, state=state, boundaries=boundary_path, releases=mains)
    quality = manifest["quality"]
    assert quality["source_eligible"] == 4
    assert quality["exact_duplicates"] == 1
    assert quality["conflicts"] == {"groups": 1, "rows": 2}
    assert quality["output_rows"] == 1
    assert quality["assignment"]["assigned"] == 1


def test_manifest_hashes_and_outputs_are_immutable(tmp_path):
    releases = {"rel1": [(row("rel1", "a"), P_V1), (row("rel1", "b", town="大同區"), P_V2)]}
    boundary_path, state, mains = world(tmp_path, releases)
    out = tmp_path / "out"
    manifest = builder.build(out, as_of=AS_OF, state=state, boundaries=boundary_path, releases=mains)

    on_disk = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert on_disk == manifest
    assert manifest["as_of"] == "2026-12-03" and manifest["boundary_version"] == "2026-08-17"
    assert manifest["boundary_sha256"] == sha(boundary_path)
    assert manifest["releases"] == {"rel1": sha(mains[0])}
    assert manifest["files"] == {name: sha(out / name) for name in ("transactions.parquet", "villages.parquet")}
    assert list(pl.read_parquet_schema(out / "transactions.parquet")) == list(builder.TX_SCHEMA)

    before = (out / "transactions.parquet").read_bytes()
    with pytest.raises(builder.BuildError, match="already exists"):
        builder.build(out, as_of=AS_OF, state=state, boundaries=boundary_path, releases=mains)
    assert (out / "transactions.parquet").read_bytes() == before

    boundary_path.write_bytes(b"tampered")
    with pytest.raises(builder.BuildError, match="Boundary SHA-256"):
        builder.build(tmp_path / "out2", as_of=AS_OF, state=state, boundaries=boundary_path, releases=mains)
    assert not (tmp_path / "out2").exists()


def test_guishan_island_is_cut_but_the_mainland_piece_stays(tmp_path):
    def square(lon, lat):
        x, y = TO_WGS84.transform(lon, lat, direction="INVERSE")
        return box(x, y, x + 100, y + 100)

    island, mainland = square(121.95, 24.843), square(121.899, 24.942)
    path = tmp_path / "villages.parquet"
    gpd.GeoDataFrame({
        "VILLCODE": ["10002040024", "x"], "COUNTYNAME": ["宜蘭縣"] * 2, "TOWNNAME": ["頭城鎮"] * 2,
        "VILLNAME": ["龜山里", ""],
    }, geometry=[island.union(mainland), island], crs="EPSG:3826").to_parquet(path)
    villages, unnamed, _ = builder.load_villages(path)
    assert [v["code"] for v in villages] == ["10002040024"] and unnamed == []
    assert villages[0]["metric"].equals(mainland)


RECORD_POOL = ("R-1", "R-2", "R-3")  # small pool, so records repeat within and across releases
PRICE_POOL = ("100", "200")          # a repeat with the other price is a conflict
POINT_POOL = (None, P_V1, P_V2)
BUSINESS = ("鄉鎮市區", "交易標的", "交易年月日", "單價元平方公尺", "編號")


@st.composite
def lvr_releases(draw):
    """{release: [(row, point_or_None)]} for 2-3 releases; each release has at least one row."""
    releases = {}
    for index in range(draw(st.integers(2, 3))):
        release = f"rel{index + 1}"
        items = []
        for position in range(draw(st.integers(1, 5))):
            record = draw(st.sampled_from((*RECORD_POOL, "")))
            item = row(release, f"r{position}", price=draw(st.sampled_from(PRICE_POOL)), record=record or None)
            if not record:
                item["編號"] = ""  # blank record id: the group falls back to release plus row
            items.append((item, draw(st.sampled_from(POINT_POOL))))
        releases[release] = items
    return releases


def expected_quality(releases):
    """Exact duplicates, conflicts and output rows counted in Python from the generated rows."""
    groups = {}
    for release, items in releases.items():
        for item, _point in items:
            # The county is fixed in this generator, so the record id alone identifies a group.
            key = ("R", item["編號"]) if item["編號"] else ("K", release, item["source_row_id"])
            groups.setdefault(key, []).append((release, item))
    conflict_groups = conflict_rows = kept = 0
    partitions = set()
    for key, members in groups.items():
        sources = {release for release, _ in members}
        variants = {tuple(item[c] for c in BUSINESS) for _, item in members}
        if len(sources) > 1 and (len(members) > len(sources) or len(variants) > 1):
            conflict_groups += 1
            conflict_rows += len(members)
            continue
        for release, item in members:
            kept += 1
            partitions.add(key if len(sources) > 1 else ("K", release, item["source_row_id"]))
    return {"exact_duplicates": kept - len(partitions), "conflicts": {"groups": conflict_groups, "rows": conflict_rows},
            "output_rows": len(partitions)}


@settings(deadline=None, max_examples=10)
@given(lvr_releases(), st.data())
def test_release_order_never_changes_the_build(releases, data):
    names = list(releases)
    order = data.draw(st.permutations(names), label="release order")
    expected = expected_quality(releases)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        boundary_path, state, mains = world(root, releases)
        by_name = dict(zip(names, mains))
        built = builder.build(root / "in-order", as_of=AS_OF, state=state, boundaries=boundary_path, releases=mains)
        shuffled = builder.build(root / "shuffled", as_of=AS_OF, state=state, boundaries=boundary_path,
                                 releases=[by_name[name] for name in order])

        quality = built["quality"]
        assert shuffled["quality"] == quality
        assert quality["exact_duplicates"] == expected["exact_duplicates"]
        assert quality["conflicts"] == expected["conflicts"]
        assert quality["output_rows"] == expected["output_rows"]

        keys = ["source_release_id", "source_row_id"]
        first = pl.read_parquet(root / "in-order" / "transactions.parquet").sort(keys)
        second = pl.read_parquet(root / "shuffled" / "transactions.parquet").sort(keys)
        assert first.equals(second)
