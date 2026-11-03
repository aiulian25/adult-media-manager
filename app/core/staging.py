"""Embed staging that only ever cleans up what it can prove it created (F04).

The configured directory is not ours: AMM_EMBED_STAGING may point anywhere, so
nothing directly inside it is ever deleted. Work lives two levels down:

    <configured dir>/amm-staging/              marked as AMM's by a marker file
        instance-XXXXXXXX/                     one per running process
            .lock                              flocked for the process lifetime
            amm-work-XXXXXXXX.mp4              work files

The kernel drops a flock when its holder dies, however it died, so a lock that
can be taken proves its owner is gone. Only then are that instance's amm-work-*
regular files removed. Everything else stays: symlinks, foreign files, and any
instance whose lock is held or cannot be proven free.

Linux only, like every AMM build target.
"""

import fcntl
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

STAGING_DIR_NAME = "amm-staging"
MARKER_FILE_NAME = ".amm-staging-root"
INSTANCE_DIR_PREFIX = "instance-"
LOCK_FILE_NAME = ".lock"
WORK_FILE_PREFIX = "amm-work-"

_LEGACY_NAME = re.compile(r"^tmp[a-z0-9_]{8}(\.[A-Za-z0-9]+)?$")
_LISTED_LEFTOVERS_MAX = 5
_BYTES_PER_MB = 1024 ** 2


@dataclass
class StagingArea:
    """This process's work directory. Keep it alive: the open lock is the claim."""
    work_dir: Path
    lock_descriptor: int

    def release(self) -> None:
        os.close(self.lock_descriptor)


def _open_marked_root(base: Path) -> tuple[Path, int]:
    """Open the marked staging root, creating it only where nothing is in the way."""
    root = base / STAGING_DIR_NAME
    try:
        root.mkdir(parents=True)
    except FileExistsError:
        pass
    if not stat.S_ISDIR(os.lstat(root).st_mode):
        raise NotADirectoryError(f"{root} exists and is not a real directory")
    marker = root / MARKER_FILE_NAME
    if not os.path.lexists(marker) and any(root.iterdir()):
        raise FileExistsError(f"{root} already holds files AMM did not create")
    descriptor = os.open(marker, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    return root, descriptor


def _open_lock_without_following(path: Path, flags: int = 0) -> int:
    return os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | flags, 0o600)


def _create_instance(root: Path) -> StagingArea:
    work_dir = Path(tempfile.mkdtemp(prefix=INSTANCE_DIR_PREFIX, dir=root))
    descriptor = _open_lock_without_following(work_dir / LOCK_FILE_NAME, os.O_CREAT)
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    return StagingArea(work_dir, descriptor)


def _reclaim_abandoned_instance(instance: Path) -> None:
    """Remove an instance's work files, only if its owner is provably gone."""
    if not stat.S_ISDIR(os.lstat(instance).st_mode):
        return
    lock_path = instance / LOCK_FILE_NAME
    descriptor = _open_lock_without_following(lock_path)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(descriptor)
        return   # held, or locking unsupported: not proof of abandonment
    try:
        for entry in os.scandir(instance):
            if (entry.name.startswith(WORK_FILE_PREFIX)
                    and entry.is_file(follow_symlinks=False)):
                os.unlink(entry.path)
        remaining = [entry.name for entry in os.scandir(instance)
                     if entry.name != LOCK_FILE_NAME]
        if not remaining:
            os.unlink(lock_path)
            os.rmdir(instance)
    finally:
        os.close(descriptor)


def _reclaim_abandoned(root: Path, own_work_dir: Path) -> None:
    for entry in root.iterdir():
        if entry == own_work_dir or not entry.name.startswith(INSTANCE_DIR_PREFIX):
            continue
        try:
            _reclaim_abandoned_instance(entry)
        except OSError as error:
            print(f"WARNING: left staging area {entry.name} in place: {error}")


def _report_legacy_leftovers(base: Path) -> None:
    """List older versions' crash leftovers for review. They are never deleted:
    the name alone can't prove AMM made them."""
    leftovers = [entry for entry in os.scandir(base)
                 if _LEGACY_NAME.match(entry.name) and entry.is_file(follow_symlinks=False)]
    if not leftovers:
        return
    total_mb = sum(entry.stat(follow_symlinks=False).st_size
                   for entry in leftovers) / _BYTES_PER_MB
    names = ", ".join(sorted(entry.name for entry in leftovers)[:_LISTED_LEFTOVERS_MAX])
    print(f"NOTICE: {len(leftovers)} possible leftover work file(s) from an older AMM "
          f"({total_mb:.0f} MB) in {base}: {names}. They are no longer removed "
          f"automatically; delete them yourself if they are not yours.")


def prepare_staging(base: Path) -> StagingArea:
    """Claim a work directory under ``base`` and reclaim abandoned ones.

    Raises OSError when ``base`` can't host one, leaving existing content alone.
    The marker's lock serializes starts, so another process can't see an instance
    in the moment between its creation and its lock being taken.
    """
    root, marker_descriptor = _open_marked_root(base)
    try:
        fcntl.flock(marker_descriptor, fcntl.LOCK_EX)
        area = _create_instance(root)
        _reclaim_abandoned(root, area.work_dir)
    finally:
        os.close(marker_descriptor)
    try:
        _report_legacy_leftovers(base)
    except OSError as error:
        print(f"WARNING: could not check {base} for old leftovers: {error}")
    return area
