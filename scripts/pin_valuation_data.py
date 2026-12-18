"""Shared LVR helpers: release capture dates, the text parsing the deal details use, and the source contract constants.

The deal book itself (cleaning, de-duplication, points) is the Silver dbt build: scripts/build_silver.py.
"""
from __future__ import annotations

import json
import math
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from pyproj import Transformer

from scripts.moa_villages import BuildError
from scripts.prepare_lvr_parquet import sha256_file

ROOT = Path(__file__).resolve().parents[1]
RAW_ROOT = ROOT / "data/raw/moi_lvr"
COUNTIES = ("臺北市", "新北市")  # the Ridge model's backtest counties
# Every county of the main island, as in the village boundaries: the pin overview and the chat.
ALL_COUNTIES = (*COUNTIES, "基隆市", "桃園市", "新竹市", "新竹縣", "苗栗縣", "臺中市", "彰化縣", "南投縣", "雲林縣",
                "嘉義市", "嘉義縣", "臺南市", "高雄市", "屏東縣", "宜蘭縣", "花蓮縣", "臺東縣")
BUILDING_TYPES = {"住宅大樓(11層含以上有電梯)": "highrise", "華廈(10層含以下有電梯)": "midrise"}
CANCEL = "解約情形"  # the only known optional cancellation column
REMARK = "備註"
PRICE_RANGE = {"resale": (2.0, 500.0), "presale": (2.0, 500.0), "rent": (0.01, 0.5)}  # 萬元/坪, rent per month; outside is a typing error
PING_SQM = 400 / 121
TAIPEI = timezone(timedelta(hours=8))
_TO_3826 = Transformer.from_crs(4326, 3826, always_xy=True)
# The columns the Silver build requires of a release file (it fails closed without them).
RESALE_REQUIRED = ("source_release_id", "source_row_id", "source_area_description", "交易標的", "主要用途",
                   "建物型態", "交易年月日", "編號", "總價元", "建物移轉總面積平方公尺", "車位總價元",
                   "車位移轉總面積平方公尺", "建築完成年月", "建物現況格局-房", "鄉鎮市區")
RENT_REQUIRED = ("source_release_id", "source_row_id", "source_area_description", "鄉鎮市區", "交易標的",
                 "建物型態", "主要用途", "租賃年月日", "建築完成年月", "建物總面積平方公尺", "建物現況格局-房",
                 "總額元", REMARK, "編號")
RENT_LEASE = ("出租型態", "租賃住宅服務")  # absent in three old releases, which then add no verified leases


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


def _county(description: str, counties: tuple[str, ...] = ALL_COUNTIES) -> str | None:
    text = description.strip().replace("台", "臺")
    for suffix in ("不動產買賣", "土地預售屋買賣", "停車場預售屋買賣", "預售屋買賣", "不動產租賃"):
        if text.endswith(suffix):
            text = text[: -len(suffix)]
            break
    return text if text in counties else None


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


def _archive_index(archives) -> dict[str, tuple[Path, date | None]]:
    index = {}
    for path in map(Path, archives):
        release, captured = _archive_meta(path)
        if release in index:
            raise BuildError("Duplicate raw archive release")
        index[release] = (path, captured)
    return index


def raw_archives() -> list[Path]:
    return sorted(RAW_ROOT.rglob("sha256-*.zip")) if RAW_ROOT.is_dir() else []
