"""Local trace of P0b pin-chat turns, for debugging the LangGraph path and for new eval cases.

The raw question, the exact pin and the SQL parameters are kept on purpose (2026-12-15 decision). The file stays on
this machine (data/, not in Git, mode 0600) and is never pruned automatically; service logs keep omitting them.
Thumbs up/down feedback on a turn is kept in the same file, one row per turn (the last rating wins).
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

TRACE_DB = Path(__file__).resolve().parents[1] / "data" / "p0b" / "chat_traces.sqlite"
SCHEMA = """CREATE TABLE IF NOT EXISTS turns (
    id INTEGER PRIMARY KEY, at TEXT NOT NULL, thread_id TEXT NOT NULL, turn INTEGER, model TEXT,
    question TEXT NOT NULL, longitude REAL, latitude REAL, status TEXT, error TEXT, answer TEXT,
    query_before TEXT, patch TEXT, query TEXT, changed TEXT,
    model_messages TEXT, steps TEXT, sql TEXT, chart_revision TEXT)"""
FEEDBACK_SCHEMA = """CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY, at TEXT NOT NULL, thread_id TEXT NOT NULL, turn INTEGER NOT NULL, rating TEXT NOT NULL,
    reasons TEXT NOT NULL, comment TEXT NOT NULL, UNIQUE (thread_id, turn))"""
COLUMNS = ("thread_id", "turn", "model", "question", "longitude", "latitude", "status", "error", "answer",
           "query_before", "patch", "query", "changed", "model_messages", "steps", "sql", "chart_revision")


class ChatTrace:
    def __init__(self, path: Path = TRACE_DB):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))  # private before SQLite first opens it
        os.chmod(path, 0o600)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(SCHEMA)
            db.execute(FEEDBACK_SCHEMA)

    def record(self, **row) -> None:
        """Append one turn. A failed write is logged without content and never breaks the answer."""
        unknown = set(row) - set(COLUMNS)
        if unknown:
            raise ValueError(f"unknown trace columns: {sorted(unknown)}")
        values = {"at": datetime.now(timezone.utc).isoformat(timespec="milliseconds")}
        values |= {key: json.dumps(value, ensure_ascii=False, default=str) if isinstance(value, (dict, list)) else value
                   for key, value in row.items()}
        try:
            with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
                db.execute(f"INSERT INTO turns ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                           list(values.values()))
        except sqlite3.Error as error:
            logging.getLogger("uvicorn.error").warning("chat trace write failed: %s", type(error).__name__)

    def feedback(self, thread_id: str, turn: int, rating: str, reasons: list[str], comment: str) -> bool:
        """Save a rating for a recorded turn; False if that turn does not exist. Errors propagate to the caller."""
        at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            cursor = db.execute(
                "INSERT INTO feedback (at, thread_id, turn, rating, reasons, comment) "
                "SELECT ?, ?, ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM turns WHERE thread_id = ? AND turn = ?) "
                "ON CONFLICT (thread_id, turn) DO UPDATE SET at = excluded.at, rating = excluded.rating, "
                "reasons = excluded.reasons, comment = excluded.comment",
                (at, thread_id, turn, rating, json.dumps(reasons, ensure_ascii=False), comment, thread_id, turn))
        return cursor.rowcount == 1
