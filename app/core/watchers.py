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
interval, looking at no more than `max_files` files. A subfolder nothing has
happened in is not looked at file by file again (see `FolderMemory`). A folder
with more files to look at than the cap is looked at a slice at a time: each
poll carries on where the last one stopped and starts over at the end, so the
files past the cap are seen too, a few polls later.
"""

import os
import sqlite3
import stat
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from app.core.catalog import file_generation

STATUS_WATCHING = "watching"
STATUS_PAUSED = "paused"
STATUS_UNAVAILABLE = "unavailable"
STATUS_TRUNCATED = "truncated"   # more files than one poll looks at
_SCHEMA_VERSION = 1
# Every this many polls a folder is looked at file by file, whatever is remembered
# of it: ten minutes at the app's 30-second interval.
RECONCILE_EVERY_POLLS = 20


class WatchStore:
    def __init__(self, db_path: Path):
        self._lock = threading.Lock()
        # Where the next walk of a folder too big for one poll carries on. Kept in
        # memory only: after a restart the walk simply starts at the top again.
        self._resume_after: dict[str, int] = {}
        self._memories: dict[str, FolderMemory] = {}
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
            self._memories.pop(path, None)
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

    def resume_after(self, root: str) -> int:
        """How many of the folder's media files the walks so far have got through."""
        return self._resume_after.get(root, 0)

    def set_resume_after(self, root: str, files: int) -> None:
        self._resume_after[root] = files

    def memory(self, root: str) -> "FolderMemory":
        """What is remembered of the folder's subfolders. In memory only, like the
        resume point: after a restart every file is looked at again."""
        return self._memories.setdefault(root, FolderMemory())

    def awaiting_review(self, root: str) -> frozenset[str]:
        """The folder's files that are arriving or sitting in the inbox."""
        with self._lock:
            return frozenset(row["path"] for row in self._conn.execute(
                "SELECT path FROM files WHERE root=? AND reviewed_at IS NULL", (root,)).fetchall())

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


@dataclass
class _Listing:
    signature: tuple[int, int]     # the subfolder's own modification and change times
    names: list[str]               # its media files, in name order
    files: dict[str, dict]         # each one's version at the last look
    since: float                   # when a look first found exactly this


class FolderMemory:
    """What the last looks at a watched folder's subfolders found, so that one
    nothing has happened in is not looked at file by file again.

    A subfolder is left alone once its own times, its file names and every file's
    version have held still for as long as a file must to be admitted. Adding,
    removing, renaming or replacing a file changes the subfolder's own times. A
    file rewritten in place does not, and a network share may report stale times:
    both are caught by the full look every `RECONCILE_EVERY_POLLS` polls. Files
    still waiting for review are looked at on every poll regardless.
    """

    def __init__(self):
        self._listings: dict[str, _Listing] = {}
        self._polls = 0

    def begin_poll(self) -> bool:
        """Count a poll; whether this one looks at every file whatever is remembered."""
        self._polls += 1
        return self._polls % RECONCILE_EVERY_POLLS == 0

    def settled_files(self, directory: str, signature: tuple[int, int], names: list[str],
                      now: float, settle_seconds: float) -> Optional[dict[str, dict]]:
        listing = self._listings.get(directory)
        if listing is None or (listing.signature, listing.names) != (signature, names):
            return None
        return listing.files if now - listing.since >= settle_seconds else None

    def remember(self, directory: str, signature: tuple[int, int], names: list[str],
                 files: dict[str, dict], now: float) -> None:
        before = self._listings.get(directory)
        unchanged = before is not None and (before.signature, before.names, before.files) == (signature, names, files)
        self._listings[directory] = _Listing(signature, names, files, before.since if unchanged else now)


def _folder_signature(directory: str) -> Optional[tuple[int, int]]:
    try:
        status = os.stat(directory)
    except OSError:
        return None
    return status.st_mtime_ns, status.st_ctime_ns


def _file_version(path: Path) -> Optional[dict]:
    try:
        status = path.stat()
    except OSError:
        return None
    return file_generation(status) if stat.S_ISREG(status.st_mode) else None


def walk_media(root: Path, is_media: Callable[[Path], bool], max_files: int, resume_after: int = 0, *,
               memory: Optional[FolderMemory] = None, now: float = 0.0, settle_seconds: float = 0.0,
               reconcile: bool = False, always_look: frozenset[str] = frozenset()
               ) -> tuple[dict[str, dict], bool, int]:
    """The visible media files under `root`, each with its version, looking at no
    more than `max_files` of them.

    The walk is in name order, so it is the same walk every time, and it passes
    over the first `resume_after` media files without looking at them. Returns
    the files, whether this walk covered the whole folder, and where the next
    one should carry on: past the last file looked at, or 0 once the end is
    reached. A file added or removed between two walks shifts that point by one;
    whatever it shifts out of this round is seen in the next.

    With a `memory`, the files of a subfolder that has settled are taken from it
    and do not count against `max_files`, except those in `always_look`;
    `reconcile` looks at every file anyway.
    """
    found: dict[str, dict] = {}
    passed = 0
    looked_at = 0
    for directory, subdirectories, names in os.walk(root):
        subdirectories[:] = sorted(name for name in subdirectories if not name.startswith("."))
        media = [name for name in sorted(names)
                 if not name.startswith(".") and is_media(Path(directory) / name)]
        signature = _folder_signature(directory) if memory is not None else None
        remembered = None
        if signature is not None and not reconcile:
            remembered = memory.settled_files(directory, signature, media, now, settle_seconds)
        versions: dict[str, dict] = {} if remembered is None else remembered
        # ponytail: a subfolder is remembered only when one walk looks at all of it, so a
        # single flat folder above max_files is still looked at slice by slice every round.
        whole = passed >= resume_after
        for name in media:
            path = str(Path(directory) / name)
            passed += 1
            if passed <= resume_after:
                continue
            if remembered is not None and path not in always_look:
                found.update({path: remembered[path]} if path in remembered else {})
                continue
            version = _file_version(Path(path))
            looked_at += 1
            versions.pop(path, None)
            if version is not None:
                found[path] = versions[path] = version
            if looked_at >= max_files:
                return found, False, passed
        if signature is not None and remembered is None and whole:
            memory.remember(directory, signature, media, versions, now)
    return found, resume_after == 0, 0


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
    memory = store.memory(root["path"])
    seen, complete, carry_on_after = walk_media(
        path, is_media, max_files, store.resume_after(root["path"]),
        memory=memory, now=now, settle_seconds=stable_seconds, reconcile=memory.begin_poll(),
        always_look=store.awaiting_review(root["path"]))
    store.set_resume_after(root["path"], carry_on_after)
    done = organized(list(seen))
    store.observe(root["path"], {p: v for p, v in seen.items() if p not in done}, now, stable_seconds,
                  complete=complete)
    status = STATUS_WATCHING if complete else STATUS_TRUNCATED
    store.set_status(root["path"], status, now)
    return status
