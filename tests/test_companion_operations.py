"""F09: a video's companions and sidecars are part of the operation, not side effects."""

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-companions-test-"))
os.environ.setdefault("AMM_NATIVE", "1")
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

from app import main  # noqa: E402
from app.core.renamer import RenameAction, execute_rename_with_companions  # noqa: E402
from app.core.sidecars import ForeignSidecarLink, write_sidecar_file  # noqa: E402
from tests.settled_client import SettledClient  # noqa: E402

VIDEO_BYTES = b"video bytes"
OLD_NFO = "<movie>hand written</movie>"
FILE_MODE = 0o640


class Fixture(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.video = self.root / "Old.mp4"
        self.video.write_bytes(VIDEO_BYTES)
        self.new_video = self.root / "New.mp4"
        self.client = SettledClient(main.app)
        patcher = mock.patch.object(main, "_embed_for_mode", self.no_container_write)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    async def no_container_write(*_arguments, **_options):
        return True, ""

    def rename(self, action="move", embed_mode="nfo_only"):
        response = self.client.post("/api/rename", json={
            "action": action, "embed_mode": embed_mode,
            "operations": [{"old_path": str(self.video), "template": "New", "flat": True,
                            "scene_data": {"title": "New"}, "file_data": {}}],
        })
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["results"][0]

    def manual_save(self):
        response = self.client.post("/api/save-manual-metadata", json={
            "file_path": str(self.video), "title": "New", "embed_mode": "nfo_only",
            "rename": True, "template": "New", "flat": True,
        })
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def entry_for(self, path):
        return next(e for e in reversed(main.history.entries) if e.new_path == str(path))

    def revert(self, path):
        return self.client.post("/api/history/revert", json={"id": self.entry_for(path).id}).json()


class CompanionOutcomeTest(Fixture):
    def test_a_conflicting_subtitle_is_reported_with_its_reason(self):
        subtitle = self.root / "Old.srt"
        subtitle.write_text("mine")
        conflict = self.root / "New.srt"
        conflict.write_text("already here")
        art = self.root / "Old.jpg"
        art.write_text("art")

        row = self.rename()

        self.assertTrue(row["success"])
        self.assertEqual(row["companions_moved"], 1)
        outcomes = {Path(c["old_path"]).name: c for c in row["companions"]}
        self.assertFalse(outcomes["Old.srt"]["success"])
        self.assertIn("already exists", outcomes["Old.srt"]["error"])
        self.assertTrue(outcomes["Old.jpg"]["success"])
        self.assertEqual(subtitle.read_text(), "mine")
        self.assertEqual(conflict.read_text(), "already here")

    def test_a_clean_rename_reports_every_companion(self):
        (self.root / "Old.eng.srt").write_text("subtitle")
        row = self.rename()
        self.assertEqual([c["success"] for c in row["companions"]], [True])
        self.assertTrue((self.root / "New.eng.srt").exists())

    def test_no_companions_is_an_empty_list(self):
        self.assertEqual(self.rename()["companions"], [])

    def test_a_symlink_rename_links_its_companions_too(self):
        (self.root / "Old.srt").write_text("subtitle")
        row = self.rename("symlink")
        self.assertEqual([c["success"] for c in row["companions"]], [True])
        link = self.root / "New.srt"
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.read_text(), "subtitle")

    def test_a_real_no_op_still_leaves_companions_alone(self):
        subtitle = self.root / "Old.srt"
        subtitle.write_text("subtitle")
        result = execute_rename_with_companions(self.video, self.video, RenameAction.MOVE)
        self.assertTrue(result.no_op)
        self.assertEqual(result.companions, [])
        self.assertTrue(subtitle.exists())


class SiblingVideoTest(Fixture):
    """A01: a sidecar named after a longer sibling video belongs to that video."""

    def test_a_rename_leaves_sibling_videos_their_sidecars(self):
        own = ["Old.nfo", "Old.eng.srt", "Old-poster.jpg"]
        siblings = ["Old.Part2.mp4", "Old.Part2.nfo", "Old.Part2.srt",
                    "Old-2.mp4", "Old-2.nfo", "Old.2021.mp4", "Old.2021-poster.jpg"]
        for name in own + siblings:
            (self.root / name).write_text(name)
        row = self.rename()
        moved = sorted(Path(c["old_path"]).name for c in row["companions"])
        self.assertEqual(moved, sorted(own))
        self.assertEqual([name for name in siblings if not (self.root / name).exists()], [])

    def test_a_second_copy_of_the_same_video_does_not_hold_the_sidecars(self):
        (self.root / "Old.mkv").write_bytes(VIDEO_BYTES)
        (self.root / "Old.nfo").write_text(OLD_NFO)
        row = self.rename()
        self.assertEqual([Path(c["old_path"]).name for c in row["companions"]], ["Old.nfo"])


class ManualSaveTest(Fixture):
    def test_manual_move_and_revert_restore_the_video_and_companions(self):
        subtitle = self.root / "Old.srt"
        subtitle.write_text("subtitle")

        data = self.manual_save()

        self.assertTrue(data["renamed"])
        self.assertEqual([c["success"] for c in data["companions"]], [True])
        video_entry = self.entry_for(self.new_video)
        self.assertEqual(video_entry.group_id, self.entry_for(self.root / "New.srt").group_id)

        result = self.revert(self.new_video)

        self.assertTrue(result["success"], result)
        self.assertFalse(result["partial"], result)
        self.assertEqual(self.video.read_bytes(), VIDEO_BYTES)
        self.assertEqual(subtitle.read_text(), "subtitle")
        self.assertFalse(self.new_video.exists())
        self.assertFalse((self.root / "New.srt").exists())
        self.assertFalse((self.root / "New.nfo").exists(), "the NFO this save created goes too")

    def test_a_manual_conflict_is_reported(self):
        (self.root / "Old.srt").write_text("mine")
        (self.root / "New.srt").write_text("other")
        companions = self.manual_save()["companions"]
        self.assertFalse(companions[0]["success"])
        self.assertIn("already exists", companions[0]["error"])


class SidecarWriteTest(Fixture):
    def test_sidecar_writes_go_through_the_pinned_folder(self):
        """S2: the app hands its path policy to the writer, which pins the folder."""
        with mock.patch.object(main, "write_sidecar_file", wraps=main.write_sidecar_file) as write:
            main._write_sidecar(self.root / "Old.nfo", b"<movie/>")
        self.assertIs(write.call_args.kwargs["is_allowed"], main._is_allowed_path)
        self.assertEqual((self.root / "Old.nfo").read_bytes(), b"<movie/>")

    def test_a_new_nfo_is_removed_by_revert(self):
        self.rename()
        nfo = self.root / "New.nfo"
        self.assertTrue(nfo.exists())
        self.assertEqual(self.entry_for(nfo).action, "sidecar_created")
        result = self.revert(self.new_video)
        self.assertTrue(result["success"], result)
        self.assertFalse(nfo.exists())
        self.assertTrue(self.video.exists())

    def test_a_companion_nfo_gets_its_old_content_back(self):
        old_nfo = self.root / "Old.nfo"
        old_nfo.write_text(OLD_NFO)
        old_nfo.chmod(FILE_MODE)
        self.rename()
        new_nfo = self.root / "New.nfo"
        self.assertNotEqual(new_nfo.read_text(), OLD_NFO)
        self.assertEqual(stat.S_IMODE(new_nfo.stat().st_mode), FILE_MODE)

        result = self.revert(self.new_video)

        self.assertTrue(result["success"], result)
        self.assertFalse(result["partial"], result)
        self.assertEqual(old_nfo.read_text(), OLD_NFO)
        self.assertFalse(new_nfo.exists())

    def test_a_later_nfo_write_on_a_renamed_file_joins_its_group(self):
        self.rename()
        nfo = self.root / "New.nfo"
        first_version = nfo.read_text()
        answer = self.client.post("/api/write-nfo", json={
            "file_path": str(self.new_video), "scene_data": {"title": "Changed"}, "file_data": {}})
        self.assertEqual(answer.status_code, 200, answer.text)
        self.assertNotEqual(nfo.read_text(), first_version)
        self.assertEqual(self.entry_for(nfo).group_id, self.entry_for(self.new_video).group_id)

        result = self.revert(self.new_video)
        self.assertFalse(result["partial"], result)
        self.assertFalse(nfo.exists())

    def test_an_nfo_overwrite_on_an_unrenamed_file_can_be_restored_alone(self):
        nfo = self.root / "Old.nfo"
        nfo.write_text(OLD_NFO)
        answer = self.client.post("/api/write-nfo", json={
            "file_path": str(self.video), "scene_data": {"title": "T"}, "file_data": {}})
        self.assertEqual(answer.status_code, 200, answer.text)
        self.assertNotEqual(nfo.read_text(), OLD_NFO)
        backup = Path(self.entry_for(nfo).old_path)
        self.assertTrue(backup.exists())

        result = self.revert(nfo)

        self.assertTrue(result["success"], result)
        self.assertEqual(nfo.read_text(), OLD_NFO)
        self.assertFalse(backup.exists(), "the backup has done its job")

    def test_two_overwrites_are_undone_in_order(self):
        nfo = self.root / "Old.nfo"
        nfo.write_text(OLD_NFO)
        write = lambda title: self.client.post("/api/write-nfo", json={
            "file_path": str(self.video), "scene_data": {"title": title}, "file_data": {}})
        write("First")
        first_entry = self.entry_for(nfo)
        first_version = nfo.read_text()
        write("Second")
        second_entry = self.entry_for(nfo)
        older_first = self.client.post("/api/history/revert", json={"id": first_entry.id}).json()
        self.assertEqual(older_first["code"], "target_changed", "newer content must not be lost")

        self.client.post("/api/history/revert", json={"id": second_entry.id})
        self.assertEqual(nfo.read_text(), first_version)
        result = self.client.post("/api/history/revert", json={"id": first_entry.id}).json()
        self.assertTrue(result["success"], result)
        self.assertEqual(nfo.read_text(), OLD_NFO)

    def test_an_edited_nfo_is_not_overwritten_by_revert(self):
        self.rename()
        nfo = self.root / "New.nfo"
        nfo.write_text("edited by the user")
        result = self.revert(self.new_video)
        self.assertTrue(result["partial"], result)
        self.assertEqual({m["code"] for m in result["group"] if not m["ok"]}, {"target_changed"})

    def test_a_video_that_stays_keeps_its_nfo(self):
        self.rename("copy")
        copy = self.new_video
        nfo = self.root / "New.nfo"
        content = nfo.read_text()
        copy.write_bytes(b"edited after the copy")
        result = self.revert(copy)
        self.assertFalse(result["success"], result)
        self.assertEqual(result["code"], "target_changed")
        self.assertEqual(nfo.read_text(), content)

    def test_outcomes_list_one_row_per_renamed_file(self):
        (self.root / "Old.srt").write_text("subtitle")
        self.rename()
        result = self.revert(self.new_video)
        self.assertEqual({Path(m["new_path"]).name for m in result["group"]}, {"New.mp4", "New.srt"})

    def test_a_poster_reverts_with_its_video_and_an_old_one_comes_back(self):
        old_poster = self.root / "Old-poster.jpg"
        old_poster.write_bytes(b"old art")
        self.rename()
        new_poster = self.root / "New-poster.jpg"
        main._write_sidecar(new_poster, b"new art")
        self.assertEqual(self.entry_for(new_poster).action, "sidecar_replaced")
        self.assertEqual(self.entry_for(new_poster).group_id, self.entry_for(self.new_video).group_id)

        result = self.revert(self.new_video)

        self.assertFalse(result["partial"], result)
        self.assertEqual(old_poster.read_bytes(), b"old art")
        self.assertFalse(new_poster.exists())

    def test_a_missing_backup_is_reported(self):
        nfo = self.root / "Old.nfo"
        nfo.write_text(OLD_NFO)
        self.client.post("/api/write-nfo", json={
            "file_path": str(self.video), "scene_data": {"title": "T"}, "file_data": {}})
        Path(self.entry_for(nfo).old_path).unlink()
        self.assertEqual(self.revert(nfo)["code"], "source_missing")

    def test_writing_identical_content_records_nothing(self):
        for _attempt in range(2):
            self.client.post("/api/write-nfo", json={
                "file_path": str(self.video), "scene_data": {"title": "T"}, "file_data": {}})
        nfo = str(self.root / "Old.nfo")
        self.assertEqual(sum(e.new_path == nfo and e.action.startswith("sidecar")
                             for e in main.history.entries), 1)

    def test_a_foreign_symlink_and_its_target_stay_untouched(self):
        outside = self.root / "shared.nfo"
        outside.write_text("someone else's")
        link = self.root / "Old.nfo"
        link.symlink_to(outside)
        answer = self.client.post("/api/write-nfo", json={
            "file_path": str(self.video), "scene_data": {"title": "T"}, "file_data": {}})
        self.assertEqual(answer.status_code, 409, answer.text)
        self.assertIn("link", answer.json()["detail"])
        self.assertTrue(link.is_symlink())
        self.assertEqual(outside.read_text(), "someone else's")

    def test_a_foreign_symlink_is_a_warning_during_a_rename(self):
        outside = self.root / "shared.nfo"
        outside.write_text("someone else's")
        (self.root / "New.nfo").symlink_to(outside)
        self.rename()
        self.assertTrue(self.new_video.exists())
        self.assertEqual(outside.read_text(), "someone else's")
        self.assertTrue((self.root / "New.nfo").is_symlink())

    def test_a_symlink_from_our_own_rename_is_separated_and_the_source_kept(self):
        source_nfo = self.root / "Old.nfo"
        source_nfo.write_text(OLD_NFO)
        self.rename("symlink")
        new_nfo = self.root / "New.nfo"
        self.assertFalse(new_nfo.is_symlink())
        self.assertEqual(source_nfo.read_text(), OLD_NFO)

        result = self.revert(self.new_video)
        self.assertTrue(result["success"], result)
        self.assertEqual(source_nfo.read_text(), OLD_NFO)
        self.assertFalse(new_nfo.exists())

    def test_a_hardlinked_nfo_leaves_the_other_copy_alone(self):
        source_nfo = self.root / "Old.nfo"
        source_nfo.write_text(OLD_NFO)
        self.rename("hardlink")
        self.assertEqual(source_nfo.read_text(), OLD_NFO)
        self.assertNotEqual((self.root / "New.nfo").read_text(), OLD_NFO)

    def test_a_failed_write_keeps_the_old_file_and_no_backup(self):
        nfo = self.root / "x.nfo"
        nfo.write_text(OLD_NFO)
        backups = self.root / "backups"
        with mock.patch("app.core.sidecars.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                write_sidecar_file(nfo, b"new", False, backups)
        self.assertEqual(nfo.read_text(), OLD_NFO)
        self.assertEqual(list(backups.iterdir()), [])
        self.assertEqual([p.name for p in self.root.iterdir() if p.name.startswith(".amm_")], [])

    def test_a_new_sidecar_has_normal_permissions(self):
        path = self.root / "new.nfo"
        previous = os.umask(0o022)
        self.addCleanup(os.umask, previous)
        write_sidecar_file(path, b"data", False, self.root / "backups")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)

    def test_history_rows_never_show_the_backup_path(self):
        nfo = self.root / "Old.nfo"
        nfo.write_text(OLD_NFO)
        self.client.post("/api/write-nfo", json={
            "file_path": str(self.video), "scene_data": {"title": "T"}, "file_data": {}})
        rows = self.client.get("/api/history").json()["entries"]
        row = next(r for r in rows if r["new_path"] == str(nfo))
        self.assertEqual(row["old_path"], str(nfo))
        self.assertTrue(row["revertible"])
        self.assertNotIn("sidecar-backups", json.dumps(rows))

    def test_trimming_history_takes_the_backup_with_it(self):
        history = main.RenameHistory(self.root / "history.json")
        history._max_entries = 1
        backup = self.root / "backup.nfo"
        backup.write_text(OLD_NFO)
        history.add_entries([(backup, self.root / "a.nfo", "sidecar_replaced", True),
                             (self.root / "x", self.root / "y", "move", True)])
        self.assertFalse(backup.exists())

    def test_an_interrupted_group_can_finish_its_revert_later(self):
        (self.root / "Old.srt").write_text("subtitle")
        self.rename()
        blocker = self.root / "Old.srt"
        blocker.write_text("appeared while it was moved")
        first = self.revert(self.new_video)
        self.assertTrue(first["partial"], first)
        blocker.unlink()
        second = self.revert(self.root / "New.srt")
        self.assertTrue(second["success"], second)
        self.assertEqual(blocker.read_text(), "subtitle")


class ForeignLinkUnitTest(unittest.TestCase):
    def test_refused_before_any_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "target").write_text("x")
            link = root / "a.nfo"
            link.symlink_to(root / "target")
            with self.assertRaises(ForeignSidecarLink):
                write_sidecar_file(link, b"new", False, root / "backups")
            self.assertFalse((root / "backups").exists())


if __name__ == "__main__":
    unittest.main()
