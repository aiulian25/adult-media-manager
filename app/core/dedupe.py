"""Whole-file proof and conditional commit for duplicate resolution (F01).

OSHash samples only the first and last 64 KiB, so it finds candidates but cannot
prove two files are the same. Nothing may be deleted or replaced on its word:
equal size plus a full SHA-256 is the proof, and the identity recorded while
proving it must still hold at the moment of the commit.

Pure stdlib and identical on every build target.
"""

import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from app.core.file_commit import pinned_entry

HASH_CHUNK_BYTES = 1024 * 1024

# Response codes. The first four predate F01 and the UI already handles them.
CODE_NOT_FOUND = "not_found"
CODE_HASH_FAILED = "hash_failed"
CODE_HASH_MISMATCH = "hash_mismatch"
CODE_NOT_SAME_FILESYSTEM = "not_same_fs"
CODE_NOT_REGULAR_FILE = "not_regular_file"
CODE_CHANGED_DURING_VERIFY = "changed_during_verify"
CODE_CHANGED = "changed"
CODE_OK = "ok"
CODE_ALREADY_LINKED = "already_linked"
CODE_ERROR = "error"


class NotRegularFileError(Exception):
    """The path is a symlink, FIFO, device or directory."""


class FileChangedError(Exception):
    """The file is no longer the object that was inspected."""


@dataclass(frozen=True)
class FileIdentity:
    """Which object a path names, and its content version.

    Link count and ctime are left out on purpose: linking the kept file to its
    duplicates changes both without changing a byte of content.
    """
    device: int
    inode: int
    size: int
    modified_ns: int

    @classmethod
    def of(cls, status: os.stat_result) -> "FileIdentity":
        return cls(status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns)

    @property
    def data_key(self) -> tuple[int, int]:
        return (self.device, self.inode)


@dataclass(frozen=True)
class FileSnapshot:
    identity: FileIdentity
    link_count: int


def snapshot_regular_file(path: Path) -> FileSnapshot:
    """Record what ``path`` itself names, without following a final symlink."""
    status = os.lstat(path)
    if not stat.S_ISREG(status.st_mode):
        raise NotRegularFileError(str(path))
    return FileSnapshot(FileIdentity.of(status), status.st_nlink)


def sha256_of_unchanged_file(path: Path, expected: FileIdentity) -> str:
    """Hash the whole file, refusing if it is not ``expected`` throughout."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as opened:
        if FileIdentity.of(os.fstat(opened.fileno())) != expected:
            raise FileChangedError(str(path))
        digest = hashlib.sha256()
        # Bounded by the recorded size: a file still being appended to must end
        # in the refusal below, not keep this loop reading for as long as it grows.
        remaining = expected.size
        while remaining > 0:
            chunk = opened.read(min(HASH_CHUNK_BYTES, remaining))
            if not chunk:
                break
            digest.update(chunk)
            remaining -= len(chunk)
        if FileIdentity.of(os.fstat(opened.fileno())) != expected:
            raise FileChangedError(str(path))
    return digest.hexdigest()


def identity_matches(path: Path, expected: FileIdentity) -> bool:
    """True when ``path`` still names ``expected``; a vanished path does not."""
    try:
        return FileIdentity.of(os.lstat(path)) == expected
    except FileNotFoundError:
        return False


def replace_with_hardlink(keep_path: Path, duplicate_path: Path,
                          keep_identity: FileIdentity,
                          duplicate_identity: FileIdentity) -> bool:
    """Atomically point ``duplicate_path`` at the kept file's data.

    Returns False, leaving ``duplicate_path`` untouched, if either file stopped
    being what was verified. The temporary name is inspected after linking, so
    the link is known to carry the verified object rather than whatever the kept
    path named a moment earlier. os.link refuses an existing name, so a foreign
    file already using the temporary name is never overwritten or cleaned up.
    """
    temporary_link = duplicate_path.with_suffix(duplicate_path.suffix + ".amm_ln")
    os.link(keep_path, temporary_link, follow_symlinks=False)
    try:
        verified = (identity_matches(temporary_link, keep_identity)
                    and identity_matches(duplicate_path, duplicate_identity))
        if verified:
            os.replace(temporary_link, duplicate_path)
        return verified
    finally:
        temporary_link.unlink(missing_ok=True)


def settle_duplicate(keep_path: Path, path: Path, keep_identity: FileIdentity,
                     identity: FileIdentity, *, as_hardlink: bool, is_allowed=None) -> Optional[str]:
    """Hardlink ``path`` to the kept file, or delete it, while both are still what was
    verified. Returns why nothing was done (CODE_CHANGED, CODE_ALREADY_LINKED), or None.

    Both folders are pinned for the check and the change, so a folder swapped for a
    symlink meanwhile can't redirect either one (S2).
    """
    with pinned_entry(keep_path, is_allowed) as kept, pinned_entry(path, is_allowed) as duplicate:
        if not (identity_matches(kept, keep_identity) and identity_matches(duplicate, identity)):
            return CODE_CHANGED
        if as_hardlink and identity.data_key == keep_identity.data_key:
            return CODE_ALREADY_LINKED
        if as_hardlink:
            linked = replace_with_hardlink(kept, duplicate, keep_identity, identity)
            return None if linked else CODE_CHANGED
        # ponytail: POSIX has no unlink-if-inode, so the file itself swapped in the
        # instant after the check above still loses. R09 quarantine closes this.
        duplicate.unlink()
        return None
