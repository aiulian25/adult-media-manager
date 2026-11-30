"""
Rename history tracking with undo support.
"""

import errno
import os
import json
import threading
from contextlib import nullcontext
from pathlib import Path
from datetime import datetime
from dataclasses import dataclass, asdict, fields
from typing import Optional

from app.core.dedupe import FileIdentity
from app.core.file_commit import (
    PathRefused, commit_without_overwrite, flush_to_disk, is_respelling, keep_unreadable_copy,
    move_across_filesystems, pinned_entry, pinned_file, rename_respelling,
)
from app.core.operations import PathBusyError
from app.core.sidecars import (
    ACTION_SIDECAR_REPLACED, POSTER_SUFFIX, SIDECAR_ACTIONS, SIDECAR_BACKUP_FOLDER, SidecarReceipt,
    copy_replacing, is_sidecar_backup,
)


# Actions that created or moved a file and can therefore be reverted:
#   "move"     → move the file back to its original location.
#   "copy"/"hardlink"/"symlink" → remove the created file/link (original intact).
# "test" (dry run) and "undo" (already a revert) are intentionally excluded.
_FILE_ACTIONS = frozenset({"move", "copy", "hardlink", "symlink"})
REVERTIBLE_ACTIONS = _FILE_ACTIONS | SIDECAR_ACTIONS

# Actions whose revert deletes a file that holds its own data, which is only safe
# while the original it came from still exists. A symlink holds no data.
_DATA_BEARING_ACTIONS = frozenset({"copy", "hardlink"})

CODE_TARGET_CHANGED = "target_changed"
CODE_BUSY = "busy"
CODE_SOURCE_MISSING = "source_missing"
CODE_LEGACY_UNVERIFIED = "legacy_unverified"
CODE_FORBIDDEN = "forbidden"
CODE_ALREADY_REVERTED = "already_reverted"

# Reasons Undo Last moves on to an older move instead of stopping.
_UNDO_SKIP_CODES = frozenset({
    CODE_ALREADY_REVERTED, "source_exists", "not_revertible", CODE_TARGET_CHANGED,
})


@dataclass
class HistoryEntry:
    """A rename history entry."""
    id: str
    timestamp: str
    old_path: str
    new_path: str
    action: str
    success: bool
    error: Optional[str] = None
    # Shared id stamped on a video and its companion sidecars renamed by the
    # same operation (F10), so Revert/Undo restores the whole set together.
    # Default None keeps pre-upgrade history.json loadable (absent key → None).
    group_id: Optional[str] = None
    # What the operation left at new_path, as FileIdentity fields. A path alone
    # proves nothing: Revert may only act on the object this receipt describes.
    # None on records from before receipts existed, and those never authorize a
    # deletion.
    result_identity: Optional[dict] = None
    # For a replaced sidecar: what was there before, so restoring it can keep older
    # receipts for the same path valid. old_path holds its backup.
    prior_identity: Optional[dict] = None
    # Set when this entry was reverted. Terminal, so the path being used again
    # later can never make the same entry act twice.
    reverted_at: Optional[str] = None


_ENTRY_FIELDS = frozenset(entry_field.name for entry_field in fields(HistoryEntry))


def entry_from_row(row) -> Optional[HistoryEntry]:
    """A stored row as an entry (A12). Fields a newer version added are ignored; a
    row that is missing a required field, or is not a row at all, gives None."""
    if not isinstance(row, dict):
        return None
    try:
        return HistoryEntry(**{key: value for key, value in row.items() if key in _ENTRY_FIELDS})
    except TypeError:
        return None


class RenameHistory:
    """
    Tracks rename operations for undo support.
    Persists history to JSON file.
    """
    
    def __init__(self, history_file: Path, sidecar_backup_dir: Optional[Path] = None):
        """
        Initialize history tracker.
        
        Args:
            history_file: Path to history JSON file
            sidecar_backup_dir: where replaced sidecars' undo copies live; by
                default the folder beside the history file, as the app lays it out
        """
        self.history_file = history_file
        self._sidecar_backup_dir = sidecar_backup_dir or history_file.parent / SIDECAR_BACKUP_FOLDER
        self.entries: list[HistoryEntry] = []
        # False when the file couldn't be read and no copy of it could be kept:
        # then nothing is ever written over it (A11).
        self._writable = True
        self._lock = threading.Lock()  # Serialise concurrent batch writes
        # One revert at a time: each checks state and then acts on the filesystem,
        # and may run for minutes in a worker thread on a cross-filesystem move.
        self._revert_lock = threading.RLock()
        # Bound history size so the (full-file) save never grows unbounded.
        # AMM_HISTORY_MAX=0 disables the cap.  Same default on every build target.
        try:
            self._max_entries = int(os.getenv("AMM_HISTORY_MAX", "10000"))
        except ValueError:
            self._max_entries = 10000
        if self._max_entries < 0:
            self._max_entries = 0
        self._load()
    
    def _load(self):
        """Load history from file, keeping every row that can be read (A12).

        One unreadable row, or a field from a newer version, used to empty the
        whole history, which the next save then made permanent. Whatever is left
        out now gets its original file copied aside first.
        """
        if not self.history_file.exists():
            return
        try:
            with open(self.history_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except (OSError, ValueError) as error:
            self._set_aside(f"it could not be read ({error})")
            return
        if not isinstance(data, list):
            self._set_aside("it does not hold a list of rows")
            return
        self.entries = [entry for entry in map(entry_from_row, data) if entry is not None]
        dropped = len(data) - len(self.entries)
        if dropped:
            self._set_aside(f"{dropped} of its rows could not be read")

    def _set_aside(self, reason: str) -> None:
        """Keep a copy of the file as it was, then save what was readable over it, so
        the next start finds a good file. Without a copy, it is never written over."""
        self._writable = keep_unreadable_copy(self.history_file, reason) is not None
        if self._writable:
            self._write_locked()
    
    def _save(self):
        """Save history to file atomically (must be called with self._lock held).

        Writes to a temp file then os.replace()s it into place so a crash mid-
        write can never leave a truncated/corrupt history.json (which would
        break undo).  Mirrors the atomic-write pattern used for settings.json.
        """
        try:
            self._write_locked()
        except Exception as e:
            print(f"Error saving history: {e}")

    def _write_locked(self):
        if not self._writable:
            raise OSError(errno.EROFS, "history.json could not be read and no copy of it could be kept, "
                                       "so it is not written over", str(self.history_file))
        self.history_file.parent.mkdir(parents=True, exist_ok=True)
        data = [asdict(entry) for entry in self.entries]
        tmp = Path(str(self.history_file) + ".tmp")
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        flush_to_disk(tmp)
        os.replace(tmp, self.history_file)

    def replace_all(self, entries: list[dict]) -> None:
        """Replace the whole history with restored rows (R11). Raises if it cannot be saved."""
        restored = [entry_from_row(entry) for entry in entries]
        if None in restored:
            raise ValueError("A history row in the backup could not be read")
        with self._lock:
            previous, self.entries = self.entries, restored
            try:
                self._write_locked()
            except BaseException:
                self.entries = previous
                raise

    def _trim_locked(self):
        """Bound history to the most recent _max_entries (lock must be held)."""
        cap = self._max_entries
        if cap and len(self.entries) > cap:
            self._discard_backups(self.entries[:-cap])
            self.entries = self.entries[-cap:]

    @staticmethod
    def _discard_backups(entries: list[HistoryEntry]) -> None:
        """A backup only exists for its history row, so it leaves with the row."""
        for entry in entries:
            if entry.action == ACTION_SIDECAR_REPLACED:
                Path(entry.old_path).unlink(missing_ok=True)

    @staticmethod
    def _make_entry(
        old_path: Path,
        new_path: Path,
        action: str,
        success: bool,
        error: Optional[str] = None,
        group_id: Optional[str] = None,
        result_identity: Optional[FileIdentity] = None,
    ) -> HistoryEntry:
        now = datetime.now()
        return HistoryEntry(
            id=now.isoformat(),
            timestamp=now.strftime("%Y-%m-%d %H:%M:%S"),
            old_path=str(old_path),
            new_path=str(new_path),
            action=action,
            success=success,
            error=error,
            group_id=group_id,
            result_identity=asdict(result_identity) if result_identity else None,
        )

    def add_entry(
        self,
        old_path: Path,
        new_path: Path,
        action: str,
        success: bool,
        error: Optional[str] = None,
    ):
        """
        Add a single history entry (one disk write).

        Args:
            old_path: Original file path
            new_path: New file path
            action: Rename action type
            success: Whether operation succeeded
            error: Error message if failed
        """
        entry = self._make_entry(old_path, new_path, action, success, error)
        with self._lock:
            self.entries.append(entry)
            self._trim_locked()
            self._save()

    def add_entries(self, items: list[tuple]):
        """
        Append many entries with a SINGLE disk write.

        Each item is a tuple
        ``(old_path, new_path, action, success[, error[, group_id[, result_identity]]])``.
        Used by the batch rename endpoint so an N-file batch performs one save
        instead of N full-file rewrites (previously O(n²) per batch).
        """
        if not items:
            return
        new_entries = [self._make_entry(*item) for item in items]
        with self._lock:
            self.entries.extend(new_entries)
            self._trim_locked()
            self._save()
    
    def _group_for_sidecar(self, path: Path) -> Optional[str]:
        """The rename group of the video this sidecar belongs to, if there is one."""
        name = path.name.removesuffix(POSTER_SUFFIX) if path.name.endswith(POSTER_SUFFIX) else path.stem
        wanted = path.with_name(name)
        for entry in reversed(self.entries):
            if (entry.group_id and entry.success and not entry.reverted_at
                    and entry.action in _FILE_ACTIONS
                    and Path(entry.new_path).with_suffix("") == wanted):
                return entry.group_id
        return None

    def link_is_ours(self, path: Path) -> bool:
        """Whether a symlink at ``path`` came from one of this app's renames."""
        return any(e.new_path == str(path) and e.action == "symlink" and e.success
                   and not e.reverted_at for e in reversed(self.entries))

    def add_sidecar_receipt(self, receipt: SidecarReceipt) -> None:
        """Record a written sidecar in its video's group, so it reverts with it."""
        entry = self._make_entry(receipt.backup or "", receipt.path, receipt.action, True, None,
                                 self._group_for_sidecar(receipt.path), receipt.after)
        entry.prior_identity = asdict(receipt.before) if receipt.before else None
        # A companion renamed to this path now holds what was just written.
        self.record_rewrites([(receipt.path, receipt.before, receipt.after)])
        with self._lock:
            self.entries.append(entry)
            self._trim_locked()
            self._save()

    def record_rewrites(self, rewrites: list[tuple], include_sidecars: bool = False) -> None:
        """Move receipts forward after AMM itself rewrote files (one disk write).

        Each item is ``(path, before, after)`` with FileIdentity values measured
        around the rewrite. Embedding replaces the file a rename just produced, so
        without this every embedded file would look tampered with. Only a receipt
        still matching ``before`` moves, so a change made before AMM's rewrite
        stays detectable. A sidecar receipt describes one write and stays as it is,
        so reverting an older write can't discard a newer one; only undoing the newer
        write moves it (``include_sidecars``).
        """
        wanted = {str(path): (before, after) for path, before, after in rewrites
                  if before and after and before != after}
        if not wanted:
            return
        with self._lock:
            changed = False
            for entry in reversed(self.entries):
                identities = wanted.get(entry.new_path)
                if not identities or entry.reverted_at or not entry.result_identity:
                    continue
                if entry.action in SIDECAR_ACTIONS and not include_sidecars:
                    continue
                before, after = identities
                if entry.result_identity == asdict(before):
                    entry.result_identity = asdict(after)
                    changed = True
                    wanted.pop(entry.new_path)
            if changed:
                self._save()

    def get_recent(self, limit: int = 50) -> list[HistoryEntry]:
        """
        Get recent history entries.
        
        Args:
            limit: Maximum number of entries
            
        Returns:
            List of recent entries (newest first)
        """
        return list(reversed(self.entries[-limit:]))
    
    def get_entry(self, entry_id: str) -> Optional[HistoryEntry]:
        """Return the entry with the given id, or None if not found."""
        for entry in self.entries:
            if entry.id == entry_id:
                return entry
        return None

    def is_revertible(self, entry: HistoryEntry) -> bool:
        """Whether this entry can still be offered for revert (no filesystem check)."""
        return (bool(entry.success)
                and entry.action in REVERTIBLE_ACTIONS
                and not entry.reverted_at
                and entry.old_path != entry.new_path)

    @staticmethod
    def _names_same_path(first: Path, second: Path) -> bool:
        """Same location, without following the last component: a symlink to its
        original is a different path, and removing it is the correct revert."""
        return (first.parent.resolve() / first.name
                == second.parent.resolve() / second.name)

    @staticmethod
    def _revert_blocker(entry: HistoryEntry, old_path: Path, new_path: Path) -> Optional[str]:
        """Why this revert must not touch the filesystem, or None if it may."""
        is_move = entry.action == "move"
        if not os.path.lexists(new_path):
            return CODE_ALREADY_REVERTED
        if is_move and os.path.lexists(old_path) and not is_respelling(new_path, old_path):
            return "source_exists"
        if entry.result_identity is None:
            # Moving back destroys nothing, so an old record may still do that.
            # Deleting needs proof the record cannot give.
            return None if is_move else CODE_LEGACY_UNVERIFIED
        if asdict(FileIdentity.of(os.lstat(new_path))) != entry.result_identity:
            return CODE_TARGET_CHANGED
        if entry.action in _DATA_BEARING_ACTIONS and not old_path.exists():
            return CODE_SOURCE_MISSING
        return None

    @staticmethod
    def _move_back(new_path: Path, old_path: Path, is_allowed) -> None:
        # ponytail: mkdir follows the path, so a folder swapped meanwhile can get an
        # empty folder made outside; nothing moves there, the pin below refuses it.
        old_path.parent.mkdir(parents=True, exist_ok=True)
        with pinned_entry(old_path, is_allowed) as destination:
            if is_respelling(new_path, destination):
                rename_respelling(new_path, destination)
                return
            try:
                commit_without_overwrite(new_path, destination)
            except OSError as rename_error:
                if rename_error.errno != errno.EXDEV:
                    raise
                with pinned_file(new_path, is_allowed) as data:
                    move_across_filesystems(new_path, destination, read_from=data)

    def _restore_sidecar(self, entry: HistoryEntry, path: Path) -> None:
        """Undo one sidecar write. Marks the entry reverted, so the rewrites below
        move the older receipts for this path and not this one."""
        if entry.action != ACTION_SIDECAR_REPLACED:
            path.unlink()
            return
        backup = Path(entry.old_path)
        copy_replacing(backup, path)
        entry.reverted_at = datetime.now().isoformat()
        restored = FileIdentity.of(os.lstat(path))
        for identity in (entry.result_identity, entry.prior_identity):
            self.record_rewrites([(entry.new_path, FileIdentity(**identity), restored)], include_sidecars=True)
        backup.unlink(missing_ok=True)

    def _sidecar_blocker(self, entry: HistoryEntry, path: Path) -> Optional[str]:
        if not os.path.lexists(path):
            return CODE_ALREADY_REVERTED
        if asdict(FileIdentity.of(os.lstat(path))) != entry.result_identity:
            return CODE_TARGET_CHANGED
        if entry.action == ACTION_SIDECAR_REPLACED and not os.path.lexists(entry.old_path):
            return CODE_SOURCE_MISSING
        return None

    def _apply_revert(self, entry: HistoryEntry, old_path: Path, new_path: Path,
                      is_allowed) -> Optional[str]:
        """Make the change on disk, or return why it must not happen."""
        is_sidecar = entry.action in SIDECAR_ACTIONS
        # A record of "copying a file onto itself": deleting new_path
        # would delete the source. Older versions wrote these.
        if not is_sidecar and self._names_same_path(old_path, new_path):
            return "not_revertible"
        if not os.path.lexists(new_path):
            return CODE_ALREADY_REVERTED
        # Checked and changed through its folder, pinned, so a folder swapped for a
        # symlink meanwhile can't redirect the change (S2).
        with pinned_entry(new_path, is_allowed) as reachable:
            if is_sidecar:
                blocker = self._sidecar_blocker(entry, reachable)
                if not blocker:
                    self._restore_sidecar(entry, reachable)
                return blocker
            blocker = self._revert_blocker(entry, old_path, reachable)
            if blocker:
                return blocker
            if entry.action == "move":
                self._move_back(reachable, old_path, is_allowed)
            else:
                reachable.unlink()
            return None

    def _record_reverted(self, entry: HistoryEntry) -> None:
        entry.reverted_at = datetime.now().isoformat()
        # A sidecar's old_path is an internal backup, not a place the file came from.
        came_from = entry.new_path if entry.action in SIDECAR_ACTIONS else entry.old_path
        self.add_entry(entry.new_path, came_from, "undo", True)

    def mark_reverted(self, entry_id: str) -> bool:
        """Record a revert a crash cut short. False if already recorded or unknown."""
        entry = self.get_entry(entry_id)
        if entry is None or entry.reverted_at:
            return False
        self._record_reverted(entry)
        return True

    def has_receipt(self, old_path: str, new_path: str, action: str) -> bool:
        return any(e.old_path == old_path and e.new_path == new_path and e.action == action
                   for e in self.entries)

    def revert_entry(self, entry: HistoryEntry, is_allowed=None,
                     on_reverted=None, guard=None) -> tuple[bool, str]:
        """
        Revert a single rename / copy / link operation.

        Returns ``(success, code)`` where code is one of:
          ``ok`` · ``not_revertible`` · ``already_reverted`` · ``source_exists``
          · ``target_changed`` (not what the operation left there)
          · ``source_missing`` (deleting would remove the only copy)
          · ``legacy_unverified`` (old record, no proof for a deletion)
          · ``forbidden`` · ``busy`` (another operation holds the file) · ``error``.
        On success an ``"undo"`` entry is appended so the action is itself logged.

        ``is_allowed``: optional ``Callable[[Path], bool]`` used to confine the
        move/delete to permitted roots, checked again on the pinned folders the
        change acts through (S2).  It is injected by the endpoint layer so
        this core class stays decoupled from the Docker/native path allowlist —
        no platform-specific logic lives here, so behaviour is identical on every
        build target.

        ``on_reverted``: optional ``Callable[[HistoryEntry], None]`` run after a
        successful revert, so the endpoint layer can reconcile the catalog.

        ``guard``: optional ``Callable[[HistoryEntry], ContextManager]`` entered
        around the change. It claims the files and records the intent, and raises
        PathBusyError when the files are taken.
        """
        action = entry.action
        old_path = Path(entry.old_path)
        new_path = Path(entry.new_path)

        if not entry.success or action not in REVERTIBLE_ACTIONS:
            return False, "not_revertible"

        # Security: never move or delete anything outside the allowed roots.
        is_sidecar = action in SIDECAR_ACTIONS
        # A sidecar's old_path is its backup in the app's own data folder.
        if is_allowed is not None and not (is_allowed(new_path) and (is_sidecar or is_allowed(old_path))):
            return False, CODE_FORBIDDEN
        # Restoring this copies old_path over the sidecar and then deletes old_path.
        if action == ACTION_SIDECAR_REPLACED and not is_sidecar_backup(old_path, self._sidecar_backup_dir):
            return False, CODE_FORBIDDEN

        with self._revert_lock:
            if entry.reverted_at:
                return False, CODE_ALREADY_REVERTED
            try:
                with guard(entry) if guard is not None else nullcontext():
                    refusal = self._apply_revert(entry, old_path, new_path, is_allowed)
                    if refusal:
                        return False, refusal
                    self._record_reverted(entry)
            except PathBusyError:
                return False, CODE_BUSY
            except PathRefused:
                return False, CODE_FORBIDDEN
            except Exception as e:
                print(f"Error reverting {action} {new_path} -> {old_path}: {e}")
                return False, "error"

        if on_reverted is not None:
            on_reverted(entry)
        return True, "ok"

    def revert_group(self, group_id: str, is_allowed=None,
                     on_reverted=None, guard=None) -> list[tuple[str, bool, str]]:
        """Revert every successful, revertible entry sharing ``group_id`` (F10).

        Sidecar writes are undone first, newest first, so a companion that was
        overwritten has its old content back before it moves. The rest follow in
        append order — the video, then its companions. A sidecar reports only a
        problem: the outcome list stays one row per file the user renamed. Each member goes
        through :meth:`revert_entry`, so per-member action semantics, root
        confinement and the "undo" audit rows are identical to a single revert.

        Returns ``[(new_path, ok, code), ...]`` — one outcome per member.
        """
        if not group_id:
            return []
        members = [
            e for e in list(self.entries)
            if e.group_id == group_id
            and e.success and e.action in REVERTIBLE_ACTIONS
        ]
        file_members = [e for e in members if e.action not in SIDECAR_ACTIONS]
        results: list[tuple[str, bool, str]] = []
        with self._revert_lock:
            for e in self._sidecars_to_undo(members, file_members):
                ok, code = self.revert_entry(e, is_allowed=is_allowed, on_reverted=on_reverted,
                                             guard=guard)
                if not ok and code != CODE_ALREADY_REVERTED:
                    results.append((e.new_path, ok, code))
            for e in file_members:
                ok, code = self.revert_entry(e, is_allowed=is_allowed, on_reverted=on_reverted,
                                             guard=guard)
                results.append((e.new_path, ok, code))
        return results

    def _will_stay(self, entry: HistoryEntry) -> bool:
        """Whether a file's revert would be refused, so what belongs to it stays too."""
        if entry.reverted_at:
            return False
        try:
            blocker = self._revert_blocker(entry, Path(entry.old_path), Path(entry.new_path))
        except OSError:
            return True
        return blocker not in (None, CODE_ALREADY_REVERTED)

    def _sidecars_to_undo(self, members: list[HistoryEntry],
                          file_members: list[HistoryEntry]) -> list[HistoryEntry]:
        """Newest first. None if the video is staying where it is, because then its
        NFO and poster still belong with it."""
        if file_members and self._will_stay(file_members[0]):
            return []
        staying = {e.new_path for e in file_members if self._will_stay(e)}
        return [e for e in reversed(members)
                if e.action in SIDECAR_ACTIONS and e.new_path not in staying]

    def undo_last(self, is_allowed=None, on_reverted=None, guard=None) -> tuple[Optional[HistoryEntry], Optional[list]]:
        """
        Undo the most recent *move* that can still be reverted.

        Kept move-only for backward-compatible "Undo Last" semantics; per-entry
        :meth:`revert_entry` handles copy/hardlink/symlink. When the found move
        belongs to a rename group (F10), the WHOLE group is reverted — video and
        companion sidecars together (this also covers the case where the newest
        move row is a companion, not the video).

        Returns ``(entry, group_results)``: the undone entry (or None when
        nothing could be undone) and the per-file outcome list for grouped
        renames (None for ungrouped legacy entries). A move whose files another
        operation holds stops the search: the entry is None and the outcomes carry
        ``busy``, because undoing an older move instead would be the wrong file.
        """
        for entry in reversed(self.entries):
            if entry.success and entry.action == "move":
                if entry.group_id:
                    results = self.revert_group(entry.group_id, is_allowed=is_allowed,
                                                on_reverted=on_reverted, guard=guard)
                    if any(ok for _, ok, _ in results):
                        return entry, results
                    codes = {code for _, ok, code in results if not ok}
                    if CODE_BUSY in codes:
                        return None, results
                    # Fully-reverted/blocked groups don't stop the search —
                    # mirror the single-entry semantics below.
                    if codes and codes <= _UNDO_SKIP_CODES:
                        continue
                    return None, None
                ok, code = self.revert_entry(entry, is_allowed=is_allowed,
                                             on_reverted=on_reverted, guard=guard)
                if ok:
                    return entry, None
                if code == CODE_BUSY:
                    return None, [(entry.new_path, False, code)]
                # A move that can't be undone shouldn't stop the search — keep
                # looking further back (original behaviour). forbidden/error are
                # hard stops.
                if code in _UNDO_SKIP_CODES:
                    continue
                return None, None
        return None, None
    
    def clear(self):
        """Clear all history."""
        with self._lock:
            self._discard_backups(self.entries)
            self.entries = []
            self._save()


# Global history instance (initialized in main.py)
history: Optional[RenameHistory] = None
