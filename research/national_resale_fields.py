"""LVR fields and eligible resale covariates for the national snapshot."""
from collections import Counter
from datetime import date
import math
import re

import polars as pl
from pyproj import Transformer

from scripts.geocode_moa_parcels import xy

RESIDENTIAL = "住家用"
OBJECTS = {"房地(土地+建物)": False, "房地(土地+建物)+車位": True}  # object -> has parking
BUILDING_TYPES = {"住宅大樓(11層含以上有電梯)": "highrise", "華廈(10層含以下有電梯)": "midrise"}
CANCEL = "解約情形"  # the only known optional cancellation column
CANCEL_NONE = {"", "無", "否", "N"}  # explicit "not cancelled" values; anything else blocks the row
PING_SQM = 400 / 121
_TO_3826 = Transformer.from_crs(4326, 3826, always_xy=True)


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


def _metres(longitude: float, latitude: float) -> tuple[float, float]:
    """WGS84 to EPSG:3826 metres. `xy` only validates degrees; it does not project."""
    x, y = _TO_3826.transform(*xy((longitude, latitude)))
    if not (math.isfinite(x) and math.isfinite(y)):
        raise ValueError("non-finite projected coordinate")
    return float(x), float(y)


def _in_scope(frame: pl.DataFrame, counter: Counter) -> pl.DataFrame:
    counter["source_rows"] += frame.height
    kept = frame.filter(
        pl.col("交易標的").str.strip_chars().is_in(list(OBJECTS))
        & (pl.col("主要用途").str.strip_chars() == RESIDENTIAL)
        & pl.col("建物型態").str.strip_chars().is_in(list(BUILDING_TYPES))
    )
    counter["out_of_scope"] += frame.height - kept.height
    return kept


def _economics(row: dict, cand: dict) -> None:
    obj = _text(row, "交易標的")
    building = BUILDING_TYPES.get(_text(row, "建物型態"))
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
    age = age_years(roc_date(_text(row, "建築完成年月")), cand["trade_date"])
    if age is None:
        cand["reason"] = "invalid_age"
        return
    rooms = _int(_text(row, "建物現況格局-房"))
    cand.update(building_type=building, object=obj, area_ping=area_ping, rooms=rooms,
                age_years=age, price_wan_ping=price,
                signature=(cand["trade_date"], building, obj, total, area_sqm, park_ntd, park_sqm, rooms, age))
