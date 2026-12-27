"""
Durable file operations: intent before mutation, per-file receipts, and what to
say about them after a crash.

JobStore mirrors progress counters; this records what each file was about to do,
so a restart can report completed, pending or uncertain per file. Nothing here is
ever replayed: an interrupted file is inspected and reported, and the user decides.

Unlike JobStore this store is not best effort. If an intent cannot be saved the
operation must not start, because the file would then move with no record.
"""

import asyncio
import json
import os
import sqlite3
import threading
import time
from collections import deque
from pathlib import Path
from typing import Iterable, Optional

from app.core.file_commit import inherited_descriptors

_SCHEMA_VERSION = 1

STATUS_RUNNING = "running"
STATUS_COMPLETE = "complete"
STATUS_FAILED = "failed"
STATUS_INTERRUPTED = "interrupted"

STATE_NOT_STARTED = "not_started"
STATE_INTENDED = "intended"
STATE_COMMITTED = "committed"
STATE_RECEIPTED = "receipted"
STATE_EMBEDDING = "embedding"
STATE_FINISHED = "finished"
STATE_SKIPPED = "skipped"
STATE_FAILED = "failed"

OUTCOME_COMPLETED = "completed"
OUTCOME_PENDING = "pending"
OUTCOME_METADATA_PENDING = "metadata_pending"
OUTCOME_UNCERTAIN = "uncertain"

ACTION_MOVE = "move"
ACTION_COPY = "copy"
ACTION_HARDLINK = "hardlink"
ACTION_SYMLINK = "symlink"
ACTION_DELETE = "delete"
ACTION_METADATA = "metadata"
ACTION_LINK_TO_KEPT = "link_to_kept"

_RETENTION_SECONDS = 30 * 24 * 60 * 60


class OperationStoreError(RuntimeError):
    """The intent could not be saved, so the operation must not start."""


class PathBusyError(RuntimeError):
    """Another operation is working on one of these files."""


def file_identity(path: Path) -> Optional[dict]:
    """What the file at ``path`` is right now, without following a final symlink."""
    try:
        status = os.lstat(path)
    except OSError:
        return None
    return {"device": status.st_dev, "inode": status.st_ino,
            "size": status.st_size, "modified_ns": status.st_mtime_ns}


def _same_data(first: Optional[dict], second: Optional[dict]) -> bool:
    return bool(first and second
                and first["device"] == second["device"]
                and first["inode"] == second["inode"])


def _classify_create(action: str, source: Path, target: Path, recorded: Optional[dict]) -> str:
    """A copy or link leaves the source alone, so only the target says anything."""
    if not os.path.lexists(target):
        return OUTCOME_PENDING if os.path.lexists(source) else OUTCOME_UNCERTAIN
    current = file_identity(target)
    if action == ACTION_HARDLINK:
        return OUTCOME_COMPLETED if _same_data(current, recorded) else OUTCOME_UNCERTAIN
    if action == ACTION_SYMLINK:
        return OUTCOME_COMPLETED if target.is_symlink() else OUTCOME_UNCERTAIN
    # An atomic copy only takes its final name once complete, so the size is proof.
    size_matches = bool(recorded and current and current["size"] == recorded["size"])
    return OUTCOME_COMPLETED if size_matches else OUTCOME_UNCERTAIN


def _classify_move(source: Path, target: Path, recorded: Optional[dict]) -> str:
    source_present = os.path.lexists(source)
    target_present = os.path.lexists(target)
    if source_present and not target_present:
        return OUTCOME_PENDING
    if not target_present or source_present:
        # Neither name, or both: a stop between linking and unlinking leaves both,
        # and which one to keep is the user's decision.
        return OUTCOME_UNCERTAIN
    current = file_identity(target)
    size_matches = bool(recorded and current and current["size"] == recorded["size"])
    return OUTCOME_COMPLETED if size_matches else OUTCOME_UNCERTAIN


def classify_on_disk(action: str, source: str, target: Optional[str],
                     recorded: Optional[dict]) -> str:
    """Read the disk to find out how far an interrupted file operation got."""
    source_path = Path(source)
    if action == ACTION_DELETE:
        return OUTCOME_PENDING if os.path.lexists(source_path) else OUTCOME_COMPLETED
    if action == ACTION_METADATA or not target:
        return OUTCOME_UNCERTAIN if target else OUTCOME_PENDING
    target_path = Path(target)
    if action == ACTION_LINK_TO_KEPT:
        linked = _same_data(file_identity(source_path), file_identity(target_path))
        return OUTCOME_COMPLETED if linked else OUTCOME_PENDING
    if action == ACTION_MOVE:
        return _classify_move(source_path, target_path, recorded)
    return _classify_create(action, source_path, target_path, recorded)


class OperationStore:
    """SQLite record of every mutating operation and each file inside it."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        with self._lock:
            self._connection.execute("PRAGMA journal_mode=WAL")
            # FULL: an intent lost in a power cut is exactly the missing record
            # this store exists to prevent.
            self._connection.execute("PRAGMA synchronous=FULL")
            self._connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS operations (
                    id             TEXT PRIMARY KEY,
                    kind           TEXT NOT NULL,
                    request_digest TEXT,
                    status         TEXT NOT NULL,
                    response       TEXT,
                    http_status    INTEGER,
                    acknowledged   INTEGER NOT NULL DEFAULT 0,
                    created_at     REAL NOT NULL,
                    updated_at     REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS operation_items (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
                    primary_item INTEGER NOT NULL DEFAULT 1,
                    source       TEXT NOT NULL,
                    target       TEXT,
                    action       TEXT NOT NULL,
                    group_id     TEXT,
                    entry_id     TEXT,
                    identity     TEXT,
                    state        TEXT NOT NULL,
                    outcome      TEXT,
                    detail       TEXT
                );
                CREATE INDEX IF NOT EXISTS operation_items_by_operation
                    ON operation_items(operation_id);
                """
            )
            self._connection.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
            self._connection.commit()

    def begin(self, operation_id: str, kind: str, request_digest: Optional[str],
              items: Iterable[dict]) -> list[int]:
        """Record the operation and every file it will touch, in one transaction."""
        now = time.time()
        try:
            with self._lock, self._connection:
                self._connection.execute(
                    "INSERT INTO operations (id, kind, request_digest, status, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (operation_id, kind, request_digest, STATUS_RUNNING, now, now))
                return [self._insert_item(operation_id, item) for item in items]
        except sqlite3.Error as error:
            raise OperationStoreError(str(error)) from error

    def _insert_item(self, operation_id: str, item: dict) -> int:
        identity = item.get("identity")
        cursor = self._connection.execute(
            "INSERT INTO operation_items (operation_id, primary_item, source, target, action,"
            " group_id, entry_id, identity, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (operation_id, int(item.get("primary", True)), item["source"], item.get("target"),
             item["action"], item.get("group_id"), item.get("entry_id"),
             json.dumps(identity) if identity else None,
             item.get("state", STATE_NOT_STARTED)))
        return cursor.lastrowid

    def add_item(self, operation_id: str, item: dict) -> int:
        try:
            with self._lock, self._connection:
                return self._insert_item(operation_id, item)
        except sqlite3.Error as error:
            raise OperationStoreError(str(error)) from error

    def intend(self, item_id: int, target: str, group_id: Optional[str],
               identity: Optional[dict], companions: Iterable[dict] = ()) -> dict[str, int]:
        """Save where a file is about to go, plus its companions, before it moves.

        Returns the item id of each companion by its source path.
        """
        try:
            with self._lock, self._connection:
                row = self._connection.execute(
                    "SELECT operation_id, action FROM operation_items WHERE id=?",
                    (item_id,)).fetchone()
                self._connection.execute(
                    "UPDATE operation_items SET target=?, group_id=?, identity=?, state=? WHERE id=?",
                    (target, group_id, json.dumps(identity) if identity else None,
                     STATE_INTENDED, item_id))
                return {
                    companion["source"]: self._insert_item(row["operation_id"], {
                        **companion, "primary": False, "action": row["action"],
                        "group_id": group_id, "state": STATE_INTENDED})
                    for companion in companions
                }
        except sqlite3.Error as error:
            raise OperationStoreError(str(error)) from error

    def set_state(self, item_ids: Iterable[int], state: str, detail: Optional[str] = None) -> None:
        """Record progress. A lost update only makes the report more cautious."""
        identifiers = list(item_ids)
        if not identifiers:
            return
        try:
            with self._lock, self._connection:
                self._connection.executemany(
                    "UPDATE operation_items SET state=?, detail=COALESCE(?, detail) WHERE id=?",
                    [(state, detail, item_id) for item_id in identifiers])
        except sqlite3.Error as error:
            print(f"WARNING: operation receipt update failed: {error}")

    def finish(self, operation_id: str, status: str, response: Optional[dict] = None,
               http_status: Optional[int] = None) -> None:
        try:
            with self._lock, self._connection:
                self._connection.execute(
                    "UPDATE operations SET status=?, response=?, http_status=?, updated_at=? WHERE id=?",
                    (status, json.dumps(response) if response is not None else None,
                     http_status, time.time(), operation_id))
        except sqlite3.Error as error:
            print(f"WARNING: operation finish update failed: {error}")

    def find(self, operation_id: str) -> Optional[dict]:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM operations WHERE id=?", (operation_id,)).fetchone()
        if row is None:
            return None
        found = dict(row)
        found["response"] = json.loads(row["response"]) if row["response"] else None
        return found

    def items(self, operation_id: str) -> list[dict]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM operation_items WHERE operation_id=? ORDER BY id",
                (operation_id,)).fetchall()
        return [self._item_from_row(row) for row in rows]

    @staticmethod
    def _item_from_row(row: sqlite3.Row) -> dict:
        item = dict(row)
        item["identity"] = json.loads(row["identity"]) if row["identity"] else None
        return item

    def unsettled_operations(self) -> list[dict]:
        """Operations a stopped process left behind: still running, or with a file
        whose metadata was still being written after the response was sent."""
        with self._lock:
            rows = self._connection.execute(
                "SELECT DISTINCT o.id, o.kind FROM operations o"
                " LEFT JOIN operation_items i ON i.operation_id = o.id"
                " WHERE o.status=? OR i.state=? ORDER BY o.created_at",
                (STATUS_RUNNING, STATE_EMBEDDING)).fetchall()
        return [dict(row) for row in rows]

    def record_outcomes(self, operation_id: str, outcomes: dict[int, str]) -> None:
        with self._lock, self._connection:
            self._connection.executemany(
                "UPDATE operation_items SET outcome=?, state=? WHERE id=?",
                [(outcome, STATE_FINISHED, item_id) for item_id, outcome in outcomes.items()])
            self._connection.execute(
                "UPDATE operations SET status=?, updated_at=? WHERE id=?",
                (STATUS_INTERRUPTED, time.time(), operation_id))

    def interrupted_report(self) -> list[dict]:
        """Unacknowledged interrupted operations, with every file's outcome."""
        with self._lock:
            rows = self._connection.execute(
                "SELECT id, kind, created_at FROM operations"
                " WHERE status=? AND acknowledged=0 ORDER BY created_at",
                (STATUS_INTERRUPTED,)).fetchall()
        return [
            {**dict(row), "items": [
                {"source": item["source"], "target": item["target"], "outcome": item["outcome"]}
                for item in self.items(row["id"]) if item["outcome"]
            ]}
            for row in rows
        ]

    def acknowledge_interrupted(self) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                "UPDATE operations SET acknowledged=1 WHERE status=?", (STATUS_INTERRUPTED,))

    def prune(self) -> None:
        """Keep replayable outcomes and crash reports for a while, then let them go."""
        cutoff = time.time() - _RETENTION_SECONDS
        with self._lock, self._connection:
            self._connection.execute(
                "DELETE FROM operation_items WHERE operation_id IN"
                " (SELECT id FROM operations WHERE status != ? AND updated_at < ?)",
                (STATUS_RUNNING, cutoff))
            self._connection.execute(
                "DELETE FROM operations WHERE status != ? AND updated_at < ?",
                (STATUS_RUNNING, cutoff))

    def close(self) -> None:
        with self._lock:
            self._connection.close()


def settled_outcome(item: dict, kind_writes_metadata: bool) -> Optional[str]:
    """The honest outcome for one file of an operation that never finished.

    None for a file that already reported its own result (skipped or failed).
    """
    state = item["state"]
    is_metadata_file = kind_writes_metadata and bool(item["primary_item"])
    if state == STATE_NOT_STARTED:
        return OUTCOME_PENDING
    if state == STATE_FINISHED:
        return OUTCOME_COMPLETED
    if state in (STATE_SKIPPED, STATE_FAILED):
        return None
    if state == STATE_INTENDED:
        found = classify_on_disk(item["action"], item["source"], item["target"], item["identity"])
        return OUTCOME_METADATA_PENDING if found == OUTCOME_COMPLETED and is_metadata_file else found
    return OUTCOME_METADATA_PENDING if is_metadata_file else OUTCOME_COMPLETED


class PathClaims:
    """Which files are being worked on, so overlapping actions refuse, not race.

    A claim lasts from before the first change until the last write: for a rename
    that includes the embed, the sidecars and the catalog update. A path counts by
    its own name, its resolved name and its inode, so aliases of a file collide.
    Claims live in memory on purpose: a restart ends all of the work they protect.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._by_owner: dict[str, set[str]] = {}

    @staticmethod
    def _keys(path: Path) -> set[str]:
        keys = {str(path)}
        try:
            keys.add(str(path.resolve()))
            status = os.stat(path)
            keys.add(f"inode:{status.st_dev}:{status.st_ino}")
        except OSError:
            pass
        return keys

    def claim(self, owner: str, paths: Iterable[Path]) -> bool:
        """Claim every path for ``owner``, or none of them if any is taken."""
        wanted = set().union(*[self._keys(Path(path)) for path in paths])
        with self._lock:
            others = (keys for holder, keys in self._by_owner.items() if holder != owner)
            if any(wanted & keys for keys in others):
                return False
            self._by_owner.setdefault(owner, set()).update(wanted)
            return True

    def release(self, owner: str) -> None:
        with self._lock:
            self._by_owner.pop(owner, None)

    def release_operation(self, operation_id: str) -> None:
        """Release an operation's own claim and those of each of its files."""
        with self._lock:
            for owner in list(self._by_owner):
                if owner == operation_id or owner.startswith(f"{operation_id}:"):
                    del self._by_owner[owner]

    def held(self) -> set[str]:
        with self._lock:
            return set().union(*self._by_owner.values()) if self._by_owner else set()


class AdjustableGate:
    """A concurrency limit that can change while work is queued on it.

    Replacing a semaphore creates a second, independent limit for as long as work
    holds the old one. Here there is only ever one count: lowering the limit admits
    nothing new until enough running work has finished.
    """

    def __init__(self, limit: int):
        self._limit = limit
        self._active = 0
        self._waiters: deque[asyncio.Future] = deque()

    @property
    def active(self) -> int:
        return self._active

    def set_limit(self, limit: int) -> None:
        self._limit = limit
        self._admit_waiters()

    def _admit_waiters(self) -> None:
        while self._waiters and self._active < self._limit:
            waiter = self._waiters.popleft()
            if waiter.done():
                continue
            self._active += 1
            waiter.set_result(None)

    async def __aenter__(self) -> "AdjustableGate":
        if self._active < self._limit and not self._waiters:
            self._active += 1
            return self
        waiter = asyncio.get_running_loop().create_future()
        self._waiters.append(waiter)
        try:
            await waiter
        except asyncio.CancelledError:
            # Admitted in the same tick it was cancelled: give the place back.
            if waiter.done() and not waiter.cancelled():
                self._active -= 1
                self._admit_waiters()
            raise
        return self

    async def __aexit__(self, *_exception) -> None:
        self._active -= 1
        self._admit_waiters()


class ChildProcesses:
    """Every asynchronous child process, so shutdown can kill and reap them all."""

    def __init__(self):
        self._processes: set[asyncio.subprocess.Process] = set()
        self._stopping = False

    async def spawn(self, *command, **options) -> asyncio.subprocess.Process:
        if self._stopping:
            raise RuntimeError("the application is shutting down")
        # A tool given a pinned path needs that descriptor to reach it (S2).
        options.setdefault("pass_fds", inherited_descriptors(command))
        process = await asyncio.create_subprocess_exec(*command, **options)
        self._processes = {known for known in self._processes if known.returncode is None}
        self._processes.add(process)
        return process

    def stop(self) -> None:
        """Refuse new children and kill the running ones."""
        self._stopping = True
        for process in self._processes:
            if process.returncode is None:
                process.kill()

    async def reap(self, timeout_seconds: float) -> None:
        running = [process.wait() for process in self._processes if process.returncode is None]
        if running:
            await asyncio.wait_for(asyncio.gather(*running, return_exceptions=True), timeout_seconds)


child_processes = ChildProcesses()
