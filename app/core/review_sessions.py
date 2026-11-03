"""Saved review workspaces (R03).

A review — the scanned files, their matches, alternatives, edits, selection and
order — used to live only in the page, so a refresh or a restart threw away the
work put into it. Each workspace is saved here as the page's own review state,
independent of any rename or embed job.

Every save names the revision it was based on. A save from a page that missed
someone else's save (another tab) is refused with the current revision instead
of overwriting it, so the conflict is shown, never lost.

One SQLite file in DATA_DIR, one connection guarded by a lock (the app runs a
single worker). Unlike the job mirror, these are the user's own decisions:
errors are raised to the caller, not swallowed.
"""

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

_SCHEMA_VERSION = 1
_FIRST_REVISION = 1


class RevisionConflict(Exception):
    """The workspace was saved elsewhere since this page loaded it."""

    def __init__(self, current: dict):
        super().__init__("review workspace changed since it was loaded")
        self.current = current


def _counts(state: dict) -> tuple[int, int]:
    files = len(state.get("scanned_files") or [])
    matched = sum(1 for result in state.get("matched_results") or [] if result.get("match"))
    return files, matched


def _summary(row: sqlite3.Row) -> dict:
    return {"id": row["id"], "name": row["name"], "revision": row["revision"],
            "files": row["files"], "matched": row["matched"],
            "created_at": row["created_at"], "updated_at": row["updated_at"]}


class ReviewSessionStore:
    def __init__(self, db_path: Path):
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock, self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS review_sessions (
                       id         TEXT PRIMARY KEY,
                       name       TEXT NOT NULL,
                       revision   INTEGER NOT NULL,
                       files      INTEGER NOT NULL,
                       matched    INTEGER NOT NULL,
                       state      TEXT NOT NULL,
                       created_at REAL NOT NULL,
                       updated_at REAL NOT NULL
                   )""")
            self._conn.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")

    def create(self, name: str, state: dict) -> dict:
        session_id = uuid.uuid4().hex
        files, matched = _counts(state)
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO review_sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (session_id, name, _FIRST_REVISION, files, matched, json.dumps(state), now, now))
        return {"id": session_id, "name": name, "revision": _FIRST_REVISION,
                "files": files, "matched": matched, "created_at": now, "updated_at": now}

    def save(self, session_id: str, revision: int, state: dict) -> dict:
        """Store `state` as the next revision, if `revision` is still the latest.

        Raises KeyError when the workspace no longer exists and RevisionConflict
        when another save came first."""
        files, matched = _counts(state)
        with self._lock, self._conn:
            changed = self._conn.execute(
                """UPDATE review_sessions
                      SET revision=revision+1, files=?, matched=?, state=?, updated_at=?
                    WHERE id=? AND revision=?""",
                (files, matched, json.dumps(state), time.time(), session_id, revision)).rowcount
            row = self._conn.execute("SELECT * FROM review_sessions WHERE id=?", (session_id,)).fetchone()
        if row is None:
            raise KeyError(session_id)
        if not changed:
            raise RevisionConflict(_summary(row))
        return _summary(row)

    def get(self, session_id: str) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM review_sessions WHERE id=?", (session_id,)).fetchone()
        if row is None:
            return None
        return {**_summary(row), "state": json.loads(row["state"])}

    def list(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, name, revision, files, matched, created_at, updated_at "
                "FROM review_sessions ORDER BY updated_at DESC").fetchall()
        return [_summary(row) for row in rows]

    def delete(self, session_id: str) -> bool:
        with self._lock, self._conn:
            return self._conn.execute("DELETE FROM review_sessions WHERE id=?", (session_id,)).rowcount > 0

    def close(self) -> None:
        with self._lock:
            self._conn.close()
