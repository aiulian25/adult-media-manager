"""
File renamer - handles move, copy, hardlink, symlink operations.
"""

import errno
import os
from pathlib import Path
from enum import Enum
from dataclasses import dataclass, field
from typing import Optional

from app.core.detector import SUBTITLE_EXTENSIONS, VIDEO_EXTENSIONS
from app.core.dedupe import FileIdentity
from app.core.file_commit import (
    atomic_copy, commit_without_overwrite, is_respelling, move_across_filesystems, pinned_entry,
    pinned_file, rename_respelling,
)
from app.core.operations import file_identity
from app.core.path_policy import FORBIDDEN_MESSAGE

SOURCE_CHANGED_MESSAGE = "The source file changed before it could be moved."
TARGET_EXISTS_MESSAGE = "Target file already exists: {path}"
# resolve_collision codes for a target it will not use.
COLLISION_SKIPPED = "target_exists"
COLLISION_REFUSED = "target_exists_refused"
COLLISION_NO_FREE_SUFFIX = "no_free_suffix"


# Non-subtitle sidecar files that belong to a video and should travel with it on
# a rename: artwork (posters/fanart) and a pre-existing NFO. Combined with
# SUBTITLE_EXTENSIONS to form the full companion set.
COMPANION_ART_EXTS: frozenset[str] = frozenset({".jpg", ".jpeg", ".png", ".webp", ".tbn", ".nfo"})
_COMPANION_EXTS: frozenset[str] = frozenset(SUBTITLE_EXTENSIONS) | COMPANION_ART_EXTS


class RenameAction(str, Enum):
    """Rename action types."""
    TEST = "test"  # Dry run, no actual changes
    MOVE = "move"  # Move/rename file
    COPY = "copy"  # Copy file
    HARDLINK = "hardlink"  # Create hard link
    SYMLINK = "symlink"  # Create symbolic link


@dataclass
class RenameResult:
    """Result of a rename operation."""
    success: bool
    old_path: Path
    new_path: Optional[Path]
    action: RenameAction
    error: Optional[str] = None
    # Set when the collision policy skipped this operation (F1): a machine code
    # like "target_exists". Distinct from `error` so the UI can render skips
    # neutrally instead of as failures.
    skipped: Optional[str] = None
    # Results of any companion (subtitle/NFO/artwork) files moved alongside this
    # video with the same action. Empty for non-video renames or when there are
    # no companions. Populated by execute_rename_with_companions.
    companions: list["RenameResult"] = field(default_factory=list)
    # True when the file was already at its destination, so nothing was created
    # or moved and history has nothing that could ever be undone.
    no_op: bool = False
    # The object this operation left at new_path: the receipt a later Revert
    # checks. None when nothing was created, or it could not be read back.
    result_identity: Optional[FileIdentity] = None


def resolve_collision(
    old_path: Path,
    new_path: Path,
    policy: str,
    reserved: set[str],
) -> tuple[Optional[Path], Optional[str], bool]:
    """Apply the batch collision policy BEFORE executing a rename (F1).

    A collision is ``new_path`` existing on disk OR already claimed by an
    earlier operation of the same batch (``reserved``). ``old == new`` is never
    a collision — :func:`execute_rename` treats it as a no-op success (the file
    is already organized), and suffixing it would pointlessly rename it.

    Returns ``(path_to_use, skip_code, collision_resolved)`` — the third element
    is True only when the suffix policy actually CHANGED the path (F10: the
    preflight modal calls these out explicitly):
      • no collision            → ``(new_path, None, False)``
      • policy ``"suffix"``     → first free `` (N)`` slot, N=2..99 (F9 reserves
        the byte budget for exactly this suffix) → ``(cand, None, True)``;
        exhausted → ``(None, "no_free_suffix", False)``
      • policy ``"skip"``       → ``(None, "target_exists", False)``
      • policy ``"fail"``       → ``(None, "target_exists_refused", False)``, which the
        caller reports as TARGET_EXISTS_MESSAGE. Deciding it here, not when the move
        runs, gives a dry run the same answer as the rename (F18).
    """
    try:
        if old_path.resolve() == new_path.resolve() or is_respelling(old_path, new_path):
            return new_path, None, False
    except OSError:
        pass
    collides = new_path.exists() or str(new_path) in reserved
    if not collides:
        return new_path, None, False
    if policy == "fail":
        return None, COLLISION_REFUSED, False
    if policy == "skip":
        return None, COLLISION_SKIPPED, False
    for n in range(2, 100):
        cand = new_path.with_name(f"{new_path.stem} ({n}){new_path.suffix}")
        if not cand.exists() and str(cand) not in reserved:
            return cand, None, True
    return None, COLLISION_NO_FREE_SUFFIX, False


def read_result_identity(path: Path) -> Optional[FileIdentity]:
    try:
        return FileIdentity.of(os.lstat(path))
    except OSError:
        return None


def execute_rename(
    old_path: Path,
    new_path: Path,
    action: RenameAction,
    is_allowed=None,
    expected_source: Optional[dict] = None,
) -> RenameResult:
    """
    Execute a rename operation.
    
    Args:
        old_path: Original file path
        new_path: New file path
        action: Type of operation
        is_allowed: Optional ``Callable[[Path], bool]``. Checked here, and again on
            the pinned folders and source file the operation then acts through, so
            a symlink swapped in after any check can't redirect it (S2). Injected to
            keep this module free of the deployment-specific allowlist.
        
    Returns:
        RenameResult with operation status
    """
    if is_allowed is not None and not (is_allowed(old_path) and is_allowed(new_path)):
        return RenameResult(
            success=False,
            old_path=old_path,
            new_path=None,
            action=action,
            error=FORBIDDEN_MESSAGE,
        )

    # Validate old path exists
    if not old_path.exists():
        return RenameResult(
            success=False,
            old_path=old_path,
            new_path=None,
            action=action,
            error=f"Source file does not exist: {old_path}"
        )

    # Guard: source and destination are the same file — the file is already
    # at the correct destination.  Treat as a silent no-op success rather than
    # an error so that partially-organized libraries don't block the whole batch.
    if old_path.resolve() == new_path.resolve():
        return RenameResult(
            success=True,
            old_path=old_path,
            new_path=new_path,
            action=action,
            no_op=True,
        )

    # Test mode - don't actually perform operation
    if action == RenameAction.TEST:
        return RenameResult(
            success=True,
            old_path=old_path,
            new_path=new_path,
            action=action,
        )
    
    try:
        # Create parent directory if it doesn't exist.
        # ponytail: mkdir follows the path, so a folder swapped meanwhile can get an
        # empty folder made outside; nothing lands there, the pins below refuse it.
        new_path.parent.mkdir(parents=True, exist_ok=True)
        
        # A move to another spelling of the same entry, on a share that ignores case
        # or Unicode form, finds "its target" existing: it is the file itself (S1).
        respelling = action == RenameAction.MOVE and is_respelling(old_path, new_path)

        # Check if target already exists
        if new_path.exists() and not respelling:
            return RenameResult(
                success=False,
                old_path=old_path,
                new_path=new_path,
                action=action,
                error=TARGET_EXISTS_MESSAGE.format(path=new_path)
            )
        
        # Guard: destination must not already be a directory (shutil.move has
        # directory semantics and would silently keep the original filename).
        if new_path.is_dir():
            return RenameResult(
                success=False,
                old_path=old_path,
                new_path=new_path,
                action=action,
                error=f"Destination path is an existing directory: {new_path}",
            )

        with (pinned_entry(old_path, is_allowed) as source,
              pinned_entry(new_path, is_allowed) as destination,
              pinned_file(old_path, is_allowed) as source_data):

            def source_is_current() -> bool:
                return expected_source is None or file_identity(source) == expected_source

            if not source_is_current():
                return RenameResult(
                    success=False,
                    old_path=old_path,
                    new_path=new_path,
                    action=action,
                    error=SOURCE_CHANGED_MESSAGE,
                )

            # Perform the operation
            if respelling:
                rename_respelling(source, destination)
            elif action == RenameAction.MOVE:
                # Use Path.rename (os.rename) which always renames to the exact
                # destination path without directory semantics.  Fall back to
                # copy-then-delete ONLY across filesystems: any other rename error
                # (permissions, I/O) would fail the same way or worse on a copy.
                try:
                    commit_without_overwrite(source, destination)
                except OSError as rename_error:
                    if rename_error.errno != errno.EXDEV:
                        raise
                    move_across_filesystems(source, destination, source_is_current, read_from=source_data)

            elif action == RenameAction.COPY:
                atomic_copy(source_data, destination)

            # Links need no pinned source: whoever could swap the entry or a folder
            # for a symlink could make the same link themselves. The entry is linked
            # as it is, never followed, the same on every Python version.
            elif action == RenameAction.HARDLINK:
                os.link(source, destination, follow_symlinks=False)

            elif action == RenameAction.SYMLINK:
                destination.symlink_to(old_path.resolve())

            else:
                return RenameResult(
                    success=False,
                    old_path=old_path,
                    new_path=new_path,
                    action=action,
                    error=f"Unknown action: {action}"
                )

            return RenameResult(
                success=True,
                old_path=old_path,
                new_path=new_path,
                action=action,
                result_identity=read_result_identity(destination),
            )

    except Exception as e:
        return RenameResult(
            success=False,
            old_path=old_path,
            new_path=new_path,
            action=action,
            error=str(e)
        )


def _named_after(name: str, stem: str) -> bool:
    """Whether ``name`` is ``<stem>.…`` or ``<stem>-…``, so named after that stem."""
    return name.startswith(stem + ".") or name.startswith(stem + "-")


def find_companions(video_path: Path) -> list[Path]:
    """Return sidecar files in the same directory that belong to ``video_path``.

    A companion is a subtitle / NFO / artwork file whose name is:
      • exactly ``<stem><suffix>``      → ``Scene.srt``, ``Scene.nfo``, ``Scene.jpg``
      • ``<stem>.<...>``                 → ``Scene.eng.srt`` (multi-part sub lang)
      • ``<stem>-<...>``                 → ``Scene-poster.jpg`` / ``Scene-fanart.jpg``

    The match is deliberately anchored to ``stem`` followed by ``.`` or ``-`` (not a
    bare prefix), so ``Scene2.srt`` is NOT treated as a companion of ``Scene.mp4``.
    A sidecar also named after a longer sibling video's stem belongs to that video
    (A01): ``Site.Title.Part2.nfo`` goes with ``Site.Title.Part2.mp4``, not with
    ``Site.Title.mp4``. Best-effort: an unreadable directory yields an empty list
    rather than raising.
    """
    stem = video_path.stem
    if not stem:
        return []
    try:
        siblings = list(video_path.parent.iterdir())
    except OSError:
        return []

    longer_video_stems = [p.stem for p in siblings
                          if p.suffix.lower() in VIDEO_EXTENSIONS and len(p.stem) > len(stem)
                          and _named_after(p.name, stem)]
    out: list[Path] = []
    for p in siblings:
        if p == video_path or p.suffix.lower() not in _COMPANION_EXTS:
            continue
        if not _named_after(p.name, stem):
            continue
        if any(_named_after(p.name, other) for other in longer_video_stems):
            continue
        try:
            if not p.is_file():
                continue
        except OSError:
            continue
        out.append(p)
    return out


def plan_companions(old_path: Path, new_path: Path) -> list[tuple[Path, Path]]:
    """Each companion of ``old_path`` and where it goes when the video moves."""
    plan = []
    for comp in find_companions(old_path):
        # comp.name is guaranteed to start with the old stem (see find_companions),
        # so the remainder is the part to keep verbatim after swapping the stem.
        remainder = comp.name[len(old_path.stem):]
        plan.append((comp, new_path.with_name(new_path.stem + remainder)))
    return plan


def execute_rename_with_companions(
    old_path: Path,
    new_path: Path,
    action: RenameAction,
    is_allowed=None,
    expected_source: Optional[dict] = None,
    companions: Optional[list[tuple[Path, Path]]] = None,
) -> RenameResult:
    """Rename a video AND co-locate its companion sidecars with the same action.

    Runs :func:`execute_rename` for the video, then for each companion moves it to
    the video's new stem while PRESERVING everything after the old stem — so
    ``Scene.eng.srt`` becomes ``NewName.eng.srt`` (keeping the ``.eng`` language
    tag) and ``Scene-poster.jpg`` becomes ``NewName-poster.jpg``. (Note: this is
    why we don't use ``new.stem + companion.suffix`` — ``Path.suffix`` of
    ``Scene.eng.srt`` is only ``.srt`` and would drop ``.eng``.)

    Companions are only chased when the primary actually relocated the file (not a
    TEST dry-run, a no-op self-rename, or a failure). A companion failure (e.g. its
    target already exists) is recorded on ``primary.companions`` but never fails the
    primary. Returns the primary result with companion results attached.
    """
    primary = execute_rename(old_path, new_path, action, is_allowed, expected_source)

    # primary.no_op, not a resolved-path comparison: a symlink the rename just created
    # resolves to its source, and its companions still have to follow it.
    if not primary.success or action == RenameAction.TEST or primary.no_op:
        return primary

    for comp, comp_new in companions if companions is not None else plan_companions(old_path, new_path):
        primary.companions.append(execute_rename(comp, comp_new, action, is_allowed))

    return primary


def batch_execute(operations: list[tuple[Path, Path, RenameAction]]) -> list[RenameResult]:
    """
    Execute multiple rename operations.
    
    Args:
        operations: List of (old_path, new_path, action) tuples
        
    Returns:
        List of RenameResult
    """
    results = []
    for old_path, new_path, action in operations:
        result = execute_rename(old_path, new_path, action)
        results.append(result)
    return results
