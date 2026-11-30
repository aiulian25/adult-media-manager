"""A folder or file swapped for a symlink after the path check can't redirect a rename or an undo (S2).

    python -m unittest tests.test_swap_race

Whoever can write to the media folder can replace a folder, or the file itself, with a
symlink between the app's check and its system call. Renames and undos now act through
the folders and source file they opened and checked, so a later swap reaches nothing.
"""

import errno
import os
import tempfile
import unittest
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from unittest import mock

from app.core import history as history_module
from app.core import renamer
from app.core.history import CODE_FORBIDDEN, RenameHistory
from app.core.operations import file_identity
from app.core.path_policy import FORBIDDEN_MESSAGE, is_path_allowed
from app.core.renamer import RenameAction, execute_rename

VIDEO = b"video bytes"
SECRET = b"a file outside the library"


def swap_for_link(path: Path, target: Path) -> Path:
    """Set ``path`` aside and leave a symlink to ``target`` in its place; returns where it went."""
    aside = path.with_name(f"{path.name}.aside")
    path.rename(aside)
    path.symlink_to(target)
    return aside


@contextmanager
def crossing_filesystems(module, swap):
    """Moves made by ``module`` find they cross filesystems, and ``swap`` runs just
    before the copy reads the source."""
    real_move = module.move_across_filesystems

    def swapped_then_moved(*arguments, **options):
        swap()
        real_move(*arguments, **options)
    with mock.patch.object(module, "commit_without_overwrite", side_effect=OSError(errno.EXDEV, os.strerror(errno.EXDEV))), \
            mock.patch.object(module, "move_across_filesystems", side_effect=swapped_then_moved):
        yield


class Library(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.media, self.outside = root / "media", root / "outside"
        self.first, self.second = self.media / "first", self.media / "second"
        for folder in (self.first, self.second, self.outside, root / "data"):
            folder.mkdir(parents=True)
        self.source = self.first / "clip.mp4"
        self.source.write_bytes(VIDEO)
        self.secret = root / "secret.txt"
        self.secret.write_bytes(SECRET)
        self.is_allowed = partial(is_path_allowed, roots=[self.media], unrestricted=False,
                                  state_dir=root / "data")
        self.history = RenameHistory(root / "data" / "history.json")

    def outside_names(self):
        return sorted(os.listdir(self.outside))


class RenameTest(Library):
    def rename_with_swap(self, action, swap, target):
        """Run ``action`` to ``target`` with ``swap`` landing right after the source's
        last check, when both folders and the source file are already pinned."""
        swaps = []

        def measured_then_swapped(path):
            identity = file_identity(path)
            if not swaps:
                swaps.append(swap())
            return identity
        with mock.patch.object(renamer, "file_identity", side_effect=measured_then_swapped):
            result = execute_rename(self.source, target, action, self.is_allowed, file_identity(self.source))
        self.assertEqual(len(swaps), 1, "the swap must have happened")
        return result, swaps[0]

    def test_a_folder_swapped_before_it_is_pinned_is_refused(self):
        def swapped(*_paths):
            swap_for_link(self.second, self.outside)
            return False
        with mock.patch.object(renamer, "is_respelling", side_effect=swapped):
            result = execute_rename(self.source, self.second / "Scene.mp4", RenameAction.MOVE, self.is_allowed)
        self.assertEqual((result.success, result.error), (False, FORBIDDEN_MESSAGE))
        self.assertEqual(self.outside_names(), [])
        self.assertEqual(self.source.read_bytes(), VIDEO)

    def test_a_folder_swapped_after_it_is_pinned_redirects_no_action(self):
        for action in (RenameAction.COPY, RenameAction.HARDLINK, RenameAction.SYMLINK, RenameAction.MOVE):
            with self.subTest(action=action.value):
                folder = self.media / action.value
                folder.mkdir()
                result, aside = self.rename_with_swap(action, lambda: swap_for_link(folder, self.outside),
                                                      folder / "Scene.mp4")
                self.assertTrue(result.success, result.error)
                self.assertEqual(self.outside_names(), [])
                self.assertEqual((aside / "Scene.mp4").read_bytes(), VIDEO)

    def test_a_source_swapped_for_a_link_is_not_what_gets_copied(self):
        result, _ = self.rename_with_swap(RenameAction.COPY, lambda: swap_for_link(self.source, self.secret),
                                          self.second / "copy.mp4")
        self.assertTrue(result.success, result.error)
        self.assertEqual((self.second / "copy.mp4").read_bytes(), VIDEO)

    def test_a_source_swapped_for_a_link_never_gets_the_file_it_points_to_linked(self):
        result, _ = self.rename_with_swap(RenameAction.HARDLINK, lambda: swap_for_link(self.source, self.secret),
                                          self.second / "link.mp4")
        self.assertTrue(result.success, result.error)
        self.assertNotEqual(os.lstat(self.second / "link.mp4").st_ino, os.stat(self.secret).st_ino)

    def test_a_cross_device_move_reads_the_pinned_source(self):
        with crossing_filesystems(renamer, lambda: swap_for_link(self.source, self.secret)):
            result = execute_rename(self.source, self.second / "Scene.mp4", RenameAction.MOVE, self.is_allowed)
        self.assertTrue(result.success, result.error)
        self.assertEqual((self.second / "Scene.mp4").read_bytes(), VIDEO)

    def test_an_error_names_the_paths_not_the_pins(self):
        taken = self.second / "Scene.mp4"
        result, _ = self.rename_with_swap(RenameAction.MOVE, lambda: taken.write_bytes(b"taken"), taken)
        self.assertFalse(result.success)
        self.assertIn(str(taken), result.error)
        self.assertNotIn("/proc/", result.error)
        self.assertEqual(taken.read_bytes(), b"taken")


class UndoTest(Library):
    def renamed(self, action, target):
        result = execute_rename(self.source, target, action, self.is_allowed)
        self.assertTrue(result.success, result.error)
        self.history.add_entries([(self.source, target, action.value, True, None, None, result.result_identity)])
        return self.history.entries[-1]

    def revert(self, entry):
        return self.history.revert_entry(entry, is_allowed=self.is_allowed)

    def swapped_after_checks(self, folder, swaps):
        """A revert check that passes, and then ``folder`` is swapped for a link outside."""
        real_blocker = RenameHistory._revert_blocker

        def checked_then_swapped(*arguments):
            blocker = real_blocker(*arguments)
            swaps.append(swap_for_link(folder, self.outside))
            return blocker
        return mock.patch.object(RenameHistory, "_revert_blocker", side_effect=checked_then_swapped)

    def test_a_folder_swapped_after_it_is_pinned_cannot_redirect_a_move_back(self):
        entry = self.renamed(RenameAction.MOVE, self.second / "Scene.mp4")
        swaps = []

        def swapped(*_paths):
            swaps.append(swap_for_link(self.first, self.outside))
            return False
        with mock.patch.object(history_module, "is_respelling", side_effect=swapped):
            self.assertEqual(self.revert(entry), (True, "ok"))
        self.assertEqual(self.outside_names(), [])
        self.assertEqual((swaps[0] / "clip.mp4").read_bytes(), VIDEO)

    def test_a_move_back_into_a_folder_swapped_before_it_is_pinned_is_refused(self):
        moved = self.second / "Scene.mp4"
        entry = self.renamed(RenameAction.MOVE, moved)
        with self.swapped_after_checks(self.first, []):
            self.assertEqual(self.revert(entry), (False, CODE_FORBIDDEN))
        self.assertEqual(self.outside_names(), [])
        self.assertEqual(moved.read_bytes(), VIDEO)

    def test_a_cross_device_move_back_reads_the_pinned_file(self):
        moved = self.second / "Scene.mp4"
        entry = self.renamed(RenameAction.MOVE, moved)
        with crossing_filesystems(history_module, lambda: swap_for_link(moved, self.secret)):
            self.assertEqual(self.revert(entry), (True, "ok"))
        self.assertEqual(self.source.read_bytes(), VIDEO)

    def test_an_undone_copy_is_deleted_only_from_the_folder_that_was_checked(self):
        entry = self.renamed(RenameAction.COPY, self.second / "clip.mp4")
        (self.outside / "clip.mp4").write_bytes(SECRET)
        swaps = []
        with self.swapped_after_checks(self.second, swaps):
            self.assertEqual(self.revert(entry), (True, "ok"))
        self.assertEqual((self.outside / "clip.mp4").read_bytes(), SECRET)
        self.assertEqual(os.listdir(swaps[0]), [])


if __name__ == "__main__":
    unittest.main()
