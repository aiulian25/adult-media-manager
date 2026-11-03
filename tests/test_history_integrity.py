"""Regression tests for Revert and Undo Last (audit finding F02).

    python -m unittest tests.test_history_integrity

Drives the real /api/rename and /api/history routes over disposable files, with
"nfo_only" unless a test needs a stubbed container rewrite. No provider calls.
"""

import errno
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-history-test-"))
os.environ.setdefault("AMM_NATIVE", "1")
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

from tests.settled_client import SettledClient  # noqa: E402

import app.main as main  # noqa: E402
from app.core.history import HistoryEntry, RenameHistory  # noqa: E402

CONTENT = b"source-bytes" * 512
OTHER = b"unrelated-bytes" * 512
LEGACY_ID = "legacy-entry"
CROSS_DEVICE = OSError(errno.EXDEV, "Invalid cross-device link")


class Fixture(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "old.mp4"
        self.source.write_bytes(CONTENT)
        self.target = self.root / "New.mp4"
        self.client = SettledClient(main.app)
        self.addCleanup(setattr, main.history, "entries", main.history.entries)
        main.history.entries = []

    def rename(self, action, *, source=None, embed_mode="nfo_only"):
        source = source or self.source
        response = self.client.post("/api/rename", json={
            "action": action,
            "embed_mode": embed_mode,
            "on_conflict": "fail",
            "operations": [{
                "old_path": str(source),
                "scene_data": {"title": "New"},
                "file_data": {"path": str(source)},
                "template": "{scene}",
                "flat": True,
            }],
        })
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["results"][0]

    def entries(self, action=None):
        return [entry for entry in main.history.entries
                if action is None or entry.action == action]

    def revert(self, entry):
        response = self.client.post("/api/history/revert", json={"id": entry.id})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def add_legacy(self, action, old_path, new_path):
        entry = HistoryEntry(id=LEGACY_ID, timestamp="2026-01-01 00:00:00",
                             old_path=str(old_path), new_path=str(new_path),
                             action=action, success=True)
        main.history.entries.append(entry)
        return entry


class NoOpTest(Fixture):
    def test_same_path_copy_succeeds_without_a_creation_record(self):
        self.source = self.root / "New.mp4"
        self.source.write_bytes(CONTENT)
        result = self.rename("copy")
        self.assertTrue(result["success"])
        self.assertEqual(self.entries("copy"), [])
        self.assertEqual(self.source.read_bytes(), CONTENT)

    def test_old_same_path_records_never_delete(self):
        for action in ("copy", "hardlink", "symlink", "move"):
            with self.subTest(action=action):
                main.history.entries = []
                entry = self.add_legacy(action, self.source, self.source)
                self.assertEqual(self.revert(entry)["code"], "not_revertible")
                self.assertEqual(self.source.read_bytes(), CONTENT)

    def test_old_record_with_aliased_paths_never_deletes(self):
        alias = self.root / "." / "sub" / ".." / "old.mp4"
        (self.root / "sub").mkdir()
        entry = self.add_legacy("copy", self.source, alias)
        self.assertEqual(self.revert(entry)["code"], "not_revertible")
        self.assertEqual(self.source.read_bytes(), CONTENT)


class CreatedFileTest(Fixture):
    def test_copy_revert_removes_the_copy_and_keeps_the_source(self):
        self.rename("copy")
        result = self.revert(self.entries("copy")[0])
        self.assertTrue(result["success"], result)
        self.assertFalse(self.target.exists())
        self.assertEqual(self.source.read_bytes(), CONTENT)

    def test_repeat_revert_is_terminal_even_if_the_path_is_reused(self):
        self.rename("copy")
        entry = self.entries("copy")[0]
        self.revert(entry)
        self.target.write_bytes(OTHER)
        self.assertEqual(self.revert(entry)["code"], "already_reverted")
        self.assertEqual(self.target.read_bytes(), OTHER)

    def test_replaced_copy_is_refused(self):
        self.rename("copy")
        self.target.unlink()
        self.target.write_bytes(OTHER)
        self.assertEqual(self.revert(self.entries("copy")[0])["code"], "target_changed")
        self.assertEqual(self.target.read_bytes(), OTHER)

    def test_edited_copy_is_refused(self):
        self.rename("copy")
        with open(self.target, "ab") as edited:
            edited.write(b"user edit")
        self.assertEqual(self.revert(self.entries("copy")[0])["code"], "target_changed")
        self.assertTrue(self.target.exists())

    def test_copy_is_kept_when_the_source_is_gone(self):
        for action in ("copy", "hardlink"):
            with self.subTest(action=action):
                main.history.entries = []
                self.source.write_bytes(CONTENT)
                self.rename(action)
                self.source.unlink()
                result = self.revert(self.entries(action)[0])
                self.assertEqual(result["code"], "source_missing")
                self.assertEqual(self.target.read_bytes(), CONTENT)
                self.target.unlink()

    def test_hardlink_revert_keeps_the_source(self):
        self.rename("hardlink")
        self.assertTrue(self.revert(self.entries("hardlink")[0])["success"])
        self.assertFalse(self.target.exists())
        self.assertEqual(self.source.read_bytes(), CONTENT)

    def test_symlink_revert_removes_only_the_link(self):
        self.rename("symlink")
        self.assertTrue(self.target.is_symlink())
        self.assertTrue(self.revert(self.entries("symlink")[0])["success"])
        self.assertFalse(os.path.lexists(self.target))
        self.assertEqual(self.source.read_bytes(), CONTENT)

    def test_broken_symlink_can_still_be_removed(self):
        self.rename("symlink")
        self.source.unlink()
        self.assertTrue(self.revert(self.entries("symlink")[0])["success"])
        self.assertFalse(os.path.lexists(self.target))

    def test_repointed_symlink_is_refused(self):
        self.rename("symlink")
        other = self.root / "other.mp4"
        other.write_bytes(OTHER)
        self.target.unlink()
        self.target.symlink_to(other)
        self.assertEqual(self.revert(self.entries("symlink")[0])["code"], "target_changed")
        self.assertTrue(self.target.is_symlink())

    def test_legacy_created_file_is_not_deleted(self):
        self.target.write_bytes(OTHER)
        for action in ("copy", "hardlink", "symlink"):
            with self.subTest(action=action):
                main.history.entries = []
                entry = self.add_legacy(action, self.source, self.target)
                self.assertEqual(self.revert(entry)["code"], "legacy_unverified")
                self.assertEqual(self.target.read_bytes(), OTHER)

    def test_catalog_row_of_a_reverted_copy_is_forgotten(self):
        self.rename("copy")
        self.assertTrue(main.catalog.get_states([str(self.target)]))
        self.revert(self.entries("copy")[0])
        self.assertFalse(main.catalog.get_states([str(self.target)]))


class AppRewriteTest(Fixture):
    async def fake_remux(self, path, metadata, mode, progress_cb=None, stage_cb=None,
                         known_linked=False):
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_bytes(CONTENT + b"tags")
        os.replace(temporary, path)
        return True, ""

    def test_receipt_follows_the_apps_own_embed(self):
        for action in ("copy", "move"):
            with self.subTest(action=action):
                main.history.entries = []
                self.source.write_bytes(CONTENT)
                with mock.patch.object(main, "_embed_for_mode", self.fake_remux):
                    self.rename(action, embed_mode="embed")
                self.assertEqual(self.target.read_bytes(), CONTENT + b"tags")
                result = self.revert(self.entries(action)[0])
                self.assertTrue(result["success"], result)
                self.assertFalse(self.target.exists())

    def test_change_after_the_embed_is_still_refused(self):
        with mock.patch.object(main, "_embed_for_mode", self.fake_remux):
            self.rename("copy", embed_mode="embed")
        self.target.unlink()
        self.target.write_bytes(OTHER)
        self.assertEqual(self.revert(self.entries("copy")[0])["code"], "target_changed")

    def test_companion_nfo_rewritten_by_the_app_still_reverts(self):
        (self.root / "old.nfo").write_text("<movie>old</movie>")
        self.rename("move")
        result = self.revert(self.entries("move")[0])
        self.assertEqual([member["ok"] for member in result["group"]], [True, True],
                         result)
        self.assertTrue(self.source.exists())
        self.assertTrue((self.root / "old.nfo").exists())

    def test_write_nfo_route_keeps_the_companion_revertible(self):
        (self.root / "old.nfo").write_text("<movie>old</movie>")
        self.rename("move")
        response = self.client.post("/api/write-nfo", json={
            "file_path": str(self.target), "scene_data": {"title": "Again"},
            "file_data": {},
        })
        self.assertEqual(response.status_code, 200, response.text)
        result = self.revert(self.entries("move")[0])
        self.assertTrue(all(member["ok"] for member in result["group"]), result)


class MoveTest(Fixture):
    def test_move_revert_restores_file_and_catalog(self):
        self.rename("move")
        main.catalog.upsert_scanned([{"path": str(self.target), "oshash": "abc", "size": 1}])
        main.catalog.mark_organized(str(self.target), oshash="abc")
        result = self.revert(self.entries("move")[0])
        self.assertTrue(result["success"], result)
        self.assertEqual(self.source.read_bytes(), CONTENT)
        self.assertFalse(main.catalog.get_states([str(self.target)]))
        states = main.catalog.get_states([str(self.source)])
        self.assertIn(str(self.source), states)
        self.assertFalse(states[str(self.source)].get("organized"))

    def test_replaced_move_target_is_refused(self):
        self.rename("move")
        self.target.unlink()
        self.target.write_bytes(OTHER)
        self.assertEqual(self.revert(self.entries("move")[0])["code"], "target_changed")
        self.assertEqual(self.target.read_bytes(), OTHER)
        self.assertFalse(self.source.exists())

    def test_existing_original_location_is_refused(self):
        self.rename("move")
        self.source.write_bytes(OTHER)
        self.assertEqual(self.revert(self.entries("move")[0])["code"], "source_exists")
        self.assertEqual(self.source.read_bytes(), OTHER)
        self.assertTrue(self.target.exists())

    def test_gone_target_keeps_its_code(self):
        self.rename("move")
        self.target.unlink()
        self.assertEqual(self.revert(self.entries("move")[0])["code"], "already_reverted")

    def test_legacy_move_still_reverts_because_it_deletes_nothing(self):
        self.target.write_bytes(CONTENT)
        self.source.unlink()
        entry = self.add_legacy("move", self.source, self.target)
        self.assertTrue(self.revert(entry)["success"])
        self.assertEqual(self.source.read_bytes(), CONTENT)

    def test_cross_device_reverse_move(self):
        self.source.chmod(0o640)
        self.rename("move")
        with mock.patch("app.core.history.commit_without_overwrite", side_effect=CROSS_DEVICE):
            result = self.revert(self.entries("move")[0])
        self.assertTrue(result["success"], result)
        self.assertEqual(self.source.read_bytes(), CONTENT)
        self.assertEqual(stat.S_IMODE(self.source.stat().st_mode), 0o640)
        self.assertFalse(self.target.exists())

    def test_failed_reverse_copy_keeps_the_file_and_can_be_retried(self):
        self.rename("move")
        entry = self.entries("move")[0]

        def full_disk(source, destination, **_):
            Path(destination).write_bytes(b"partial")
            raise OSError(errno.ENOSPC, "No space left")

        with mock.patch("app.core.history.commit_without_overwrite", side_effect=CROSS_DEVICE), \
                mock.patch("shutil.copyfile", full_disk):
            self.assertEqual(self.revert(entry)["code"], "error")
        self.assertEqual(self.target.read_bytes(), CONTENT)
        self.assertFalse(self.source.exists())
        self.assertEqual(list(self.root.glob(".amm_*")), [])
        self.assertTrue(self.revert(entry)["success"])
        self.assertEqual(self.source.read_bytes(), CONTENT)

    def test_other_reverse_rename_errors_are_reported_without_copying(self):
        self.rename("move")
        denied = OSError(errno.EACCES, "Permission denied")
        with mock.patch("app.core.history.commit_without_overwrite", side_effect=denied), \
                mock.patch("shutil.copyfile") as copy:
            self.assertEqual(self.revert(self.entries("move")[0])["code"], "error")
        copy.assert_not_called()
        self.assertTrue(self.target.exists())

    @unittest.skipUnless(
        os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK)
        and os.stat("/dev/shm").st_dev != os.stat(tempfile.gettempdir()).st_dev,
        "no second writable filesystem")
    def test_real_cross_filesystem_reverse_move_restores_catalog(self):
        with tempfile.TemporaryDirectory(dir="/dev/shm") as other:
            target = Path(other) / "New.mp4"
            main.history.add_entries([
                (self.source, target, "move", True, None, None,
                 self.real_move_identity(target))])
            main.catalog.upsert_scanned([{"path": str(target), "oshash": "abc", "size": 1}])
            result = self.revert(self.entries("move")[0])
            self.assertTrue(result["success"], result)
            self.assertEqual(self.source.read_bytes(), CONTENT)
            self.assertFalse(target.exists())
            self.assertFalse(main.catalog.get_states([str(target)]))
            self.assertIn(str(self.source), main.catalog.get_states([str(self.source)]))

    def real_move_identity(self, target):
        from app.core.dedupe import FileIdentity
        from app.core.file_commit import atomic_copy
        atomic_copy(self.source, target)
        self.source.unlink()
        return FileIdentity.of(os.lstat(target))


class GroupAndUndoTest(Fixture):
    def test_group_partial_failure_is_reported(self):
        (self.root / "old.srt").write_text("subtitle")
        self.rename("move")
        (self.root / "New.srt").write_text("edited by the user")
        result = self.revert(self.entries("move")[0])
        self.assertTrue(result["partial"], result)
        codes = {Path(member["new_path"]).name: member["code"] for member in result["group"]}
        self.assertEqual(codes["New.mp4"], "ok")
        self.assertEqual(codes["New.srt"], "target_changed")
        self.assertEqual((self.root / "New.srt").read_text(), "edited by the user")

    def test_partial_group_can_be_retried_after_the_blocker_is_resolved(self):
        (self.root / "old.srt").write_text("subtitle")
        self.rename("move")
        subtitle = self.root / "New.srt"
        subtitle.write_text("edited by the user")
        primary = self.entries("move")[0]
        self.revert(primary)

        rows = {row["id"]: row for row in self.client.get("/api/history").json()["entries"]}
        self.assertTrue(rows[primary.id]["revertible"])

        retry = self.revert(primary)
        self.assertEqual(retry["code"], "target_changed")

        subtitle.unlink()
        self.assertEqual(self.revert(primary)["code"], "already_reverted")

    def test_full_group_revert_is_not_partial(self):
        (self.root / "old.srt").write_text("subtitle")
        self.rename("move")
        self.assertFalse(self.revert(self.entries("move")[0])["partial"])

    def test_undo_last_only_reverts_moves(self):
        moved_source = self.root / "first.mp4"
        moved_source.write_bytes(CONTENT)
        self.rename("move", source=moved_source)
        self.rename_copy_to_other_name()
        data = self.client.post("/api/history/undo").json()
        self.assertTrue(data["success"], data)
        self.assertEqual(moved_source.read_bytes(), CONTENT)
        self.assertTrue((self.root / "Second.mp4").exists())

    def rename_copy_to_other_name(self):
        response = self.client.post("/api/rename", json={
            "action": "copy", "embed_mode": "nfo_only", "on_conflict": "fail",
            "operations": [{"old_path": str(self.source),
                            "scene_data": {"title": "Second"},
                            "file_data": {"path": str(self.source)},
                            "template": "{scene}", "flat": True}],
        })
        self.assertTrue(response.json()["results"][0]["success"], response.text)

    def test_undo_last_skips_a_changed_move_without_touching_it(self):
        self.rename("move")
        self.target.unlink()
        self.target.write_bytes(OTHER)
        data = self.client.post("/api/history/undo").json()
        self.assertFalse(data["success"])
        self.assertEqual(self.target.read_bytes(), OTHER)

    def test_undo_last_steps_over_an_old_same_path_record(self):
        older_source = self.root / "first.mp4"
        older_source.write_bytes(CONTENT)
        self.rename("move", source=older_source)
        self.add_legacy("move", self.source, self.source)
        data = self.client.post("/api/history/undo").json()
        self.assertTrue(data["success"], data)
        self.assertEqual(older_source.read_bytes(), CONTENT)
        self.assertEqual(self.source.read_bytes(), CONTENT)

    def test_undo_last_does_not_revert_twice(self):
        self.rename("move")
        self.assertTrue(self.client.post("/api/history/undo").json()["success"])
        self.target.write_bytes(OTHER)
        self.assertFalse(self.client.post("/api/history/undo").json()["success"])
        self.assertEqual(self.target.read_bytes(), OTHER)


class PersistenceTest(Fixture):
    def setUp(self):
        super().setUp()
        self.history_file = self.root / "history-store" / "history.json"

    def test_old_history_file_still_loads(self):
        self.history_file.parent.mkdir()
        self.history_file.write_text(json.dumps([{
            "id": "x", "timestamp": "t", "old_path": "/a", "new_path": "/b",
            "action": "copy", "success": True, "error": None, "group_id": None,
        }]))
        entry = RenameHistory(self.history_file).get_entry("x")
        self.assertIsNotNone(entry)
        self.assertEqual(entry.new_path, "/b")

    def test_receipt_and_terminal_state_survive_a_restart(self):
        self.rename("copy")
        store = RenameHistory(self.history_file)
        store.entries = list(main.history.entries)
        entry = store.entries[0]
        self.assertTrue(store.revert_entry(entry)[0])
        self.target.write_bytes(OTHER)

        reloaded = RenameHistory(self.history_file)
        self.assertEqual(reloaded.revert_entry(reloaded.get_entry(entry.id)),
                         (False, "already_reverted"))
        self.assertEqual(self.target.read_bytes(), OTHER)

    def test_retention_limit_keeps_receipts_on_surviving_rows(self):
        self.rename("copy")
        store = RenameHistory(self.history_file)
        store.entries = [e for e in main.history.entries if e.action == "copy"]
        kept = store.entries[0]
        store._max_entries = 2
        store.add_entries([(self.root / "a", self.root / "b", "move", False, "failed")])
        self.assertIsNotNone(store.get_entry(kept.id))
        store.add_entries([(self.root / "c", self.root / "d", "move", False, "failed")])
        self.assertIsNone(store.get_entry(kept.id))
        self.assertTrue(self.target.exists())

    def test_reverted_rows_stop_offering_revert(self):
        self.rename("copy")
        entry = self.entries("copy")[0]
        self.assertTrue(main.history.is_revertible(entry))
        self.revert(entry)
        self.assertFalse(main.history.is_revertible(entry))

    def test_path_outside_allowed_roots_is_still_refused(self):
        self.rename("copy")
        with mock.patch.object(main, "_is_allowed_path", return_value=False):
            self.assertEqual(self.revert(self.entries("copy")[0])["code"], "forbidden")
        self.assertTrue(self.target.exists())


if __name__ == "__main__":
    unittest.main()
