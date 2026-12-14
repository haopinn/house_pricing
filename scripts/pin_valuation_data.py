"""Read pin-investigation transactions and build private datasets for offline model evaluation.

Resale comes from pinned main.parquet releases; presale comes from the b main CSV inside local raw ZIPs.
Coordinates come only from committed MOA address/matched links (resale) or an optional official presale CSV.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import os
import re
import shutil
import sys
import tempfile
import zipfile
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

import polars as pl
from pyproj import Transformer

from scripts.geocode_moa_locations import STATE, read_snapshot, release_paths
from scripts.geocode_moa_parcels import xy
from scripts.moa_villages import BuildError
from scripts.prepare_lvr_parquet import _load_manifest, _load_schema_fields, _read_table_file, sha256_file

ROOT = Path(__file__).resolve().parents[1]
RAW_ROOT = ROOT / "data/raw/moi_lvr"
SCHEMA_VERSION = 1
MARKETS = ("resale", "presale")
COUNTIES = ("臺北市", "新北市")  # model training, presale points and /api/pin-investigation
# Every county of the main island, as in the village boundaries: the pin overview and the chat.
ALL_COUNTIES = (*COUNTIES, "基隆市", "桃園市", "新竹市", "新竹縣", "苗栗縣", "臺中市", "彰化縣", "南投縣", "雲林縣",
                "嘉義市", "嘉義縣", "臺南市", "高雄市", "屏東縣", "宜蘭縣", "花蓮縣", "臺東縣")
RESIDENTIAL = "住家用"
OBJECTS = {"房地(土地+建物)": False, "房地(土地+建物)+車位": True}  # object -> has parking
BUILDING_TYPES = {"住宅大樓(11層含以上有電梯)": "highrise", "華廈(10層含以下有電梯)": "midrise"}
CANCEL = "解約情形"  # the only known optional cancellation column
CANCEL_NONE = {"", "無", "否", "N"}  # explicit "not cancelled" values; anything else blocks the row
REMARK = "備註"
SPECIAL_NOTES = ("特殊關係", "親友", "親屬", "親等", "急買急賣", "債權", "債務", "抵償", "瑕疵", "漏水", "海砂",
                 "輻射", "非自然", "標讓售", "標售", "合建", "建商與地主", "都更", "未登記建物", "持分", "贈與",
                 "部分範圍")
PRICE_RANGE = {"resale": (2.0, 500.0), "presale": (2.0, 500.0), "rent": (0.01, 0.5)}  # 萬元/坪, rent per month; outside is a typing error
PING_SQM = 400 / 121
TAIPEI = timezone(timedelta(hours=8))
BBOX = (121.2, 24.4, 122.2, 25.4)  # west, south, east, north (WGS84) around 臺北市 and 新北市
_TO_3826 = Transformer.from_crs(4326, 3826, always_xy=True)
RESALE_REQUIRED = ("source_release_id", "source_row_id", "source_area_description", "交易標的", "主要用途",
                   "建物型態", "交易年月日", "編號", "總價元", "建物移轉總面積平方公尺", "車位總價元",
                   "車位移轉總面積平方公尺", "建築完成年月", "建物現況格局-房", "鄉鎮市區")
RENT_REQUIRED = ("source_release_id", "source_row_id", "source_area_description", "鄉鎮市區", "交易標的",
                 "建物型態", "主要用途", "租賃年月日", "建築完成年月", "建物總面積平方公尺", "建物現況格局-房",
                 "總額元", REMARK, "編號")
RENT_LEASE = ("出租型態", "租賃住宅服務")  # absent in three old releases, which then add no rents
RENT_OBJECTS = ("租賃房屋", "建物", "房地(土地+建物)")
RENT_USES = (RESIDENTIAL, "集合住宅")
RENT_WHOLE = "整棟(戶)出租"
SOCIAL_HOUSING = "社會住宅"
PRESALE_REQUIRED = (
    "交易標的", "主要用途", "建物型態", "交易年月日", "編號", "總價元",
    "建物移轉總面積平方公尺", "建物現況格局-房", "車位總價元", "車位移轉總面積平方公尺",
)
PRESALE_FILE = re.compile(r"[a-z]_lvr_land_b(?:_(land|park))?\.csv", re.IGNORECASE)
PRESALE_TABLES = {
    "main": ("schema-main-sale.csv", PRESALE_REQUIRED),
    "land": ("schema-land.csv", ("編號", "土地位置", "地號")),
    "park": ("schema-park.csv", ("編號", "車位價格", "車位面積平方公尺")),
}
PRESALE_HEADER = ["county", "record_id", "trade_date", "longitude", "latitude", "known_on", "project_key"]
COLUMN_TYPES = {
    "market": pl.String, "county": pl.String, "record_id": pl.String,
    "trade_date": pl.Date, "known_on": pl.Date, "building_type": pl.String,
    "area_ping": pl.Float64, "rooms": pl.Int64, "age_years": pl.Float64,
    "price_wan_ping": pl.Float64, "x": pl.Float64, "y": pl.Float64,
    "location_group": pl.String, "source_release_id": pl.String,
}


def unit_price_wan_ping(total_ntd, area_sqm, parking_ntd, parking_sqm) -> float | None:
    """Per-ping price (萬元/坪) from total and building area, net of parking; None when unverifiable.

    No parking requires 0/0. With parking both amounts must be positive. Official unit prices are not used.
    """
    try:
        values = [None if v is None else float(v) for v in (total_ntd, area_sqm, parking_ntd, parking_sqm)]
    except (TypeError, ValueError):
        return None
    result = _valuation(*values)
    return None if result is None else result[0]


def _valuation(total, area_sqm, parking_ntd, parking_sqm) -> tuple[float, float] | None:
    if any(v is None or not math.isfinite(v) for v in (total, area_sqm, parking_ntd, parking_sqm)):
        return None
    if parking_ntd == 0 and parking_sqm == 0:
        net_total, net_sqm = total, area_sqm
    elif parking_ntd > 0 and parking_sqm > 0:
        net_total, net_sqm = total - parking_ntd, area_sqm - parking_sqm
    else:
        return None
    if net_total <= 0 or net_sqm <= 0:
        return None
    ping = net_sqm / PING_SQM
    price = net_total / ping / 10000
    if not (math.isfinite(ping) and math.isfinite(price) and ping > 0 and price > 0):
        return None
    return price, ping


def roc_date(text: str) -> date | None:
    """Seven-digit ROC YYYMMDD (already stripped) to a date; anything else is None."""
    if not re.fullmatch(r"[0-9]{7}", text):
        return None
    try:
        return date(int(text[:3]) + 1911, int(text[3:5]), int(text[5:7]))
    except ValueError:
        return None


def age_years(completed: date | None, trade: date) -> float | None:
    """Completed years between building completion and trade date; None when unknown or negative."""
    if completed is None or completed > trade:
        return None
    return float(trade.year - completed.year - ((trade.month, trade.day) < (completed.month, completed.day)))


def _text(row: dict, name: str) -> str:
    value = row.get(name)
    return "" if value is None else str(value).strip()


def _number(text: str) -> float | None:
    cleaned = text.replace(",", "").strip()
    if not cleaned:
        return None
    try:
        value = float(cleaned)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def _parking(text: str, parking: bool) -> float | None:
    if not parking and text == "":
        return 0.0  # no-parking rows usually leave parking blank
    return _number(text)


def _int(text: str) -> int | None:
    return int(text) if re.fullmatch(r"[0-9]{1,3}", text) else None


def _county(description: str, counties: tuple[str, ...] = COUNTIES) -> str | None:
    text = description.strip().replace("台", "臺")
    for suffix in ("不動產買賣", "土地預售屋買賣", "停車場預售屋買賣", "預售屋買賣", "不動產租賃"):
        if text.endswith(suffix):
            text = text[: -len(suffix)]
            break
    return text if text in counties else None


def _in_bbox(longitude: float, latitude: float) -> bool:
    west, south, east, north = BBOX
    return math.isfinite(longitude) and math.isfinite(latitude) and west <= longitude <= east and south <= latitude <= north


def _metres(longitude: float, latitude: float) -> tuple[float, float]:
    """WGS84 to EPSG:3826 metres. `xy` only validates degrees; it does not project."""
    x, y = _TO_3826.transform(*xy((longitude, latitude)))
    if not (math.isfinite(x) and math.isfinite(y)):
        raise ValueError("non-finite projected coordinate")
    return float(x), float(y)


def _iso_date(text: str) -> date:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
        raise BuildError("Malformed date in presale points")
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise BuildError("Malformed date in presale points") from None


def _capture_date(sidecar: Path) -> date | None:
    """Conservative availability: the day the archive was captured (downloaded_at_utc), in Taipei time."""
    try:
        stamp = json.loads(sidecar.read_text(encoding="utf-8")).get("downloaded_at_utc")
        moment = datetime.fromisoformat(stamp)
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    if moment.tzinfo is None:
        return None
    return moment.astimezone(TAIPEI).date()


def _archive_meta(path: Path) -> tuple[str, date | None]:
    if not re.fullmatch(r"sha256-[a-f0-9]{64}\.zip", path.name):
        raise BuildError("Invalid raw archive name")
    release = path.stem
    if sha256_file(path) != release.removeprefix("sha256-"):
        raise BuildError("Raw archive checksum does not match its name")
    return release, _capture_date(path.with_suffix(".json"))


def _require(names, required, label: str) -> None:
    """Fail closed on missing required columns and on unrecognised cancellation-like columns."""
    missing = sorted(set(required) - set(names))
    if missing:
        raise BuildError(f"source schema fault in {label}: missing {missing}")
    if any("解約" in name and name != CANCEL for name in names):
        raise BuildError(f"source schema fault in {label}: unknown cancellation column")


def _matched_links(state: Path, bounds: tuple[float, float, float, float] | None = None
                   ) -> dict[tuple[str, str], tuple[float | None, float | None, float | None, str]]:
    """One committed read of address/matched links: (release, row) -> (lon, lat, checked_epoch, location_key)."""
    with read_snapshot(state) as db:
        tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if not {"locations", "source_links"} <= tables:
            return {}
        columns = {row[1] for row in db.execute("PRAGMA table_info(locations)")}
        epoch = "g.checked_epoch" if "checked_epoch" in columns else "NULL"
        box, params = "", ()
        if bounds is not None:
            west, south, east, north = bounds
            box = " AND g.longitude BETWEEN ? AND ? AND g.latitude BETWEEN ? AND ?"
            params = (west, east, south, north)
        rows = db.execute(f"""SELECT s.source_release_id, s.source_row_id, g.longitude, g.latitude, {epoch}, g.location_key
            FROM source_links s JOIN locations g ON g.location_key = s.location_key
            WHERE g.status = 'matched' AND g.method = 'address'{box}""", params).fetchall()
    links: dict[tuple[str, str], tuple[float | None, float | None, float | None, str]] = {}
    for release, row_id, longitude, latitude, epoch_value, key in rows:
        if (release, row_id) in links:
            raise BuildError("Duplicate geocode links")
        links[(release, row_id)] = (longitude, latitude, epoch_value, key)
    return links


def _resale_point(link, as_of: date) -> tuple | None:
    """(x, y, point_date, location_key) when the link has a valid time at or before as_of; else None."""
    if link is None:
        return None
    longitude, latitude, epoch, key = link
    if longitude is None or latitude is None or epoch is None:
        return None
    try:
        longitude, latitude = float(longitude), float(latitude)
        when = datetime.fromtimestamp(float(epoch), TAIPEI).date()
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    if not _in_bbox(longitude, latitude) or when > as_of:
        return None
    try:
        x, y = _metres(longitude, latitude)
    except (TypeError, ValueError, OverflowError):
        return None
    return x, y, when, key


def _presale_points(path: Path) -> tuple[dict, str]:
    """Official presale coordinates keyed by (county, record_id, trade_date) -> (x, y, known_on, project_key)."""
    try:
        payload = path.read_bytes()
        text = payload.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise BuildError("Presale points must be UTF-8") from None
    reader = csv.reader(io.StringIO(text, newline=""))
    if next(reader, None) != PRESALE_HEADER:
        raise BuildError("Malformed presale points header")
    points: dict[tuple[str, str, date], tuple] = {}
    for row in reader:
        if len(row) != len(PRESALE_HEADER):
            raise BuildError("Malformed presale points row")
        county, record_id, trade_text, longitude_text, latitude_text, known_text, project = (v.strip() for v in row)
        try:
            longitude, latitude = float(longitude_text), float(latitude_text)
        except ValueError:
            raise BuildError("Malformed presale coordinate") from None
        if county not in COUNTIES or not record_id or not project or not _in_bbox(longitude, latitude):
            raise BuildError("Invalid presale point row")
        key = (county, record_id, _iso_date(trade_text))
        try:
            value = (*_metres(longitude, latitude), _iso_date(known_text), project)
        except ValueError:
            raise BuildError("Invalid presale coordinate") from None
        if points.setdefault(key, value) != value:
            raise BuildError("Conflicting presale point for one key")
    return points, hashlib.sha256(payload).hexdigest()


def _presale_point(entry, as_of: date) -> tuple | None:
    if entry is None:
        return None
    x, y, known, project = entry
    return None if known > as_of else (x, y, known, project)


def _in_scope(frame: pl.DataFrame, counter: Counter, types: dict[str, str] = BUILDING_TYPES) -> pl.DataFrame:
    counter["source_rows"] += frame.height
    kept = frame.filter(
        pl.col("交易標的").str.strip_chars().is_in(list(OBJECTS))
        & (pl.col("主要用途").str.strip_chars() == RESIDENTIAL)
        & pl.col("建物型態").str.strip_chars().is_in(list(types))
    )
    counter["out_of_scope"] += frame.height - kept.height
    return kept


def _economics(row: dict, cand: dict, is_resale: bool, types: dict[str, str] = BUILDING_TYPES,
               require_age: bool = True) -> None:
    obj = _text(row, "交易標的")
    building = types.get(_text(row, "建物型態"))
    if obj not in OBJECTS or building is None:
        cand["reason"] = "out_of_scope"
        return
    parking = OBJECTS[obj]
    total = _number(_text(row, "總價元"))
    area_sqm = _number(_text(row, "建物移轉總面積平方公尺"))
    park_ntd = _parking(_text(row, "車位總價元"), parking)
    park_sqm = _parking(_text(row, "車位移轉總面積平方公尺"), parking)
    value = None
    if None not in (total, area_sqm, park_ntd, park_sqm):
        has_amounts = park_ntd > 0 and park_sqm > 0
        no_amounts = park_ntd == 0 and park_sqm == 0
        if has_amounts if parking else no_amounts:  # an object with parking must carry parking amounts
            value = _valuation(total, area_sqm, park_ntd, park_sqm)
    if value is None:
        cand["reason"] = "invalid_price"
        return
    price, area_ping = value
    completed = roc_date(_text(row, "建築完成年月"))
    age = age_years(completed, cand["trade_date"])
    if completed is not None and completed > cand["trade_date"]:
        cand["kind"] = "presale"
    if is_resale and require_age and age is None:
        cand["reason"] = "invalid_age"
        return
    rooms = _int(_text(row, "建物現況格局-房"))
    cand.update(building_type=building, object=obj, area_ping=area_ping, rooms=rooms,
                age_years=age, price_wan_ping=price, total_wan=total / 10000,
                signature=(cand["trade_date"], building, obj, total, area_sqm, park_ntd, park_sqm, rooms, age))


def _gate(record_id: str, trade: date | None, released: date | None, as_of: date) -> str | None:
    """First reason a row cannot be identified or dated; None when it can."""
    if not record_id:
        return "missing_record_id"
    if trade is None:
        return "invalid_date"
    if released is None:
        return "unknown_release_date"
    if trade > as_of or released > as_of:
        return "future"
    return None


def _candidate(row: dict, *, market: str, county: str, release: str, released: date | None, as_of: date,
               has_status: bool, types: dict[str, str] = BUILDING_TYPES, require_age: bool = True,
               clean: bool = False, historical_presale: bool = False) -> dict:
    """One in-scope source row. `reason` stays None only for a row that may enter valuation."""
    record_id = _text(row, "編號")
    trade = roc_date(_text(row, "交易年月日"))
    cand = {"market": market, "county": county, "town": _text(row, "鄉鎮市區").replace("台", "臺"),
            "release": release, "row_id": str(row["source_row_id"]),
            "record_id": record_id, "trade_date": trade, "released": released, "reason": None,
            "cancelled": False, "point": None, "signature": None, "building_type": None, "object": None,
            "area_ping": None, "rooms": None, "age_years": None, "price_wan_ping": None, "total_wan": None,
            "kind": market, "special": False}
    if clean:
        cand["special"] = any(note in _text(row, REMARK) for note in SPECIAL_NOTES)
    if market == "presale" and not has_status and not historical_presale:
        cand["reason"] = "no_status_column"  # older schema: cancellation status cannot be verified
    elif (gate := _gate(record_id, trade, released, as_of)) is not None:
        cand["reason"] = gate
    elif has_status and _text(row, CANCEL) not in CANCEL_NONE:
        cand["cancelled"] = True
        cand["reason"] = "cancelled"
    else:
        _economics(row, cand, is_resale=market == "resale", types=types, require_age=require_age)
        if clean and cand["reason"] is None:
            low, high = PRICE_RANGE[cand["kind"]]
            if cand["special"]:
                cand["reason"] = "special"
            elif not low <= cand["price_wan_ping"] <= high:
                cand["reason"] = "price_range"
    return cand


def _resale_candidates(path: Path, links: dict, released: dict, as_of: date, stats: dict,
                       types: dict[str, str] = BUILDING_TYPES,
                       counties: tuple[str, ...] = COUNTIES, require_age: bool = True,
                       clean: bool = False, *, market: str = "resale") -> list[dict]:
    release = path.parent.name
    try:
        fields = pl.read_parquet_schema(path)
    except (OSError, pl.exceptions.PolarsError):
        raise BuildError(f"source schema fault: unreadable {release}") from None
    required = RESALE_REQUIRED + ((REMARK,) if clean else ())
    if market == "presale":
        required = tuple(name for name in required if name != "建築完成年月")
    _require(fields, required, release)
    if any(fields[c] != pl.String for c in required):
        raise BuildError(f"source schema fault in {release}: required columns must be text")
    has_status = CANCEL in fields
    frame = pl.read_parquet(path, columns=list(required) + ([CANCEL] if has_status else []))
    kept = _in_scope(frame, stats[market], types)
    out = []
    for row in kept.iter_rows(named=True):
        county = _county(_text(row, "source_area_description"), counties)
        if county is None:
            stats[market]["out_of_county"] += 1
            continue
        cand = _candidate(row, market=market, county=county, release=release,
                          released=released.get(release), as_of=as_of, has_status=has_status, types=types,
                          require_age=require_age, clean=clean, historical_presale=market == "presale")
        cand["point"] = _resale_point(links.get((release, cand["row_id"])), as_of)
        out.append(cand)
    return out


def _rent_candidate(row: dict, *, county: str, release: str, released: date | None, as_of: date,
                    types: dict[str, str]) -> dict:
    """One in-scope lease as a rent per month: price in 萬元/坪 per month, same keys as `_candidate`."""
    record_id = _text(row, "編號")
    trade = roc_date(_text(row, "租賃年月日"))
    cand = {"market": "rent", "county": county, "town": _text(row, "鄉鎮市區").replace("台", "臺"),
            "release": release, "row_id": str(row["source_row_id"]), "record_id": record_id,
            "trade_date": trade, "released": released, "reason": _gate(record_id, trade, released, as_of),
            "cancelled": False, "point": None, "signature": None, "building_type": None,
            "object": _text(row, "交易標的"), "area_ping": None, "rooms": None, "age_years": None,
            "price_wan_ping": None, "total_wan": None, "kind": "rent",
            "special": any(note in _text(row, REMARK) for note in SPECIAL_NOTES)}
    if cand["reason"] is not None:
        return cand
    total = _number(_text(row, "總額元"))
    area_sqm = _number(_text(row, "建物總面積平方公尺"))
    if total is None or area_sqm is None or total <= 0 or area_sqm <= 0:
        cand["reason"] = "invalid_price"
        return cand
    area, total_wan = area_sqm / PING_SQM, total / 10000
    price = total_wan / area
    building = types.get(_text(row, "建物型態"), "other")
    rooms = _int(_text(row, "建物現況格局-房"))
    age = age_years(roc_date(_text(row, "建築完成年月")), trade)
    cand.update(building_type=building, area_ping=area, rooms=rooms, age_years=age, price_wan_ping=price,
                total_wan=total_wan, signature=(trade, building, total, area, rooms, age))
    low, high = PRICE_RANGE["rent"]
    if cand["special"]:
        cand["reason"] = "special"
    elif not low <= price <= high:
        cand["reason"] = "price_range"
    return cand


def _rent_candidates(path: Path, released: dict, as_of: date, stats: dict,
                     types: dict[str, str] = BUILDING_TYPES, counties: tuple[str, ...] = COUNTIES,
                     *, include_reported: bool = False) -> list[dict]:
    """Select verified whole-home leases and optionally retain other reported residential leases."""
    release = path.parent.name
    try:
        fields = pl.read_parquet_schema(path)
    except (OSError, pl.exceptions.PolarsError):
        raise BuildError(f"source schema fault: unreadable {release}") from None
    _require(fields, RENT_REQUIRED, release)
    has_lease_fields = all(column in fields for column in RENT_LEASE)
    if not has_lease_fields and not include_reported:
        return []
    required = RENT_REQUIRED + (RENT_LEASE if has_lease_fields else ())
    if any(fields[c] != pl.String for c in required):
        raise BuildError(f"source schema fault in {release}: required columns must be text")
    frame = pl.read_parquet(path, columns=list(required))
    counter = stats["rent"]
    counter["source_rows"] += frame.height
    cleaned = frame.with_columns(pl.all().fill_null("").str.strip_chars())
    whole = ((pl.col("出租型態") == RENT_WHOLE)
             & ~pl.col("租賃住宅服務").str.contains(SOCIAL_HOUSING, literal=True)) if has_lease_fields else pl.lit(False)
    kept = cleaned.filter(pl.col("交易標的").is_in(list(RENT_OBJECTS)) & pl.col("主要用途").is_in(list(RENT_USES)))
    kept = kept.with_columns((whole & pl.col("建物型態").is_in(list(types))).alias("verified_whole"))
    if not include_reported:
        kept = kept.filter("verified_whole")
    counter["out_of_scope"] += frame.height - kept.height
    out = []
    for row in kept.iter_rows(named=True):
        county = _county(_text(row, "source_area_description"), counties)
        if county is None:
            counter["out_of_county"] += 1
            continue
        cand = _rent_candidate(row, county=county, release=release, released=released.get(release),
                               as_of=as_of, types=types)
        if not row["verified_whole"]:
            cand["kind"] = "rent_reported"
        out.append(cand)
    return out


def _presale_candidates(path: Path, release: str, captured: date | None, points: dict, as_of: date,
                        stats: dict, counties: tuple[str, ...] = COUNTIES, clean: bool = False) -> list[dict]:
    out: list[dict] = []
    try:
        with zipfile.ZipFile(path) as archive:
            for item in _load_manifest(archive):
                match = PRESALE_FILE.fullmatch(item["name"])
                if match is None:
                    continue
                table = (match[1] or "main").lower()
                expected_schema, required = PRESALE_TABLES[table]
                county = _county(item["description"], counties)
                if county is None:
                    if table == "main":
                        stats["presale"]["out_of_county"] += 1
                    continue
                try:
                    if item["schema"].casefold() != expected_schema:
                        raise BuildError("unexpected presale schema")
                    fields = _load_schema_fields(archive, item["schema"])
                    _require(fields, required + ((REMARK,) if clean and table == "main" else ()), release)
                    frame = _read_table_file(archive, item["name"], fields, release, item["description"],
                                             datetime.now(timezone.utc).isoformat())
                except (BuildError, ValueError, StopIteration, KeyError, csv.Error):
                    stats["presale"]["quarantined_source_files"] += 1
                    stats["presale"][f"quarantined_{release}_{county}_{table}"] += 1
                    continue
                if table != "main":
                    # Keep the transaction grain. The main file already carries the parking totals.
                    stats["presale"][f"{table}_detail_rows"] += frame.height
                    continue
                kept = _in_scope(frame, stats["presale"])
                for row in kept.iter_rows(named=True):
                    cand = _candidate(row, market="presale", county=county, release=release, released=captured,
                                      as_of=as_of, has_status=CANCEL in fields, clean=clean)
                    cand["point"] = _presale_point(
                        points.get((county, cand["record_id"], cand["trade_date"])), as_of)
                    out.append(cand)
    except BuildError:
        raise
    except (StopIteration, KeyError, zipfile.BadZipFile, OSError) as error:
        raise BuildError(f"source archive fault in {release} ({type(error).__name__})") from None
    return out


def leave_out_special(rows: list[dict]) -> None:
    """A record flagged special in any row is left out of every row, so a later notice cannot be overlooked."""
    flagged = {(r["market"], r["county"], r["record_id"]) for r in rows if r["special"] and r["record_id"]}
    for r in rows:
        if r["reason"] is None and (r["market"], r["county"], r["record_id"]) in flagged:
            r["reason"] = "special"


def _select(candidates: list[dict]) -> None:
    """Decide duplicates per (market, county, record_id). Any cancelled member blocks the group; conflicts drop it."""
    groups: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
    for cand in candidates:
        if cand["reason"] in (None, "cancelled"):
            groups[(cand["market"], cand["county"], cand["record_id"])].append(cand)
    for members in groups.values():
        valid = [c for c in members if c["reason"] is None]
        blocked = None
        if any(c["cancelled"] for c in members):
            blocked = "cancelled"
        elif len({c["signature"] for c in valid}) > 1:
            blocked = "conflict"
        if blocked:
            for c in valid:
                c["reason"] = blocked
            continue
        ranked = sorted(valid, key=lambda c: (
            c["kind"] == "rent_reported", c["point"] is None, max(c["released"], c["point"][2]) if c["point"] else c["released"],
            c["release"], c["row_id"],
        ))
        for c in ranked[1:]:
            c["reason"] = "duplicate"


def _frame(rows: list[dict]) -> pl.DataFrame:
    columns: dict[str, list] = {name: [] for name in COLUMN_TYPES}
    for c in rows:
        known, x, y, group = c["released"], None, None, None
        if c["point"] is not None:
            x, y, when, key = c["point"]
            known = max(known, when)
            if c["market"] == "resale":
                key = f"{round(x)},{round(y)}"
            group = hashlib.sha256(f"pin-group\0{c['market']}\0{key}".encode()).hexdigest()
        values = {"market": c["market"], "county": c["county"], "record_id": c["record_id"],
                  "trade_date": c["trade_date"], "known_on": known, "building_type": c["building_type"],
                  "area_ping": c["area_ping"], "rooms": c["rooms"], "age_years": c["age_years"],
                  "price_wan_ping": c["price_wan_ping"], "x": x, "y": y, "location_group": group,
                  "source_release_id": c["release"]}
        for name in COLUMN_TYPES:
            columns[name].append(values[name])
    return pl.DataFrame(columns, schema=COLUMN_TYPES)


def _archive_index(archives) -> dict[str, tuple[Path, date | None]]:
    index = {}
    for path in map(Path, archives):
        release, captured = _archive_meta(path)
        if release in index:
            raise BuildError("Duplicate raw archive release")
        index[release] = (path, captured)
    return index


def live_transactions(mains, archives, state: Path, presale_points: Path | None = None):
    """Cache immutable prices by day. Read points in the request scope, without writing a serving dataset."""
    archives = tuple(archives)
    mains = tuple(mains)

    @lru_cache(maxsize=1)
    def source_index():
        return _archive_index(archives)

    @lru_cache(maxsize=2)
    def prices(market: str, today: date) -> dict:
        index = source_index()
        stats = {market: Counter()}
        if market == "resale":
            released = {release: captured for release, (_, captured) in index.items()}
            rows = [row for path in mains for row in _resale_candidates(path, {}, released, today, stats)]
        else:
            rows = [row for release, (path, captured) in index.items()
                    for row in _presale_candidates(path, release, captured, {}, today, stats)]
        _select(rows)
        # Preserve alternate occurrences until the query has read which ones are positioned.
        valid = [row for row in rows if row["reason"] in (None, "duplicate")]
        if market == "resale":
            return {(row["release"], row["row_id"]): (row,) for row in valid}
        result = defaultdict(list)
        for row in valid:
            result[(row["county"], row["record_id"], row["trade_date"])].append(row)
        return result

    def read(market: str, today: date, bounds: tuple[float, float, float, float]) -> pl.DataFrame:
        if market == "presale" and presale_points is None:
            return _frame([])
        candidates = prices(market, today)
        if market == "resale":
            locations = _matched_links(state, bounds)
            locate = _resale_point
        else:
            locations, _ = _presale_points(presale_points)
            locate = _presale_point
        rows = []
        for key, location in locations.items():
            source_rows = candidates.get(key)
            if source_rows and (point := locate(location, today)) is not None:
                rows.extend({**row, "point": point, "reason": None} for row in source_rows)
        _select(rows)
        return _frame(sorted((row for row in rows if row["reason"] is None),
                             key=lambda row: (row["release"], row["row_id"])))

    return read


def _publish(destination: Path, frame: pl.DataFrame, manifest: dict) -> dict:
    """Write into a sibling staging directory, verify by read-back, then rename into a reserved new path."""
    staging = Path(tempfile.mkdtemp(prefix=f".{destination.name}.", dir=destination.parent))
    reserved = False
    try:
        os.chmod(staging, 0o700)
        target = staging / "transactions.parquet"
        frame.write_parquet(target, compression="zstd")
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
            raise BuildError("Output directory already exists") from None
        reserved = True
        os.rename(staging, destination)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        if reserved:
            destination.rmdir()
        raise
    return manifest


def build_dataset(destination, mains, archives, state, as_of: date, presale_points=None) -> dict:
    """Write transactions.parquet and manifest.json into a new private directory. Reads only; never downloads."""
    destination = Path(destination)
    if destination.exists() or destination.is_symlink():
        raise BuildError("Output directory already exists")
    if not destination.parent.is_dir():
        raise BuildError("Output parent directory does not exist")
    mains = [Path(p) for p in mains]
    if not mains or any(p.name != "main.parquet" or not re.fullmatch(r"sha256-[a-f0-9]{64}", p.parent.name)
                        for p in mains) or len({p.parent.name for p in mains}) != len(mains):
        raise BuildError("Expected a nonempty set of unique LVR release main.parquet files")

    archive_meta = _archive_index(archives)
    released = {release: captured for release, (_path, captured) in archive_meta.items()}
    points, points_sha = _presale_points(Path(presale_points)) if presale_points is not None else ({}, None)

    links = _matched_links(Path(state))
    stats = {market: Counter() for market in MARKETS}
    candidates: list[dict] = []
    for path in mains:
        candidates += _resale_candidates(path, links, released, as_of, stats)
    for release, (path, captured) in archive_meta.items():
        candidates += _presale_candidates(path, release, captured, points, as_of, stats)

    _select(candidates)
    for cand in candidates:
        stats[cand["market"]][cand["reason"] or "output"] += 1
        if cand["reason"] is None and cand["point"] is not None:
            stats[cand["market"]]["located"] += 1
    winners = sorted((c for c in candidates if c["reason"] is None),
                     key=lambda c: (c["market"], c["release"], c["row_id"]))
    frame = _frame(winners)

    sources = [{"market": "resale", "source_release_id": p.parent.name,
                "available_on": released[p.parent.name].isoformat() if released.get(p.parent.name) else None}
               for p in mains]
    sources += [{"market": "presale", "source_release_id": release,
                 "available_on": captured.isoformat() if captured else None}
                for release, (_path, captured) in sorted(archive_meta.items())]
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "as_of": as_of.isoformat(),
        "output_rows": frame.height,
        "sources": {
            "releases": sorted(sources, key=lambda s: (s["market"], s["source_release_id"])),
            "presale_points_sha256": points_sha,
            "presale_points": len(points),
            "location_links": "address/matched",
            "availability": "resale and presale: raw archive capture date (downloaded_at_utc); point: checked_epoch",
        },
        "quality": {m: {k: v for k, v in sorted(stats[m].items())} for m in MARKETS},
    }
    return _publish(destination, frame, manifest)


def raw_archives() -> list[Path]:
    return sorted(RAW_ROOT.rglob("sha256-*.zip")) if RAW_ROOT.is_dir() else []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    build = sub.add_parser("build")
    build.add_argument("--output", type=Path, required=True)
    build.add_argument("--presale-points", type=Path, default=None)
    build.add_argument("--as-of", type=date.fromisoformat, default=None)
    args = parser.parse_args(argv)
    as_of = args.as_of or datetime.now(TAIPEI).date()
    try:
        manifest = build_dataset(args.output, release_paths(), raw_archives(), STATE, as_of, args.presale_points)
    except BuildError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    except Exception as error:
        print(f"ERROR: pin data build failed ({type(error).__name__})", file=sys.stderr)
        return 1
    print(json.dumps({"as_of": manifest["as_of"], "output_rows": manifest["output_rows"],
                      "quality": manifest["quality"]}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
