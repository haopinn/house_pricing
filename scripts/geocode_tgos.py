"""Rate-limited pilot for the authorized TGOS v4.0 address-matching API."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import sqlite3
import sys
import time
import unicodedata
import xml.etree.ElementTree as ET
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

ENDPOINT = "https://addr.tgos.tw/AddrWS/v40/QueryAddr.asmx/QueryAddr"
CRS = "EPSG:3826"
PROFILE = "tgos-v40-3826-strict-v1"
DEFAULT_DB = Path("data/geocoding/tgos.sqlite3")
MIN_INTERVAL = 3.0
DEFAULT_LIMIT = 50
MAX_RESPONSE = 256 * 1024


class PilotError(Exception):
    """A safe, address- and credential-free error message."""


class ServicePause(PilotError):
    def __init__(self, status: int, retry_after: str | None):
        super().__init__(f"TGOS HTTP {status}; stopped without retrying")
        self.retry_after = retry_after


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# NFKC again recomposes marks left behind after removing spaces, so the result is idempotent.
def normalize_address(address: str) -> str:
    return unicodedata.normalize("NFKC", "".join(unicodedata.normalize("NFKC", address).split()))


def address_key(address: str) -> str:
    return hashlib.sha256(f"{PROFILE}\0{normalize_address(address)}".encode()).hexdigest()


def read_queue(path: Path) -> tuple[int, dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = csv.DictReader(stream, strict=True)
        if rows.fieldnames is None or rows.fieldnames.count("address") != 1:
            raise PilotError("Input CSV must have exactly one column named address (extra columns are not sent)")
        count = 0
        unique: dict[str, str] = {}
        for row in rows:
            count += 1
            address = normalize_address(row["address"] or "")
            if not address or len(address) > 256 or any(not c.isprintable() for c in address):
                raise PilotError(f"Invalid address at CSV row {count + 1}; use a nonempty, reviewed address")
            unique.setdefault(address_key(address), address)
    return count, unique


def parse_response(body: bytes) -> tuple[str, float | None, float | None]:
    """Accept only one exact match in the requested CRS; never log the raw response."""
    try:
        text = body.decode("utf-8-sig").strip()
        if text.startswith("<"):
            if "<!DOCTYPE" in text:
                raise ValueError("unexpected XML declaration")
            root = ET.fromstring(text)
            if root.tag.rsplit("}", 1)[-1] != "string" or len(root):
                raise ValueError("unexpected XML wrapper")
            text = root.text or ""
        content = json.loads(text)
        info, = content["Info"]
        candidates = content["AddressList"]
        total = int(str(info["OutTotal"]))
        match_type = info["OutMatchType"]
        messages = f"{match_type} {info.get('OutTraceInfo', '')}".casefold()
        if any(word in messages for word in ("授權", "驗證失敗", "額度", "上限", "unauthor", "quota")):
            raise PilotError("TGOS reported an authorization or quota problem; stopped")
        if not isinstance(candidates, list) or total != len(candidates) or info["InSRS"] != CRS:
            raise ValueError("inconsistent result count or CRS")
        if total == 0:
            return "no_match", None, None
        if total != 1 or match_type != "完全比對":
            return "review", None, None
        x, y = (float(str(candidates[0][k])) for k in ("X", "Y"))
        if not math.isfinite(x) or not math.isfinite(y) or (x == 0 and y == 0):
            raise ValueError("invalid coordinates")
        return "exact", x, y
    except (ValueError, TypeError, KeyError, AttributeError, ET.ParseError, RecursionError):
        raise PilotError("Unexpected TGOS response format, coordinates, or CRS; stopped without caching this address") from None


def lookup(address: str, app_id: str, api_key: str, open_request) -> tuple[str, float | None, float | None]:
    params = {
        "oAPPId": app_id, "oAPIKey": api_key, "oAddress": address, "oSRS": CRS,
        "oFuzzyType": "0", "oResultDataType": "JSON", "oFuzzyBuffer": "0",
        "oIsOnlyFullMatch": "true", "oIsSupportPast": "false", "oIsShowCodeBase": "false",
        "oIsLockCounty": "true", "oIsLockTown": "true", "oIsLockVillage": "false",
        "oIsLockRoadSection": "true", "oIsLockLane": "true", "oIsLockAlley": "true",
        "oIsLockArea": "false", "oIsSameNumber_SubNumber": "false",
        "oCanIgnoreVillage": "false", "oCanIgnoreNeighborhood": "false", "oReturnMaxCount": "0",
    }
    request = Request(
        ENDPOINT, data=urlencode(params).encode("ascii"), method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "house-pricing-tgos-pilot/0.1"},
    )
    try:
        with open_request(request, timeout=20) as response:
            body = response.read(MAX_RESPONSE + 1)
    except HTTPError as exc:
        retry_after = exc.headers.get("Retry-After") if exc.headers else None
        exc.close()
        if exc.code in (429, 503):
            raise ServicePause(exc.code, retry_after) from None
        raise PilotError(f"TGOS HTTP {exc.code}; stopped without retrying") from None
    except (URLError, OSError):
        raise PilotError("TGOS request failed or timed out; stopped without retrying") from None
    if len(body) > MAX_RESPONSE:
        raise PilotError("TGOS response exceeded the size limit; stopped")
    return parse_response(body)


def retry_deadline(value: str | None, now: float) -> float:
    if value:
        try:
            if value.isascii() and value.isdigit():
                seconds = float(value)
                if math.isfinite(seconds):
                    return now + max(MIN_INTERVAL, seconds)
            else:
                dt = parsedate_to_datetime(value)
                if dt.tzinfo is not None:
                    return max(now + MIN_INTERVAL, dt.timestamp())
        except (ValueError, TypeError, OverflowError):
            pass
    return now + 300


def initialize(db: sqlite3.Connection) -> None:
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS geocodes (
            address_key TEXT PRIMARY KEY, provider TEXT NOT NULL, crs TEXT NOT NULL,
            status TEXT NOT NULL, x REAL, y REAL, checked_at_utc TEXT NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS request_gate (
            provider TEXT PRIMARY KEY, ready_at REAL NOT NULL, retry_at REAL NOT NULL
        )""")


def execute_queue(db: sqlite3.Connection, queue: dict[str, str], query, limit: int, interval: float,
                  *, clock=time.time, sleep=time.sleep) -> Counter[str]:
    counts: Counter[str] = Counter()
    for key, address in queue.items():
        if counts["requests"] >= limit:
            break
        error: PilotError | None = None
        # Serialize lookups across processes sharing this cache, including network IO.
        with db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM geocodes WHERE address_key = ?", (key,)).fetchone():
                counts["cached"] += 1
                continue
            ready_at, retry_at = db.execute(
                "SELECT ready_at, retry_at FROM request_gate WHERE provider = ?", (PROFILE,),
            ).fetchone() or (0.0, 0.0)
            now = clock()
            if retry_at > now:
                raise PilotError(f"TGOS cooldown is active ({retry_at - now:,.0f}s remaining); no request sent")
            wait = ready_at - now
            if wait > 0:
                sleep(wait)
            counts["requests"] += 1
            try:
                status, x, y = query(address)
            except PilotError as exc:
                error = exc
            else:
                db.execute("INSERT INTO geocodes VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (key, PROFILE, CRS, status, x, y, datetime.now(timezone.utc).isoformat()))
                counts[status] += 1
            now = clock()
            db.execute("INSERT OR REPLACE INTO request_gate VALUES (?, ?, ?)", (
                PROFILE, now + interval,
                retry_deadline(error.retry_after, now) if isinstance(error, ServicePause) else 0.0,
            ))
        if error is not None:
            raise error
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path, help="reviewed UTF-8 CSV with an address column")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="private, local SQLite cache")
    parser.add_argument("--interval", type=float, default=MIN_INTERVAL, help="seconds between requests, minimum 3")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="maximum requests this run, default 50")
    parser.add_argument("--execute", action="store_true", help="send addresses using your authorized TGOS account; otherwise dry run")
    args = parser.parse_args(argv)
    if not math.isfinite(args.interval) or args.interval < MIN_INTERVAL or args.limit < 1:
        parser.error("--interval must be at least 3 seconds and --limit must be positive")
    try:
        count, queue = read_queue(args.input)
        print(f"Input rows: {count:,}; unique normalized addresses: {len(queue):,}")
        if not args.execute:
            print(f"Dry run: zero requests. Run cap: {min(args.limit, len(queue)):,} requests.")
            return 0
        app_id, api_key = (os.environ.get(name, "").strip() for name in ("TGOS_APP_ID", "TGOS_API_KEY"))
        if not app_id or not api_key:
            raise PilotError("Set TGOS_APP_ID and TGOS_API_KEY for an authorized address API account")
        args.db.parent.mkdir(parents=True, exist_ok=True)
        os.close(os.open(args.db, os.O_CREAT | os.O_WRONLY, 0o600))
        opener = build_opener(NoRedirect())
        with closing(sqlite3.connect(args.db, timeout=1)) as db:
            initialize(db)
            counts = execute_queue(db, queue, lambda address: lookup(address, app_id, api_key, opener.open),
                                   args.limit, args.interval)
        print(f"Requests: {counts['requests']:,}; cache hits: {counts['cached']:,}; "
              f"exact: {counts['exact']:,}; no match: {counts['no_match']:,}; review: {counts['review']:,}")
        return 0
    except PilotError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
    except (OSError, csv.Error, UnicodeError, sqlite3.Error):
        print("ERROR: Could not read the input CSV or use the private SQLite cache", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
