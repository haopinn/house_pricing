"""Credentialed MOA parcel lookups with a resumable local cache."""
from __future__ import annotations

import argparse
import base64
import csv
import fcntl
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing, contextmanager
from email.utils import parsedate_to_datetime
from itertools import islice
from pathlib import Path
from uuid import uuid4

from dotenv import dotenv_values
import polars as pl

from .geocode_tgos import normalize_address
from .moa_http_transport import ENDPOINT, MAX_BODY, ArcGISHttp, HttpFailure, HttpReply

ROOT = Path(__file__).resolve().parents[1]
VERSION = "113Dec"
WKID = 4326
CACHE_PATH = ROOT / "data/geocoding/moa-parcels.sqlite3"
LOGGER = logging.getLogger(__name__)


class PilotError(Exception):
    """Safe to print; must not include parcel IDs, coordinates, or request URLs."""


class CircuitOpen(PilotError):
    def __init__(self, message: str, *, retry_at=0.0, blocked=False):
        super().__init__(message)
        self.retry_at = retry_at
        self.blocked = blocked


class SourceError(PilotError):
    def __init__(self, message: str, *, blocked=False, throttled=False, retryable=False, retry_after=None):
        super().__init__(message)
        self.blocked = blocked
        self.throttled = throttled
        self.retryable = retryable
        self.retry_after = retry_after


class ParcelReview(SourceError):
    """One parcel response that can be checkpointed without trusting its geometry."""


class ParcelRejected(ParcelReview):
    """A valid provider-level rejection for one parcel; safe to checkpoint without geometry."""


def parcel_id(text: str) -> str:
    compact = normalize_address(text)
    # Preserve the main/sub number and spelling; accept only the observed suffix difference.
    return re.sub(r"(?:地號|號)$", "", compact)


def read_queue(path: Path) -> tuple[int, dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = csv.DictReader(stream, strict=True)
        if (rows.fieldnames or []).count("parcel_address") != 1:
            raise PilotError("CSV needs exactly one parcel_address column")
        queue = {}
        count = 0
        for count, row in enumerate(rows, 1):
            address = parcel_id(row["parcel_address"] or "")
            if (len(address) > 100 or not address.isprintable() or not re.fullmatch(
                r"[^\d]+[市縣][^\d]+[鄉鎮市區][^\d]+段[0-9]+(?:-[0-9]+)?", address
            )):
                raise PilotError(f"Invalid parcel address at CSV row {count + 1}; supply one reviewed full parcel ID")
            key = hashlib.sha256(f"moa-form-v1\0{VERSION}\0{WKID}\0{address}".encode()).hexdigest()
            queue.setdefault(key, address + "號")
        return count, queue


def read_history_queue(root: Path, links_path: Path | None = None) -> tuple[int, dict[str, str], list[dict] | Path]:
    manifests = sorted(root.glob("sales/*/manifest.json")) + sorted(root.glob("sales_history/**/manifest.json"))
    queue, links, seen_releases = {}, [], set()
    link_stream = links_path.open("w", encoding="utf-8", newline="") if links_path else None
    link_writer = csv.writer(link_stream) if link_stream else None
    if link_writer:
        link_writer.writerow(["source_release_id", "source_row_id", "parcel_key", "status"])

    def add_link(release_id, row_id, key, status):
        if link_writer:
            link_writer.writerow([release_id, row_id, key or "", status])
        else:
            links.append({"source_release_id": release_id, "source_row_id": row_id,
                          "parcel_key": key, "status": status})
    count = 0
    for manifest_path in manifests:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        release_id = manifest.get("source_release_id")
        table = manifest.get("tables", {}).get("land", {})
        parquet_name = table.get("file")
        if (not isinstance(release_id, str) or not re.fullmatch(r"sha256-[0-9a-f]{64}", release_id)
                or manifest_path.parent.name != release_id or parquet_name != "land.parquet"):
            raise PilotError("Invalid MOI land release manifest")
        if release_id in seen_releases:
            continue
        seen_releases.add(release_id)
        path = manifest_path.parent / parquet_name
        main_path = manifest_path.parent / "main.parquet"
        if not path.is_file() or not main_path.is_file():
            raise PilotError("MOI land or main Parquet is missing")
        try:
            land = pl.read_parquet(path, columns=["編號", "土地位置", "地號", "source_release_id", "source_row_id"])
            main = pl.read_parquet(main_path, columns=["編號", "鄉鎮市區", "source_area_description", "source_release_id"])
            if (main["編號"].null_count() or main["編號"].n_unique() != main.height
                    or main["source_release_id"].n_unique() != 1
                    or main["source_release_id"][0] != release_id):
                raise PilotError("MOI main rows do not provide unique release-local parcel context")
            main = main.with_columns(
                pl.col("source_area_description").str.extract(r"^(.+?(?:縣|市))", 1).alias("_county"))
            frame = land.join(main.select(["編號", "鄉鎮市區", "_county"]), on="編號", how="left", validate="m:1")
        except PilotError:
            raise
        except Exception:
            raise PilotError("MOI land and main Parquet have an unsupported schema") from None
        for row in frame.iter_rows(named=True):
            count += 1
            if row["source_release_id"] != release_id or not row["source_row_id"]:
                raise PilotError("MOI land row lineage does not match its release")
            place, number = row["土地位置"], row["地號"]
            county, district = row["_county"], row["鄉鎮市區"]
            number = unicodedata.normalize("NFKC", number).strip() if number else ""
            formatted_number = f"{number[:4]}-{number[4:]}" if re.fullmatch(r"[0-9]{8}", number) else ""
            address = parcel_id(f"{county or ''}{district or ''}{place or ''}{formatted_number}")
            if (not county or not district or not place or not formatted_number or len(address) > 100
                    or not address.isprintable() or not re.fullmatch(
                        r"[^\d]+[市縣][^\d]+[鄉鎮市區][^\d]+段[0-9]+-[0-9]+", address
                    )):
                add_link(release_id, row["source_row_id"], None, "invalid_input")
                continue
            key = hashlib.sha256(f"moa-form-v1\0{VERSION}\0{WKID}\0{address}".encode()).hexdigest()
            queue.setdefault(key, address + "號")
            add_link(release_id, row["source_row_id"], key, "pending")
    if link_stream:
        link_stream.close()
    if not seen_releases:
        raise PilotError("No MOI land release manifests found")
    return count, queue, links_path if links_path else links


def write_history_outputs(directory: Path, queue: dict[str, str], links: list[dict] | Path, db) -> None:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(directory, 0o700)
    with tempfile.TemporaryDirectory(prefix="moa-history-export-") as temporary_dir:
        temporary_dir = Path(temporary_dir)
        geocodes_csv = temporary_dir / "geocodes.csv"
        with geocodes_csv.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["parcel_key", "requested_version", "wkid", "status", "center_x", "center_y",
                             "geometry_rings_json"])
            for key in queue:
                row = db.execute("SELECT status, x, y, arcgis_polygon FROM parcels "
                                 "WHERE parcel_key=? AND requested_version=? AND wkid=?",
                                 (key, VERSION, WKID)).fetchone()
                writer.writerow([key, VERSION, WKID, *(row if row else ("pending", None, None, None))])
        schema = {"parcel_key": pl.String, "requested_version": pl.String, "wkid": pl.Int64,
                  "status": pl.String, "center_x": pl.Float64, "center_y": pl.Float64,
                  "geometry_rings_json": pl.String}
        parquet_path = directory / "moa_parcel_geocodes.parquet"
        fd, temporary = tempfile.mkstemp(prefix=f".{parquet_path.name}.", suffix=".tmp", dir=directory)
        os.close(fd)
        try:
            pl.scan_csv(geocodes_csv, schema=schema).sink_parquet(temporary)
            os.chmod(temporary, 0o600)
            os.replace(temporary, parquet_path)
        finally:
            Path(temporary).unlink(missing_ok=True)

        links_csv = temporary_dir / "links.csv"
        with links_csv.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["source_release_id", "source_row_id", "parcel_key", "status"])
            if isinstance(links, Path):
                with links.open(encoding="utf-8", newline="") as source_stream:
                    source = csv.DictReader(source_stream)
                    for link in source:
                        key = link["parcel_key"] or None
                        row = db.execute("SELECT status FROM parcels WHERE parcel_key=? AND requested_version=? AND wkid=?",
                                         (key, VERSION, WKID)).fetchone() if key else None
                        writer.writerow([link["source_release_id"], link["source_row_id"], key or "",
                                         row[0] if row else link["status"]])
            else:
                for link in links:
                    key = link["parcel_key"]
                    row = db.execute("SELECT status FROM parcels WHERE parcel_key=? AND requested_version=? AND wkid=?",
                                     (key, VERSION, WKID)).fetchone() if key else None
                    writer.writerow([link["source_release_id"], link["source_row_id"], key or "",
                                     row[0] if row else link["status"]])
        parquet_path = directory / "land_parcel_links.parquet"
        fd, temporary = tempfile.mkstemp(prefix=f".{parquet_path.name}.", suffix=".tmp", dir=directory)
        os.close(fd)
        try:
            pl.scan_csv(links_csv, schema={"source_release_id": pl.String, "source_row_id": pl.String,
                                           "parcel_key": pl.String, "status": pl.String}).sink_parquet(temporary)
            os.chmod(temporary, 0o600)
            os.replace(temporary, parquet_path)
        finally:
            Path(temporary).unlink(missing_ok=True)


def response_error(status: int, retry_after: str | None = None, *, arcgis_code: int | None = None) -> SourceError | None:
    if status == 200 and arcgis_code is None:
        return None
    codes = (status, arcgis_code)
    detail = f"HTTP {status}" if arcgis_code is None else f"HTTP {status}, ArcGIS {arcgis_code}"
    throttled = 429 in codes or 503 in codes
    retryable = throttled or any(code == 408 or (code is not None and 500 <= code <= 599) for code in codes)
    blocked = any(code in (401, 403, 498, 499) for code in codes)
    credential_code = status if status in (498, 499) else arcgis_code
    if credential_code == 498:
        reason = "credential invalid"
    elif credential_code == 499:
        reason = "credential required"
    elif blocked:
        reason = "access refused"
    elif throttled:
        reason = "unavailable or throttled"
    else:
        reason = "request failed"
    return SourceError(f"MOA {reason} ({detail}); stopped", blocked=blocked, throttled=throttled,
                       retryable=retryable, retry_after=retry_after)


def xy(values) -> tuple[float, float]:
    x, y = values
    if type(x) not in (str, int, float) or type(y) not in (str, int, float):
        raise ValueError
    x, y = float(x), float(y)
    # Reject projected metres, reversed axes, NaN and infinity. Not a parcel accuracy check.
    if not (115 <= x <= 128 and 18 <= y <= 28):
        raise ValueError
    return x, y


def arcgis_error_code(payload) -> int | None:
    error = payload.get("error") if isinstance(payload, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    if type(code) is int and 100 <= code <= 999:
        return code
    if isinstance(code, str) and re.fullmatch(r"[1-9][0-9]{2}", code):
        return int(code)
    return None


def decode_result(raw: bytes, status: int, retry_after: str | None) -> dict:
    """Separate HTTP, application errors and malformed provider responses."""
    payload = None
    if len(raw) <= MAX_BODY:
        try:
            payload = json.loads(raw)
        except (ValueError, RecursionError):
            pass  # HTTP errors may carry HTML, an empty body, or malformed JSON.
    issue = response_error(status, retry_after, arcgis_code=arcgis_error_code(payload))
    if issue:
        raise issue
    if not isinstance(payload, dict) or "error" in payload:
        raise SourceError("MOA response is not a valid success JSON object")
    if payload.get("Status") is False:
        raise ParcelRejected("MOA rejected this parcel lookup")
    status_ok = payload.get("Status") is True
    exception_empty = payload.get("ExceptionMessage") == ""
    description_match = payload.get("ReturnDescription") == "回傳查詢地籍"
    rows = payload.get("ReturnResult")
    if not (status_ok and exception_empty and description_match):
        if status_ok and exception_empty and isinstance(rows, list) and all(isinstance(row, dict) for row in rows):
            raise ParcelReview(f"MOA parcel result has an unexpected description; candidates={len(rows)}; no geometry accepted")
        raise SourceError("MOA response failed the success contract "
                          f"(status_ok={status_ok}, exception_empty={exception_empty}, "
                          f"description_match={description_match}, "
                          f"result_count={len(rows) if isinstance(rows, list) else 'invalid'})")
    if not isinstance(rows, list):
        raise SourceError("MOA response has no valid result list")
    return payload


def parse_result(raw: bytes, address: str, *, status=200, retry_after=None) -> tuple[str, float | None, float | None, str | None]:
    return parse_geometry(decode_result(raw, status, retry_after), address)


def parcel_match_id(text: str) -> str:
    """Compare provider results without changing the query or cache key."""
    address = parcel_id(text)
    match = re.fullmatch(r"(.+段)([0-9]+)(?:-([0-9]+))?", address)
    if not match:
        return address
    section, main, sub = match.groups()
    return f"{section}{main.lstrip('0') or '0'}-{(sub or '').lstrip('0') or '0'}"


def parse_geometry(payload: dict, address: str) -> tuple[str, float | None, float | None, str | None]:
    try:
        rows = payload["ReturnResult"]
        if len(rows) != 1 or parcel_match_id(rows[0]["ReturnLandAddress"]) != parcel_match_id(address):
            return "review", None, None, None
        match = rows[0]
        x, y = xy((match["ReturnCenterX"], match["ReturnCenterY"]))
        polygon = json.loads(match["ReturnPolygon"])
        sr = polygon.get("spatialReference", payload.get("spatialReference"))
        if sr is not None and sr.get("wkid") != WKID:
            raise ValueError
        rings = polygon["rings"]
        if not isinstance(rings, list) or not rings:
            raise ValueError
        normalized = []
        for ring in rings:
            if not isinstance(ring, list) or len(ring) < 4:
                raise ValueError
            points = [xy(point) for point in ring]
            if points[0] != points[-1] or len(set(points)) < 3:
                raise ValueError
            normalized.append(points)
        return "matched", x, y, json.dumps({"rings": normalized}, separators=(",", ":"))
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        raise SourceError("MOA lookup failed or its response contract changed; no result cached") from None


def parcel_fields(address: str, land_version: str) -> dict[str, str]:
    return {
        "LandAddress": address, "LandVersion": land_version, "CodeVersion": land_version,
        "SpatialRefZone": "本島", "SpatialRefOutput": str(WKID), "f": "json",
    }


def lookup_parcel(address: str, fetch, *, land_version: str = VERSION):
    """Build the provider query and validate results independently of authentication and HTTP I/O."""
    try:
        reply = fetch(parcel_fields(address, land_version))
    except HttpFailure as exc:
        raise SourceError(f"{exc}; stopped", retryable=exc.retryable) from None
    payload = decode_result(reply.body, reply.status, reply.retry_after)
    if not payload["ReturnResult"]:
        return "no_match", None, None, None
    return parse_geometry(payload, address)


def fetch_public_parcel(fields: dict[str, str]) -> HttpReply:
    """Submit one lookup through the published map's own form using a fresh Playwright CLI session."""
    runner = Path(__file__).with_name("moa_public_parcel.js")
    script = runner.read_text(encoding="utf-8").replace("/* INPUT */ null", json.dumps({
        "address": fields["LandAddress"], "version": fields["LandVersion"],
    }), 1)
    with tempfile.TemporaryDirectory(prefix="moa-parcel-") as directory:
        config = Path(directory) / "lookup.js"
        config.write_text(script, encoding="utf-8")
        cli = ["playwright-cli", f"-s=moa-parcel-{uuid4().hex}"]
        try:
            subprocess.run([*cli, "open", "about:blank"], cwd=directory, capture_output=True, check=True, timeout=15)
            run = subprocess.run([*cli, "run-code", f"--filename={config}", "--raw"], cwd=directory,
                                 capture_output=True, check=True, timeout=60)
            reply = json.loads(run.stdout)
            if reply.get("mismatch") is True:
                raise SourceError("Public map sent different parcel parameters or cadastral version")
            return HttpReply(reply["status"], base64.b64decode(reply["body"], validate=True), reply["retryAfter"])
        except FileNotFoundError:
            raise SourceError("Public map mode requires playwright-cli") from None
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError):
            raise SourceError("Public map lookup failed or timed out; no result obtained") from None
        finally:
            try:
                subprocess.run([*cli, "close"], cwd=directory, capture_output=True, timeout=8)
            except (OSError, subprocess.SubprocessError):
                pass


def get_land_serial_no_geometry(land_serial_no: str, land_version: str = VERSION, *,
                                access: str = "direct") -> dict | None:
    """Return one validated parcel, or None only after a successful explicit empty result."""
    started = time.monotonic()
    outcome = "error"
    try:
        address = re.fullmatch(r"(.+段)([0-9]+)(?:-([0-9]+))?", parcel_id(land_serial_no))
        if not address:
            raise PilotError("Supply a full cadastral address ending in a parcel number")
        if access not in {"direct", "public-map"}:
            raise PilotError("Access must be direct or public-map")
        section, main, sub = address.groups()
        normalized = f"{section}{main.lstrip('0') or '0'}"
        if sub and (sub := sub.lstrip('0')):
            normalized += f"-{sub}"
        normalized += "號"
        fields = parcel_fields(normalized, land_version)
        if access == "public-map":
            reply = fetch_public_parcel(fields)
        else:
            env = dotenv_values(ROOT / ".env", interpolate=False)
            transport = ArcGISHttp(env.get("MOA_API_TOKEN") or "", env.get("MOA_API_TOKEN_MODE") or "query",
                                   endpoint=env.get("MOA_API_ENDPOINT") or ENDPOINT, timeout=10)
            reply = transport.fetch(fields)
        payload = decode_result(reply.body, reply.status, reply.retry_after)
        if not payload["ReturnResult"]:
            outcome = "no_match"
            return None
        status, x, y, polygon = parse_geometry(payload, normalized)
        if status != "matched" or polygon is None:
            raise SourceError("MOA did not return a unique matching parcel geometry")
        record = payload["ReturnResult"][0]
        outcome = "matched"
        return {"wkid": WKID, "center": [x, y], "geometry": json.loads(polygon),
                "return_land_address": record["ReturnLandAddress"], "return_14_sec_no": record.get("Return14SecNo")}
    except (SourceError, HttpFailure) as exc:
        LOGGER.warning("MOA parcel lookup failed: %s", exc)
        raise
    finally:
        LOGGER.info("MOA parcel lookup outcome=%s elapsed_seconds=%.3f", outcome, time.monotonic() - started)


def retry_at(now: float, header: str | None, cooldown: float) -> float:
    minimum = now + cooldown
    if header:
        try:
            if header.isascii() and header.isdecimal():
                seconds = float(header)
                if math.isfinite(seconds):
                    return max(minimum, now + seconds)
            else:
                date = parsedate_to_datetime(header)
                if date.tzinfo is not None:
                    return max(minimum, date.timestamp())
        except (ValueError, TypeError, OverflowError):
            pass
    return minimum


@contextmanager
def private_file(path: Path):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PilotError("The cache and lock must be private regular files")
        yield fd
    finally:
        os.close(fd)


@contextmanager
def open_cache(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with private_file(path.with_suffix(".lock")) as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise PilotError("Another worker is using this cache; no requests sent") from None
        with private_file(path), closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS parcels (
                    parcel_key TEXT PRIMARY KEY, requested_version TEXT NOT NULL, wkid INTEGER NOT NULL,
                    status TEXT NOT NULL, x REAL, y REAL, arcgis_polygon TEXT, checked_epoch REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS gate (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1), ready_at REAL NOT NULL,
                    retry_at REAL NOT NULL, failures INTEGER NOT NULL, blocked INTEGER NOT NULL,
                    in_flight INTEGER NOT NULL
                );
                INSERT OR IGNORE INTO gate VALUES (1, 0, 0, 0, 0, 0);
            """)
            yield db


def execute_queue(db, queue, lookup, *, limit, interval, concurrency=1, threshold=2, cooldown=300.0,
                  clock=time.time, monotonic=time.monotonic, sleep=time.sleep):
    counts = Counter()

    def misses():
        for key, address in queue.items():
            if db.execute("SELECT 1 FROM parcels WHERE parcel_key=?", (key,)).fetchone():
                counts["cached"] += 1
            else:
                yield key, address

    items = iter(islice(misses(), limit))
    item = next(items, None)
    if item is None:
        return counts
    ready, retry, failures, blocked, in_flight = db.execute(
        "SELECT ready_at, retry_at, failures, blocked, in_flight FROM gate WHERE singleton=1").fetchone()
    now = clock()
    if blocked or retry > now:
        raise CircuitOpen("MOA circuit is open; no requests sent", retry_at=retry, blocked=bool(blocked))
    if in_flight:
        # Unknown outcomes after a crash: pause durably without repeating a request now.
        with db:
            db.execute("UPDATE gate SET retry_at=?, in_flight=0 WHERE singleton=1",
                       (now + max(cooldown, interval),))
        raise CircuitOpen("Previous MOA attempt was interrupted; cooldown started without repeating it",
                          retry_at=now + max(cooldown, interval))

    pending = {}
    error = None
    parcel_reviews = 0
    next_dispatch = monotonic() + max(0.0, ready - now)
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        while item is not None or pending:
            can_dispatch = item is not None and len(pending) < concurrency
            delay = max(0.0, next_dispatch - monotonic())
            if pending:
                done, _ = wait(pending, timeout=delay if can_dispatch else None, return_when=FIRST_COMPLETED)
            else:
                done = set()
                if delay:
                    sleep(delay)
            if done:
                # Only this coordinator writes SQLite. Drain in-flight calls after an error;
                # cache their successes without clearing the newly opened circuit.
                for future in done:
                    key = pending.pop(future)
                    now = clock()
                    try:
                        result = future.result()
                    except ParcelReview as issue:
                        outcome = "rejected" if isinstance(issue, ParcelRejected) else "review"
                        result = (outcome, None, None, None)
                        counts[outcome] += 1
                        LOGGER.warning("MOA parcel checkpoint=%s: %s", outcome, issue)
                        parcel_reviews += 1
                        if parcel_reviews >= threshold:
                            retry = max(retry, now + cooldown)
                            if error is None:
                                reason = "rejections" if outcome == "rejected" else "review outcomes"
                                error = SourceError(f"MOA repeated parcel {reason}; cooling down", retryable=True)
                            item = None
                    except SourceError as issue:
                        result = None
                        if error is None or issue.blocked:
                            error = issue
                        item = None
                        failures += 1
                        blocked = blocked or issue.blocked
                        if issue.throttled or failures >= threshold:
                            backoff = min(3600.0, cooldown * 2 ** min(20, max(0, failures - threshold)))
                            retry = max(retry, retry_at(now, issue.retry_after, backoff))
                    else:
                        if error is None:
                            failures, retry, parcel_reviews = 0, 0, 0
                        counts[result[0]] += 1
                    with db:
                        if result is not None:
                            db.execute("INSERT INTO parcels VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                       (key, VERSION, WKID, *result, now))
                        db.execute("""UPDATE gate SET ready_at=?, retry_at=?, failures=?, blocked=?,
                                   in_flight=in_flight-1 WHERE singleton=1""",
                                   (now + interval, retry, failures, int(blocked)))
                continue
            if can_dispatch:
                key, address = item
                with db:
                    db.execute("UPDATE gate SET in_flight=in_flight+1 WHERE singleton=1")
                pending[pool.submit(lookup, address)] = key
                next_dispatch = monotonic() + interval
                counts["attempts"] += 1
                item = next(items, None)
    if error is not None:
        raise error
    return counts


def run_queue_worker(path, queue, lookup, *, limit, interval, concurrency, threshold, cooldown, supervise=False,
                     clock=time.time, sleep=time.sleep):
    while True:
        try:
            with open_cache(path) as db:
                try:
                    return execute_queue(db, queue, lookup, limit=limit, interval=interval,
                                         concurrency=concurrency, threshold=threshold, cooldown=cooldown,
                                         clock=clock, sleep=sleep)
                except SourceError as issue:
                    if not supervise or not issue.retryable or issue.blocked:
                        raise
                    ready, retry = db.execute("SELECT ready_at, retry_at FROM gate WHERE singleton=1").fetchone()
                    delay = max(0.0, max(ready, retry) - clock())
        except CircuitOpen as issue:
            if not supervise or issue.blocked:
                raise
            delay = max(0.0, issue.retry_at - clock())
        delay = max(1.0, delay)
        LOGGER.warning("MOA transient failure; retry_delay_seconds=%.1f", delay)
        sleep(delay)


def cache_path(endpoint: str) -> Path:
    # Preserve the cache for the original endpoint; alternate servers have independent results and circuit state.
    if endpoint == ENDPOINT:
        return CACHE_PATH
    suffix = hashlib.sha256(endpoint.encode()).hexdigest()[:16]
    return CACHE_PATH.with_stem(f"{CACHE_PATH.stem}-{suffix}")


def number_setting(cli_value, env, key, default, kind, *, strict=False):
    raw = cli_value if cli_value is not None else env.get(key, default)
    try:
        value = kind(raw)
        if (kind is float and not math.isfinite(value)) or value < 0 or (strict and value == 0):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise PilotError(f"Invalid {key}; expected a {'positive' if strict else 'non-negative'} "
                         f"{'integer' if kind is int else 'finite number'}") from None
    return value


def main(argv=None) -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    scope = cli.add_mutually_exclusive_group(required=True)
    scope.add_argument("--input", type=Path, help="reviewed UTF-8 CSV with a parcel_address column")
    scope.add_argument("--all-history", action="store_true", help="read all existing MOI land release snapshots")
    cli.add_argument("--endpoint", help="HTTPS lookup URL (MOA_API_ENDPOINT)")
    cli.add_argument("--batch-size", "--limit", help="maximum uncached lookups per run (MOA_BATCH_SIZE)")
    cli.add_argument("--interval", help="seconds between request dispatches (MOA_REQUEST_INTERVAL)")
    cli.add_argument("--concurrency", help="maximum in-flight lookups (MOA_CONCURRENCY)")
    cli.add_argument("--cooldown", help="local circuit pause in seconds (MOA_COOLDOWN)")
    cli.add_argument("--failure-threshold", help="consecutive failures before pause (MOA_FAILURE_THRESHOLD)")
    cli.add_argument("--timeout", help="HTTP socket timeout in seconds (MOA_API_TIMEOUT)")
    cli.add_argument("--execute", action="store_true", help="send queries and retain the results; otherwise dry run")
    cli.add_argument("--confirm-batch-policy", action="store_true",
                     help="confirm MOA batch terms, rate limits, and retention were checked")
    cli.add_argument("--supervise", action="store_true", help="retry transient failures until all history is processed")
    cli.add_argument("--reset-auth-block", action="store_true", help="clear access block after correcting credentials")
    args = cli.parse_args(argv)
    if args.reset_auth_block and not args.execute:
        cli.error("--reset-auth-block requires --execute")
    if args.all_history and args.execute and not args.confirm_batch_policy:
        cli.error("Historical execution requires --confirm-batch-policy after checking MOA batch terms")
    if args.confirm_batch_policy and not args.all_history:
        cli.error("--confirm-batch-policy applies only to --all-history")
    if args.supervise and not (args.all_history and args.execute):
        cli.error("--supervise requires --all-history and --execute")
    links_temp = tempfile.TemporaryDirectory(prefix="moa-history-input-") if args.all_history else None
    try:
        if args.all_history:
            links_path = Path(links_temp.name) / "links.csv"
            count, queue, links = read_history_queue(ROOT / "data/parquet/moi_lvr", links_path=links_path)
            with links.open(encoding="utf-8", newline="") as stream:
                invalid = sum(1 for row in csv.DictReader(stream) if row["status"] == "invalid_input")
            print(f"Input rows: {count:,}; unique parcels: {len(queue):,}; invalid rows: {invalid:,}; "
                  f"version: {VERSION}; WKID: {WKID}")
            if not args.execute:
                hours = len(queue) * 3 / 3600
                print(f"Estimated minimum at 3-second spacing: {hours:.1f} hours ({hours / 24:.1f} days); "
                      "actual duration depends on response time and provider limits")
        else:
            count, queue = read_queue(args.input)
            links = None
            print(f"Input rows: {count:,}; unique parcels: {len(queue):,}")
        if not args.execute:
            print("Dry run: no requests or cache writes")
            return 0
        env = {key: value for key, value in dotenv_values(ROOT / ".env", interpolate=False).items()
               if value is not None} | dict(os.environ)
        endpoint = args.endpoint if args.endpoint is not None else env.get("MOA_API_ENDPOINT", ENDPOINT)
        batch_size = number_setting(args.batch_size, env, "MOA_BATCH_SIZE",
                                    max(1, len(queue)) if args.all_history else 1, int, strict=True)
        interval = number_setting(args.interval, env, "MOA_REQUEST_INTERVAL", 3, float)
        concurrency = number_setting(args.concurrency, env, "MOA_CONCURRENCY", 1, int, strict=True)
        cooldown = number_setting(args.cooldown, env, "MOA_COOLDOWN", 300, float)
        threshold = number_setting(args.failure_threshold, env, "MOA_FAILURE_THRESHOLD", 2, int, strict=True)
        timeout = number_setting(args.timeout, env, "MOA_API_TIMEOUT", 20, float, strict=True)
        transport = ArcGISHttp(env.get("MOA_API_TOKEN", ""), env.get("MOA_API_TOKEN_MODE", "query"),
                               endpoint=endpoint, timeout=timeout)
        cache = cache_path(endpoint)
        if args.reset_auth_block:
            with open_cache(cache) as db:
                with db:
                    db.execute("UPDATE gate SET blocked=0 WHERE singleton=1")
        counts = run_queue_worker(cache, queue, lambda addr: lookup_parcel(addr, transport.fetch),
                                  limit=max(1, len(queue)) if args.supervise else batch_size,
                                  interval=interval, concurrency=concurrency, threshold=threshold,
                                  cooldown=cooldown, supervise=args.supervise)
        if args.all_history and (args.supervise or batch_size >= len(queue)):
            with open_cache(cache) as db:
                write_history_outputs(ROOT / "data/geocoding/moa-history", queue, links, db)
        print(f"Attempts: {counts['attempts']:,}; cached: {counts['cached']:,}; "
              f"matched: {counts['matched']:,}; no_match: {counts['no_match']:,}; "
              f"review: {counts['review']:,}; rejected: {counts['rejected']:,}")
        return 0
    except CircuitOpen as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 78 if args.supervise and exc.blocked else 1
    except SourceError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 78 if args.supervise and (exc.blocked or not exc.retryable) else 1
    except (PilotError, HttpFailure) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 78 if args.supervise else 1
    except (OSError, ValueError, csv.Error, sqlite3.Error):
        print("ERROR: Could not use input data, output, or private cache", file=sys.stderr)
    except Exception:
        # Never print a traceback carrying private input or provider URLs.
        print("ERROR: Unexpected pilot failure; stopped", file=sys.stderr)
    finally:
        if links_temp:
            links_temp.cleanup()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
