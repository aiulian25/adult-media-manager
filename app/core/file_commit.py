"""Commit file data without ever putting the existing file at risk (F03).

New bytes always land in an exclusive temporary file beside the destination and
reach the final name only after they are complete, verified and flushed. A failed
data copy is a failure, never a reason to write over the original; a failed
metadata step is only a warning, so it can never trigger a second multi-GB copy.

Identical on every build target.
"""

import errno
import os
import shutil
import stat
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator, Optional

from app.core.path_policy import FORBIDDEN_MESSAGE

TEMP_PREFIX = ".amm_"   # the scan filter already ignores this prefix
UNREADABLE_COPY_MARK = ".unreadable-"
# Settings and backups can hold the API keys, so only their owner may read them (A10).
PRIVATE_FILE_MODE = 0o600
_UNREADABLE_STAMP_FORMAT = "%Y%m%d-%H%M%S"

_FLUSH_UNSUPPORTED = frozenset({errno.EINVAL, errno.ENOTSUP, errno.ENOSYS})
# SMB/CIFS reports a missing hardlink feature in several ways. Falling back is
# safe for all of them: the rename below fails the same way on a real refusal.
_LINK_UNSUPPORTED = frozenset({errno.EPERM, errno.EACCES, errno.ENOTSUP, errno.ENOSYS,
                               errno.EMLINK})
# Linux lists each open descriptor here as a path. A path through one reaches the
# folder or file that was opened, wherever its old name points now (S2).
_DESCRIPTOR_FOLDER = Path("/proc/self/fd")
_CAN_PIN = hasattr(os, "O_PATH") and _DESCRIPTOR_FOLDER.is_dir()


class PathRefused(PermissionError):
    """A pinned path really reaches a place the path policy refuses (S2)."""


def _unpinned(filename: str, pinned: Path, opened: Path) -> str:
    """An error's file name, with the descriptor path put back as the path that was opened."""
    prefix = str(pinned)
    is_inside = filename == prefix or filename.startswith(prefix + os.sep)
    return str(opened) + filename[len(prefix):] if is_inside else filename


@contextmanager
def _pinned(opened: Path, name: str, is_allowed) -> Iterator[Path]:
    """Open ``opened`` and yield ``name`` reached through that descriptor, once the
    place it really opened passes ``is_allowed``. Without a policy or /proc, the plain path."""
    if is_allowed is None or not _CAN_PIN:
        yield opened / name
        return
    descriptor = os.open(opened, os.O_PATH | os.O_CLOEXEC)
    pinned = _DESCRIPTOR_FOLDER / str(descriptor)
    try:
        if not is_allowed(Path(os.readlink(pinned)) / name):
            raise PathRefused(FORBIDDEN_MESSAGE)
        yield pinned / name
    except OSError as error:
        # Only names that are set: setting None would print as a file named "None".
        if isinstance(error.filename, str):
            error.filename = _unpinned(error.filename, pinned, opened)
        if isinstance(error.filename2, str):
            error.filename2 = _unpinned(error.filename2, pinned, opened)
        raise
    finally:
        os.close(descriptor)


def pinned_entry(path: Path, is_allowed):
    """``path`` reached through its folder, pinned: what is created, renamed or removed
    there stays in the folder ``is_allowed`` approved, even if that folder or one above
    it is swapped for a symlink meanwhile (S2)."""
    return _pinned(path.parent, path.name, is_allowed)


def pinned_file(path: Path, is_allowed):
    """The file ``path`` names now, pinned: its data is read or linked from there,
    whatever the name points to later (S2)."""
    return _pinned(path, "", is_allowed)


def inherited_descriptors(arguments) -> tuple[int, ...]:
    """The descriptors a child process must inherit (``pass_fds``) to reach the pinned
    paths among its ``arguments``, so a tool acts on the pinned folder or file too (S2)."""
    found = (_pinned_descriptor(str(argument)) for argument in arguments)
    return tuple(sorted({descriptor for descriptor in found if descriptor is not None}))


def _pinned_descriptor(argument: str) -> Optional[int]:
    parts, prefix = Path(argument).parts, _DESCRIPTOR_FOLDER.parts
    is_pinned = len(parts) > len(prefix) and parts[:len(prefix)] == prefix and parts[len(prefix)].isdigit()
    return int(parts[len(prefix)]) if is_pinned else None


def create_sibling_temp(destination: Path, suffix: str) -> Path:
    """Create an empty, private temporary file in the destination's directory."""
    descriptor, name = tempfile.mkstemp(
        prefix=TEMP_PREFIX, suffix=suffix, dir=destination.parent)
    os.close(descriptor)
    return Path(name)


def copy_attributes(source: Path, target: Path, *, replacing_source: bool) -> None:
    """Best-effort copy of mode, xattrs/ACLs and times from ``source`` to ``target``.

    ``replacing_source`` means ``target`` is about to take the source's place with
    new content: it also takes the owner, and keeps a fresh modification time
    because the data did change. Each step is independent because NAS mounts
    commonly refuse some of them; if the mode cannot be set, the temporary file's
    private 0600 stays, which fails narrow rather than wide.
    """
    status = os.stat(source)
    steps = [
        lambda: shutil.copystat(source, target),
        lambda: os.chmod(target, stat.S_IMODE(status.st_mode)),
    ]
    if replacing_source:
        # chown first (it can clear mode bits), fresh mtime last (copystat sets it).
        steps.insert(0, lambda: os.chown(target, status.st_uid, status.st_gid))
        steps.append(lambda: os.utime(target))
    for step in steps:
        try:
            step()
        except OSError as error:
            print(f"WARNING: could not copy file attributes to {target.name}: {error}")


def flush_to_disk(path: Path) -> None:
    """fsync file data; a filesystem without fsync is fine, a failed flush is not."""
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    except OSError as error:
        if error.errno not in _FLUSH_UNSUPPORTED:
            raise
    finally:
        os.close(descriptor)


def verify_size(path: Path, expected_size: int) -> None:
    actual_size = os.stat(path).st_size
    if actual_size != expected_size:
        raise OSError(errno.EIO, f"Incomplete copy: wrote {actual_size} of "
                                 f"{expected_size} bytes")


def is_respelling(path: Path, other: Path) -> bool:
    """Whether `other` names `path`'s own entry under another spelling, as on a share
    that ignores letter case or Unicode form (SMB, exFAT, macOS): "scene.mp4" and
    "Scene.mp4" (S1). Then it is no second file, and a move between them is a rename.

    A case-sensitive folder holding both spellings as hard links lists both names, so
    it is never mistaken for one entry.
    """
    if path.name == other.name:
        return False
    try:
        return (os.path.samefile(path.parent, other.parent) and os.path.samefile(path, other)
                and other.name not in os.listdir(other.parent))
    except OSError:
        return False


def rename_respelling(path: Path, other: Path) -> None:
    """Give `path` the spelling `other` (see is_respelling). A direct rename keeps the
    old spelling on Linux case-folding filesystems, so it goes through a temporary name."""
    temporary = path.with_name(f"{TEMP_PREFIX}{uuid.uuid4().hex}{path.suffix}")
    os.rename(path, temporary)
    try:
        os.rename(temporary, other)
    except OSError:
        os.rename(temporary, path)
        raise


def commit_without_overwrite(temporary: Path, destination: Path) -> None:
    """Give ``temporary`` its final name, refusing to replace anything there.

    os.link is the atomic way to refuse. Filesystems without hardlinks fall back
    to a check and rename, which leaves a brief window but no partial file.
    """
    try:
        os.link(temporary, destination, follow_symlinks=False)
    except OSError as error:
        if error.errno not in _LINK_UNSUPPORTED:
            raise
        if os.path.lexists(destination):
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST),
                                  str(destination)) from None
        os.replace(temporary, destination)
        return
    try:
        temporary.unlink()
    except OSError:
        # Without the unlink nothing moved, so the new name must go too (A07).
        destination.unlink(missing_ok=True)
        raise


def create_private_file(path: Path):
    """Create ``path`` for writing, readable by its owner only; refuses an existing file."""
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, PRIVATE_FILE_MODE), "wb")


def keep_unreadable_copy(path: Path, reason: str) -> Optional[Path]:
    """Copy a state file the app could not fully read aside, before a save can write
    over it, and say so in the log (A11, A12). Returns the copy, or None."""
    stamp = datetime.now().strftime(_UNREADABLE_STAMP_FORMAT)
    copy = path.with_name(f"{path.name}{UNREADABLE_COPY_MARK}{stamp}")
    try:
        shutil.copy2(path, copy)
    except OSError as error:
        print(f"WARNING: {path.name}: {reason}. Could not keep a copy: {error}")
        return None
    print(f"WARNING: {path.name}: {reason}. Its content was kept in {copy.name}.")
    return copy


def atomic_copy(source: Path, destination: Path) -> None:
    """Copy to a new file: the destination appears complete, or not at all."""
    temporary = create_sibling_temp(destination, destination.suffix)
    try:
        shutil.copyfile(source, temporary)
        verify_size(temporary, os.stat(source).st_size)
        copy_attributes(source, temporary, replacing_source=False)
        flush_to_disk(temporary)
        commit_without_overwrite(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def move_across_filesystems(source: Path, destination: Path, still_valid=None,
                            read_from: Optional[Path] = None) -> None:
    """Copy then delete, so a failed move never leaves the file in two places.

    ``still_valid`` runs after the copy, which can take minutes: if the source
    changed meanwhile the copy is stale, so it is removed and the source is kept.
    ``read_from`` is the source's data reached another way: its pinned file (S2).
    """
    atomic_copy(read_from or source, destination)
    if still_valid is not None and not still_valid():
        destination.unlink()
        raise OSError(errno.ESTALE, "The source file changed during the move", str(source))
    try:
        source.unlink()
    except OSError:
        # The copy is ours and the source is still intact.
        destination.unlink()
        raise
