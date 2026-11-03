"""Commit file data without ever putting the existing file at risk (F03).

New bytes always land in an exclusive temporary file beside the destination and
reach the final name only after they are complete, verified and flushed. A failed
data copy is a failure, never a reason to write over the original; a failed
metadata step is only a warning, so it can never trigger a second multi-GB copy.

Pure stdlib and identical on every build target.
"""

import errno
import os
import shutil
import stat
import tempfile
from pathlib import Path

TEMP_PREFIX = ".amm_"   # the scan filter already ignores this prefix

_FLUSH_UNSUPPORTED = frozenset({errno.EINVAL, errno.ENOTSUP, errno.ENOSYS})
# SMB/CIFS reports a missing hardlink feature in several ways. Falling back is
# safe for all of them: the rename below fails the same way on a real refusal.
_LINK_UNSUPPORTED = frozenset({errno.EPERM, errno.EACCES, errno.ENOTSUP, errno.ENOSYS,
                               errno.EMLINK})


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
    temporary.unlink()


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


def move_across_filesystems(source: Path, destination: Path, still_valid=None) -> None:
    """Copy then delete, so a failed move never leaves the file in two places.

    ``still_valid`` runs after the copy, which can take minutes: if the source
    changed meanwhile the copy is stale, so it is removed and the source is kept.
    """
    atomic_copy(source, destination)
    if still_valid is not None and not still_valid():
        destination.unlink()
        raise OSError(errno.ESTALE, "The source file changed during the move", str(source))
    try:
        source.unlink()
    except OSError:
        # The copy is ours and the source is still intact.
        destination.unlink()
        raise
