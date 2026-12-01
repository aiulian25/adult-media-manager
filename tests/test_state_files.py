"""The app's state files survive damage and versions, and secrets stay private
(A10, A11, A12).

    python -m unittest tests.test_state_files

Nothing the app could not read is ever written over: it keeps what it can and copies
the original aside first. Files that can hold the API keys are owner-only.
"""

import asyncio
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-state-files-test-"))
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

import app.main as main  # noqa: E402
from app.core import backup  # noqa: E402
from app.core.file_commit import UNREADABLE_COPY_MARK  # noqa: E402
from app.core.history import RenameHistory  # noqa: E402
from tests.settled_client import SettledClient  # noqa: E402

ROWS = 20
DOCKER_DEFAULT_UMASK = 0o002
OWNER_ONLY = 0o600
WORLD_READABLE = 0o664
OPEN_FOLDER, CLOSED_FOLDER, PRIVATE_FOLDER = 0o775, 0o750, 0o700


class Folder(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def kept_copies(self, name):
        return [path for path in self.root.iterdir() if path.name.startswith(name + UNREADABLE_COPY_MARK)]


class HistoryTest(Folder):
    def setUp(self):
        super().setUp()
        self.file = self.root / "history.json"
        RenameHistory(self.file).add_entries(
            [(Path(f"/m/a{i}.mp4"), Path(f"/m/b{i}.mp4"), "move", True) for i in range(ROWS)])
        self.rows = json.loads(self.file.read_text())

    def test_a_field_from_a_newer_version_is_ignored(self):
        self.rows[0]["added_by_a_newer_version"] = "value"
        self.file.write_text(json.dumps(self.rows))
        self.assertEqual(len(RenameHistory(self.file).entries), ROWS)

    def test_an_unreadable_row_costs_only_that_row_and_the_file_is_kept(self):
        original = json.dumps(self.rows[:1] + [{"id": "no other fields"}] + ["not a row"] + self.rows[1:])
        self.file.write_text(original)
        history = RenameHistory(self.file)
        self.assertEqual(len(history.entries), ROWS)
        history.add_entries([(Path("/m/c.mp4"), Path("/m/d.mp4"), "move", True)])
        self.assertEqual([copy.read_text() for copy in self.kept_copies("history.json")], [original])

    def test_a_damaged_file_is_kept_before_anything_overwrites_it(self):
        damaged = self.file.read_text()[:300]
        self.file.write_text(damaged)
        history = RenameHistory(self.file)
        history.add_entries([(Path("/m/c.mp4"), Path("/m/d.mp4"), "move", True)])
        self.assertEqual([copy.read_text() for copy in self.kept_copies("history.json")], [damaged])

    def test_a_damaged_file_is_repaired_once_its_copy_is_kept(self):
        self.file.write_text(self.file.read_text()[:300])
        RenameHistory(self.file)
        RenameHistory(self.file)                      # the next start finds a good file
        self.assertEqual(len(self.kept_copies("history.json")), 1)

    def test_without_a_copy_the_file_is_never_written_over(self):
        damaged = self.file.read_text()[:300]
        self.file.write_text(damaged)
        with mock.patch("app.core.history.keep_unreadable_copy", return_value=None):
            history = RenameHistory(self.file)
            history.add_entries([(Path("/m/c.mp4"), Path("/m/d.mp4"), "move", True)])
        self.assertEqual(self.file.read_text(), damaged)

    def test_a_restore_refuses_a_row_it_cannot_read(self):
        history = RenameHistory(self.file)
        with self.assertRaises(ValueError):
            history.replace_all(self.rows + [{"id": "no other fields"}])
        self.assertEqual(len(history.entries), ROWS)


class StoreTest(Folder):
    def setUp(self):
        super().setUp()
        self.file = self.root / "match_cache.json"

    def add_one(self):
        store = main._JsonStore(self.file, dict)
        store.mutate(lambda cache: cache.__setitem__("new", {"confirmed": True}) or True)
        return json.loads(self.file.read_text())

    def test_a_damaged_store_is_kept_before_it_starts_empty(self):
        damaged = json.dumps({f"hash{i}": {"confirmed": True} for i in range(ROWS)})[:200]
        self.file.write_text(damaged)
        self.assertEqual(self.add_one(), {"new": {"confirmed": True}})
        self.assertEqual([copy.read_text() for copy in self.kept_copies("match_cache.json")], [damaged])

    def test_a_damaged_store_is_repaired_once_its_copy_is_kept(self):
        self.file.write_text('{"cut short')
        main._JsonStore(self.file, dict).get()
        main._JsonStore(self.file, dict).get()        # the next start finds a good file
        self.assertEqual(len(self.kept_copies("match_cache.json")), 1)

    def test_without_a_copy_the_store_is_never_written_over(self):
        self.file.write_text('{"cut short')
        with mock.patch.object(main, "keep_unreadable_copy", return_value=None):
            self.add_one_without_reading()
        self.assertEqual(self.file.read_text(), '{"cut short')

    def add_one_without_reading(self):
        store = main._JsonStore(self.file, dict)
        store.mutate(lambda cache: cache.__setitem__("new", {"confirmed": True}) or True)

    def test_a_store_of_the_wrong_kind_is_kept_too(self):
        self.file.write_text("[1, 2, 3]")
        self.add_one()
        self.assertEqual([copy.read_text() for copy in self.kept_copies("match_cache.json")], ["[1, 2, 3]"])

    def test_a_missing_store_simply_starts_empty(self):
        self.assertEqual(self.add_one(), {"new": {"confirmed": True}})
        self.assertEqual(self.kept_copies("match_cache.json"), [])


class DurableWriteTest(Folder):
    """A11: every atomic save flushes its data before the rename that publishes it."""

    def test_each_writer_flushes_before_it_replaces(self):
        flushed = []
        with mock.patch.object(main, "flush_to_disk", side_effect=flushed.append), \
                mock.patch("app.core.history.flush_to_disk", side_effect=flushed.append), \
                mock.patch.object(main, "_SETTINGS_FILE", self.root / "settings.json"):
            main._save_settings({})
            main._JsonStore(self.root / "store.json", dict).mutate(lambda cache: cache.update(key=1) or True)
            RenameHistory(self.root / "history.json").add_entries([(Path("/m/a.mp4"), Path("/m/b.mp4"), "move", True)])
        self.assertEqual(sorted(path.name for path in flushed), ["history.json.tmp", "settings.json.tmp", "store.json.tmp"])


class RestoredValueTest(Folder):
    """S3: a restored or hand-edited value of the wrong kind reads as unset, never crashes."""

    def test_settings_of_the_wrong_type_read_as_unset(self):
        settings = self.root / "settings.json"
        settings.write_text(json.dumps({"locale": ["en"], "theme": {"x": 1}, "embed_mode": 3,
                                        "performer_order": None, "tpdb_api_key": 12345}))
        with mock.patch.object(main, "_SETTINGS_FILE", settings), mock.patch.dict(os.environ, {"TPDB_API_KEY": ""}):
            read = (main._effective_locale(), main._effective_theme(), main._effective_embed_mode(),
                    main._effective_performer_order(), main._effective_key("TPDB_API_KEY", "tpdb_api_key"))
        self.assertEqual(read, (main._DEFAULT_LOCALE, main._DEFAULT_THEME, main._DEFAULT_EMBED_MODE,
                                main._DEFAULT_PERFORMER_ORDER, (None, None)))

    def test_a_stored_portrait_that_is_not_a_web_url_is_never_used(self):
        portraits = main._JsonStore(self.root / "performer_images.json", dict)
        portraits.mutate(lambda cache: cache.update({"ann": "file:///etc/passwd", "bea": 5,
                                                     "cid": "https://cdn.example/cid.jpg"}) or True)
        with mock.patch.object(main, "_performer_images_store", portraits):
            found = [main._performer_image_lookup(name) for name in ("Ann", "Bea", "Cid")]
        self.assertEqual(found, [None, None, "https://cdn.example/cid.jpg"])


class UnreadableNoticeTest(unittest.TestCase):
    """A11: the page is told once that a store could not be read, and where its copy is."""

    def test_a_kept_copy_is_reported_once(self):
        copy = main.DATA_DIR / "match_cache.json.unreadable-20260101-000000"
        copy.write_text("{")
        self.addCleanup(copy.unlink)
        client = SettledClient(main.app)
        self.assertIn(copy.name, client.get("/api/state/unreadable").json()["copies"])
        self.assertEqual(client.post("/api/state/unreadable/acknowledge").status_code, 204)
        self.assertNotIn(copy.name, client.get("/api/state/unreadable").json()["copies"])


class PrivateFilesTest(Folder):
    def setUp(self):
        super().setUp()
        previous = os.umask(DOCKER_DEFAULT_UMASK)
        self.addCleanup(os.umask, previous)

    def mode(self, path):
        return stat.S_IMODE(path.stat().st_mode)

    def test_saved_settings_are_owner_only(self):
        settings = self.root / "settings.json"
        with mock.patch.object(main, "_SETTINGS_FILE", settings):
            main._save_settings({"tpdb_api_key": "dummy"})
        self.assertEqual(self.mode(settings), OWNER_ONLY)

    def test_saved_sessions_are_owner_only(self):
        """Each session keeps a fingerprint of the token, so others mustn't read them."""
        main._api_guard.issue_session()
        self.assertEqual(self.mode(main._SESSIONS_FILE), OWNER_ONLY)

    def test_a_written_archive_is_owner_only(self):
        member = self.root / "settings.json"
        member.write_text("{}")
        archive = self.root / "backup.zip"
        backup.write_archive(archive, {"settings.json": member}, {})
        self.assertEqual(self.mode(archive), OWNER_ONLY)

    def test_files_from_older_versions_are_made_private_at_startup(self):
        settings, sessions, archives = self.root / "settings.json", self.root / "sessions.json", self.root / "backups"
        archives.mkdir()
        old_backup = archives / "backup-old.zip"
        for path in (settings, sessions, old_backup):
            path.write_text("{}")
            path.chmod(WORLD_READABLE)
        with mock.patch.object(main, "_SETTINGS_FILE", settings), mock.patch.object(main, "_SESSIONS_FILE", sessions), \
                mock.patch.object(main, "_STATE_BACKUP_DIR", archives):
            asyncio.run(main._make_secret_files_private())
        self.assertEqual([self.mode(path) for path in (settings, sessions, old_backup)], [OWNER_ONLY] * 3)

    def test_the_data_folder_is_closed_to_other_users_at_startup(self):
        """It holds the rename history and frames from the videos; a stricter mode stays."""
        for before, after in ((OPEN_FOLDER, CLOSED_FOLDER), (PRIVATE_FOLDER, PRIVATE_FOLDER)):
            with self.subTest(mode=oct(before)):
                folder = self.root / f"data-{before:o}"
                folder.mkdir()
                folder.chmod(before)
                with mock.patch.object(main, "DATA_DIR", folder):
                    asyncio.run(main._make_secret_files_private())
                self.assertEqual(self.mode(folder), after)

    def test_backups_made_and_uploaded_through_the_api_are_owner_only(self):
        client = SettledClient(main.app)
        made = client.post("/api/backups", json={"include_secrets": True}).json()["name"]
        self.assertEqual(self.mode(main._STATE_BACKUP_DIR / made), OWNER_ONLY)
        uploaded = client.post("/api/backups/upload", content=client.get(f"/api/backups/{made}").content)
        self.assertEqual(uploaded.status_code, 200, uploaded.text)
        self.assertEqual(self.mode(main._STATE_BACKUP_DIR / uploaded.json()["name"]), OWNER_ONLY)


if __name__ == "__main__":
    unittest.main()
