"""A rename to another spelling of the same file works on shares that ignore case (S1).

    python -m unittest tests.test_respelling

On SMB, exFAT or macOS shares "scene.mp4" and "Scene.mp4" are one entry, and so are
the two Unicode forms of "café". A case-only rename used to see that entry as a
collision and became "Scene (2).mp4", or was refused. These tests stand in for such
a share by answering the two questions the app asks of one; the change was also
checked on a real case-folding folder (adversarial-audit/probes/respelling_probe.py).
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.core import file_commit
from app.core.file_commit import is_respelling, rename_respelling
from app.core.history import RenameHistory
from app.core.renamer import RenameAction, execute_rename_with_companions, resolve_collision


def allow_all(_path):
    """A policy that allows everything, so moves still go through pinned folders (S2)."""
    return True


class Folder(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.old = self.root / "scene.mp4"
        self.old.write_bytes(b"video")
        self.new = self.root / "Scene.mp4"

    def case_insensitive(self):
        """The new spelling names the old entry, and the folder lists only the stored name."""
        real_listing = os.listdir

        def listing(folder):
            return [name for name in real_listing(folder) if name != self.new.name]
        os.link(self.old, self.new)
        return mock.patch.object(file_commit.os, "listdir", side_effect=listing)


class RecogniseTest(Folder):
    def test_a_case_insensitive_respelling_is_recognised(self):
        with self.case_insensitive():
            self.assertTrue(is_respelling(self.old, self.new))

    def test_two_files_or_two_listed_links_are_not_respellings(self):
        self.assertFalse(is_respelling(self.old, self.old))
        self.new.write_bytes(b"another video")
        self.assertFalse(is_respelling(self.old, self.new), "a different file")
        self.new.unlink()
        os.link(self.old, self.new)
        self.assertFalse(is_respelling(self.old, self.new), "a case-sensitive folder listing both links")


class RenameTest(Folder):
    def test_a_respelling_is_no_collision_under_any_policy(self):
        with self.case_insensitive():
            for policy in ("suffix", "skip", "fail"):
                with self.subTest(policy=policy):
                    self.assertEqual(resolve_collision(self.old, self.new, policy, set()), (self.new, None, False))

    def test_a_respelling_move_renames_through_a_temporary_name(self):
        renames = []
        real_rename = os.rename

        def recorded(source, destination):
            renames.append((Path(source).name, Path(destination).name))
            real_rename(source, destination)
        with self.case_insensitive(), mock.patch.object(file_commit.os, "rename", side_effect=recorded):
            result = execute_rename_with_companions(self.old, self.new, RenameAction.MOVE, is_allowed=allow_all)
        self.assertTrue(result.success, result.error)
        self.assertEqual([step[0] for step in renames], ["scene.mp4", renames[0][1]])
        self.assertTrue(renames[0][1].startswith(file_commit.TEMP_PREFIX))
        self.assertEqual(renames[1][1], "Scene.mp4")

    def test_a_failed_second_step_puts_the_old_spelling_back(self):
        real_rename = os.rename
        calls = []

        def second_fails(source, destination):
            calls.append(destination)
            if len(calls) == 2:
                raise PermissionError(13, "Permission denied")
            real_rename(source, destination)
        with mock.patch.object(file_commit.os, "rename", side_effect=second_fails), self.assertRaises(PermissionError):
            rename_respelling(self.old, self.new)
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["scene.mp4"])


class RevertTest(Folder):
    def test_a_respelling_move_can_be_reverted(self):
        history = RenameHistory(self.root / "history.json")
        rename_respelling(self.old, self.new)
        history.add_entries([(self.old, self.new, "move", True)])
        real_listing = os.listdir

        def listing(folder):
            return [name for name in real_listing(folder) if name != self.old.name]
        os.link(self.new, self.old)                    # the old spelling resolves to the same entry
        with mock.patch.object(file_commit.os, "listdir", side_effect=listing):
            ok, code = history.revert_entry(history.entries[-1], is_allowed=allow_all)
        self.assertEqual((ok, code), (True, "ok"))


if __name__ == "__main__":
    unittest.main()
