"""One live read per request: committed MOA SQLite matches decide when a view is rebuilt."""
from __future__ import annotations

import hashlib
import json
import logging
import threading
from dataclasses import dataclass
from typing import Callable, Generic, TypeVar
from uuid import uuid4

from fastapi import HTTPException

T = TypeVar("T")
UNAVAILABLE = "地理編碼資料暫時無法讀取，請確認本機 MOA 狀態已準備後重試。"
logger = logging.getLogger("uvicorn.error")


@dataclass(frozen=True)
class Captured(Generic[T]):
    revision: str
    data: T


class LiveSource(Generic[T]):
    """Read committed matches, then rebuild the view only if they (or the scope key) changed.

    capture() serves the cached national view. capture(scope) reads only that scope through read_scope, builds a
    fresh view and never touches the cache. One instance holds one mutex; reads must be single short SQLite reads
    and build() runs under the lock. Any failure fails closed with a sanitized 503; a failed national capture also
    drops the cached view.
    """

    def __init__(self, read: Callable[[], list], build: Callable[[str, list], T],
                 key: Callable[[], str] = lambda: "", *, evidence: Callable[[list], list] = lambda rows: rows,
                 read_scope: Callable[[str], list] | None = None):
        self._read = read
        self._build = build
        self._key = key
        self._evidence = evidence
        self._read_scope = read_scope
        self._lock = threading.Lock()
        self._instance = uuid4().hex
        self._revision: str | None = None
        self._data: T | None = None

    def capture(self, scope: str | tuple | None = None) -> Captured[T]:
        with self._lock:
            try:
                key = self._key()
                if scope is None:
                    rows = self._read()
                    content = json.dumps([self._instance, key, self._evidence(rows)], ensure_ascii=False)
                else:
                    rows = self._read_scope(scope)
                    content = json.dumps([self._instance, key, scope, self._evidence(rows)], ensure_ascii=False)
                revision = hashlib.sha256(content.encode("utf-8")).hexdigest()
                if scope is not None:
                    return Captured(revision, self._build(key, rows))
                if revision != self._revision:
                    self._data = self._build(key, rows)
                    self._revision = revision
                return Captured(revision, self._data)
            except Exception as error:
                if scope is None:
                    self._revision = None
                    self._data = None
                logger.warning("live view unavailable error=%s", type(error).__name__)
                raise HTTPException(503, UNAVAILABLE) from None
