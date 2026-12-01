"""
Writing an NFO or poster next to a video without losing what was already there.

The write is atomic, a link is never written through, and a file it replaces is
kept in a backup so a revert can bring it back.
"""

import os
import shutil
import stat
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from app.core.dedupe import FileIdentity
from app.core.file_commit import copy_attributes, flush_to_disk, pinned_entry

ACTION_SIDECAR_CREATED = "sidecar_created"
ACTION_SIDECAR_REPLACED = "sidecar_replaced"
SIDECAR_ACTIONS = frozenset({ACTION_SIDECAR_CREATED, ACTION_SIDECAR_REPLACED})
# The folder in the data directory where a replaced sidecar's undo copy is kept.
SIDECAR_BACKUP_FOLDER = "sidecar-backups"
POSTER_SUFFIX = "-poster.jpg"
_TEMPORARY_PREFIX = ".amm_"


class ForeignSidecarLink(OSError):
    """The sidecar path is a symlink this app did not create."""


@dataclass
class SidecarReceipt:
    path: Path
    backup: Optional[Path]
    before: Optional[FileIdentity]
    after: FileIdentity

    @property
    def action(self) -> str:
        return ACTION_SIDECAR_REPLACED if self.before else ACTION_SIDECAR_CREATED


def _temporary_sibling(path: Path) -> Path:
    return path.with_name(f"{_TEMPORARY_PREFIX}{uuid.uuid4().hex}{path.suffix}")


def _lstat_or_none(path: Path) -> Optional[os.stat_result]:
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None


def _already_holds(path: Path, status: os.stat_result, data: bytes) -> bool:
    return (stat.S_ISREG(status.st_mode) and status.st_nlink == 1
            and status.st_size == len(data) and path.read_bytes() == data)


def is_sidecar_backup(path: Path, backup_directory: Path) -> bool:
    """Whether ``path`` is an undo copy this app keeps: directly inside its backup folder.

    A restore can bring in history rows from an edited archive, so a row's word
    for where its copy lives is not enough (A18).
    """
    try:
        return path.resolve().parent == backup_directory.resolve()
    except (OSError, RuntimeError):
        return False


def copy_replacing(source: Path, destination: Path) -> None:
    """Give ``destination`` a copy of ``source``, link included, in one step."""
    temporary = _temporary_sibling(destination)
    try:
        shutil.copy2(source, temporary, follow_symlinks=False)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def write_sidecar_file(path: Path, data: bytes, link_is_ours: bool,
                       backup_directory: Path, is_allowed=None) -> Optional[SidecarReceipt]:
    """Write ``data`` to ``path``. Returns None if it already held exactly that.

    With ``is_allowed`` every step goes through ``path``'s folder, pinned, so a folder
    swapped for a symlink meanwhile can't redirect the write (S2).
    """
    with pinned_entry(path, is_allowed) as reachable:
        status = _lstat_or_none(reachable)
        is_link = status is not None and stat.S_ISLNK(status.st_mode)
        if is_link and not link_is_ours:
            raise ForeignSidecarLink(f"{path.name} is a link to another file, so it was left as it is")
        if status is not None and _already_holds(reachable, status, data):
            return None

        backup = None
        if status is not None:
            backup_directory.mkdir(parents=True, exist_ok=True)
            backup = backup_directory / f"{uuid.uuid4().hex}-{path.name}"
            shutil.copy2(reachable, backup, follow_symlinks=False)

        temporary = _temporary_sibling(reachable)
        try:
            # Created with a plain open so a new file gets the normal umask permissions.
            with open(temporary, "xb") as stream:
                stream.write(data)
            if status is not None and not is_link:
                copy_attributes(reachable, temporary, replacing_source=True)
            flush_to_disk(temporary)
            os.replace(temporary, reachable)
        except BaseException:
            if backup is not None:
                backup.unlink(missing_ok=True)
            raise
        finally:
            temporary.unlink(missing_ok=True)
        written = FileIdentity.of(os.lstat(reachable))

    before = FileIdentity.of(status) if status is not None else None
    return SidecarReceipt(path, backup, before, written)
