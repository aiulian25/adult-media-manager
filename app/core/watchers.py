"""Watched folders and the review inbox (R02).

New arrivals used to need a manual scan each time, and a scan could catch a
download that was still being written. A watched folder is polled; a media file
joins the inbox only once its size and modification time have held still for
`stable_seconds`, and nothing is organized until the user reviews the inbox.

Each file is one row keyed by path, so seeing it again changes nothing; a file
renamed within the folder keeps its row (same device and inode); a replaced file
(new version at the same path) leaves the inbox and re-enters once stable again.

A folder whose device is no longer the one it was added on — an unmounted share
leaves its empty mount point behind — is reported unavailable and left
untouched, so a disconnected drive empties neither the inbox nor anything else.
The watcher only reads the library; it never writes the catalog.

Polling, not filesystem events: it works the same on local disks, NFS and SMB,
needs no extra dependency, and its cost is one directory walk per folder per
interval, capped at `max_files` files.
"""

import os
import sqlite3
import stat
import threading
from pathlib import Path
from typing import Callable, Optional

from app.core.catalog import file_generation

STATUS_WATCHING = "watching"
STATUS_PAUSED = "paused"
STATUS_UNAVAILABLE = "unavailable"
STATUS_TRUNCATED = "truncated"   # more files than one poll looks at
_SCHEMA_VERSION = 1


class WatchStore:
    def __init__(self, db_path: Path):
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock, self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS roots (
                       path       TEXT PRIMARY KEY,
                       device     INTEGER NOT NULL,
                       paused     INTEGER NOT NULL DEFAULT 0,
                       status     TEXT NOT NULL,
                       added_at   REAL NOT NULL,
                       checked_at REAL
                   )""")
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS files (
                       path        TEXT PRIMARY KEY,
                       root        TEXT NOT NULL,
                       size        INTEGER NOT NULL,
                       modified_ns INTEGER NOT NULL,
                       device      INTEGER NOT NULL,
                       inode       INTEGER NOT NULL,
                       changed_at  REAL NOT NULL,
                       admitted_at REAL,
                       reviewed_at REAL
                   )""")
            self._conn.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")

    # ── folders ──────────────────────────────────────────────────────────────
    def add_root(self, path: str, device: int, now: float) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO roots (path, device, status, added_at) VALUES (?, ?, ?, ?)",
                (path, device, STATUS_WATCHING, now))

    def remove_root(self, path: str) -> bool:
        """Stop watching; the folder's inbox rows go with it, its files are untouched."""
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM files WHERE root=?", (path,))
            return self._conn.execute("DELETE FROM roots WHERE path=?", (path,)).rowcount > 0

    def set_paused(self, path: str, paused: bool) -> bool:
        status = STATUS_PAUSED if paused else STATUS_WATCHING
        with self._lock, self._conn:
            return self._conn.execute("UPDATE roots SET paused=?, status=? WHERE path=?",
                                      (int(paused), status, path)).rowcount > 0

    def roots(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM roots ORDER BY path").fetchall()
            pending = dict(self._conn.execute(
                "SELECT root, COUNT(*) FROM files WHERE admitted_at IS NOT NULL AND reviewed_at IS NULL "
                "GROUP BY root").fetchall())
        return [{"path": r["path"], "device": r["device"], "paused": bool(r["paused"]), "status": r["status"],
                 "checked_at": r["checked_at"], "inbox": pending.get(r["path"], 0)} for r in rows]

    def set_status(self, path: str, status: str, now: float) -> None:
        with self._lock, self._conn:
            self._conn.execute("UPDATE roots SET status=?, checked_at=? WHERE path=?", (status, now, path))

    # ── inbox ────────────────────────────────────────────────────────────────
    def inbox(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT path, root, size, admitted_at FROM files "
                "WHERE admitted_at IS NOT NULL AND reviewed_at IS NULL ORDER BY admitted_at, path").fetchall()
        return [dict(row) for row in rows]

    def claim(self, paths: list[str], now: float) -> int:
        """The user took these into a review: they leave the inbox until they change."""
        with self._lock, self._conn:
            return sum(self._conn.execute(
                "UPDATE files SET reviewed_at=? WHERE path=? AND admitted_at IS NOT NULL AND reviewed_at IS NULL",
                (now, path)).rowcount for path in paths)

    # ── one poll ─────────────────────────────────────────────────────────────
    def observe(self, root: str, seen: dict[str, dict], now: float, stable_seconds: float,
                complete: bool = True) -> None:
        """Apply one walk of `root`: `seen` maps each media path to its version.
        Only a complete walk can tell that a file is gone."""
        with self._lock, self._conn:
            if not self._conn.execute("SELECT 1 FROM roots WHERE path=?", (root,)).fetchone():
                return   # removed while this walk ran
            known = {row["path"]: row for row in self._conn.execute(
                "SELECT * FROM files WHERE root=?", (root,)).fetchall()}
            gone = {path: row for path, row in known.items() if complete and path not in seen}
            by_identity = {(row["device"], row["inode"], row["size"]): path for path, row in gone.items()}
            for path, version in seen.items():
                row = known.get(path)
                moved_from = None if row else by_identity.pop(
                    (version["device"], version["inode"], version["size"]), None)
                if moved_from:
                    # Renamed within the folder: the same file, so the same row.
                    self._conn.execute("UPDATE files SET path=? WHERE path=?", (path, moved_from))
                    gone.pop(moved_from, None)
                    row = known[moved_from]
                if row is None:
                    self._conn.execute(
                        "INSERT INTO files (path, root, size, modified_ns, device, inode, changed_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (path, root, version["size"], version["modified_ns"], version["device"],
                         version["inode"], now))
                    continue
                if (row["size"], row["modified_ns"]) != (version["size"], version["modified_ns"]):
                    # Still being written, or replaced: wait for it to hold still again.
                    self._conn.execute(
                        "UPDATE files SET size=?, modified_ns=?, device=?, inode=?, changed_at=?, "
                        "admitted_at=NULL, reviewed_at=NULL WHERE path=?",
                        (version["size"], version["modified_ns"], version["device"], version["inode"],
                         now, path))
                    continue
                if row["admitted_at"] is None and now - row["changed_at"] >= stable_seconds:
                    self._conn.execute("UPDATE files SET admitted_at=? WHERE path=?", (now, path))
            for path in gone:
                self._conn.execute("DELETE FROM files WHERE path=?", (path,))

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def walk_media(root: Path, is_media: Callable[[Path], bool], max_files: int) -> tuple[dict[str, dict], bool]:
    """Every visible media file under `root` with its version, and whether the cap cut the walk short."""
    found: dict[str, dict] = {}
    for directory, subdirectories, names in os.walk(root):
        subdirectories[:] = [name for name in subdirectories if not name.startswith(".")]
        for name in names:
            path = Path(directory) / name
            if name.startswith(".") or not is_media(path):
                continue
            try:
                status = path.stat()
            except OSError:
                continue
            if not stat.S_ISREG(status.st_mode):
                continue
            found[str(path)] = file_generation(status)
            if len(found) >= max_files:
                return found, True
    return found, False


def root_device(root: Path) -> Optional[int]:
    try:
        return root.stat().st_dev if root.is_dir() else None
    except OSError:
        return None


def poll_root(store: WatchStore, root: dict, *, is_media: Callable[[Path], bool],
              organized: Callable[[list[str]], set[str]], now: float, stable_seconds: float,
              max_files: int) -> str:
    """One look at one watched folder (a row from `WatchStore.roots`). Returns its status."""
    path = Path(root["path"])
    if root["paused"]:
        return STATUS_PAUSED
    if root_device(path) != root["device"]:
        store.set_status(root["path"], STATUS_UNAVAILABLE, now)
        return STATUS_UNAVAILABLE
    seen, truncated = walk_media(path, is_media, max_files)
    done = organized(list(seen))
    store.observe(root["path"], {p: v for p, v in seen.items() if p not in done}, now, stable_seconds,
                  complete=not truncated)
    status = STATUS_TRUNCATED if truncated else STATUS_WATCHING
    store.set_status(root["path"], status, now)
    return status
