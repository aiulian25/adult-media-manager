"""Backup and restore of the app's state (R11)."""

import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import closing
from pathlib import Path

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-backup-"))
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

import app.main as main
from app.core import backup
from tests.settled_client import SettledClient

REPOSITORY = Path(__file__).resolve().parent.parent
INSTANCE_TIMEOUT_SECONDS = 120


def instance(data_dir: Path, *arguments) -> dict:
    """Run one command in a separate app instance with its own data folder."""
    environment = {**os.environ, "DATA_DIR": str(data_dir), "AMM_NATIVE": "1", "AMM_UPDATE_CHECK": "0",
                   "PYTHONPATH": str(REPOSITORY), "TPDB_API_KEY": "", "STASHDB_API_KEY": ""}
    run = subprocess.run([sys.executable, "-m", "tests.backup_instance", *map(str, arguments)], cwd=REPOSITORY,
                         env=environment, capture_output=True, text=True, timeout=INSTANCE_TIMEOUT_SECONDS)
    if run.returncode != 0:
        raise AssertionError(run.stderr[-2000:])
    return json.loads(run.stdout.strip().splitlines()[-1])


class RoundTripTest(unittest.TestCase):
    """Instance A builds state and backs it up; a fresh instance B restores it."""

    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        root = Path(cls.folder.name)
        cls.media = root / "media"
        cls.media.mkdir()
        cls.seeded = instance(root / "a", "seed", cls.media)

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def test_a_fresh_instance_gets_every_id_decision_and_history_row_back(self):
        restored = instance(Path(self.folder.name) / "b", "restore", self.seeded["plain"]["path"], self.media)
        self.assertEqual(restored["status"], 200, restored["response"])
        before, after = self.seeded["dump"], restored["dump"]
        for store in [*main._BACKUP_DATABASES, *main._BACKUP_JSON_STORES, "history", "sidecar_copies"]:
            self.assertEqual(after[store], before[store], f"{store} came back as it was")
        self.assertTrue(before["catalog.db"]["files"] and before["field_choices.json"] and before["history"])
        self.assertEqual(after["settings"], {"locale": "de", "tpdb_api_key": "key-from-B"},
                         "settings come back; a key the backup left out stays as it was")
        self.assertEqual(restored["preview"]["problems"], [])
        self.assertFalse(restored["preview"]["signed"], "another installation's archive is not signed here")
        self.assertEqual(restored["untrusted_status"], 422, "so it is restored only once the user trusts it")
        self.assertEqual([(root["path"], root["records"], root["present"]) for root in restored["preview"]["roots"]],
                         [(str(Path(*self.media.parts[:3])), 2, True)])

        self.assertTrue(restored["copies_here"], "undo rows point at this instance's own sidecar copies")
        revert = restored["revert"]
        self.assertEqual(revert["status"], 200, revert["body"])
        self.assertIn("First title", revert["nfo"], "undo in the new instance uses the restored sidecar copy")

    def test_credentials_are_left_out_unless_chosen(self):
        self.assertNotIn("tpdb_api_key", self.seeded["plain_settings"])
        self.assertEqual(self.seeded["plain_settings"]["locale"], "de")
        self.assertFalse(self.seeded["plain"]["secrets_included"])
        self.assertEqual(self.seeded["secret_settings"]["tpdb_api_key"], "key-from-A")
        self.assertTrue(self.seeded["with_secrets"]["secrets_included"])

    def test_a_failed_restore_puts_the_previous_state_back(self):
        outcome = instance(Path(self.folder.name) / "c", "restore-failing", self.seeded["plain"]["path"])
        self.assertEqual(outcome["status"], 500)
        self.assertTrue(outcome["unchanged"], "catalog, history and match cache are as before")
        self.assertEqual(outcome["settings"], {"tpdb_api_key": "key-from-B", "locale": "fr"})


def reforged(source: Path, change) -> bytes:
    """The archive with `change(members)` applied and its checksums rewritten to match,
    as someone editing it would. Its signature can't be rewritten without the key."""
    def change_and_recount(members):
        change(members)
        manifest = json.loads(members["manifest.json"])
        for name, meta in manifest["files"].items():
            meta.update(size=len(members[name]), sha256=hashlib.sha256(members[name]).hexdigest())
        members["manifest.json"] = json.dumps(manifest).encode()
    return rewritten(source, change_and_recount)


def rewritten(source: Path, change) -> bytes:
    """The archive with `change(members)` applied, keeping its manifest unless the change edits it."""
    with zipfile.ZipFile(source) as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    change(members)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return out.getvalue()


class ArchiveCheckTest(unittest.TestCase):
    def setUp(self):
        self.client = SettledClient(main.app)
        response = self.client.post("/api/backups", json={})
        self.assertEqual(response.status_code, 200, response.text)
        self.name = response.json()["name"]
        self.path = main._STATE_BACKUP_DIR / self.name

    def upload(self, data: bytes):
        return self.client.post("/api/backups/upload", content=data)

    def test_an_untouched_backup_previews_cleanly(self):
        preview = self.client.post("/api/backups/preview", json={"name": self.name}).json()
        self.assertEqual((preview["problems"], preview["app_version"], preview["current_version"]),
                         ([], main.APP_VERSION, main.APP_VERSION))
        self.assertTrue(preview["signed"], "a backup made here carries this installation's signature")
        self.assertIn("history.json", [store["store"] for store in preview["stores"]])

    def test_a_changed_member_is_refused_before_anything_is_restored(self):
        def same_size(members):
            changed = bytearray(members["settings.json"])
            changed[0] ^= 1
            members["settings.json"] = bytes(changed)

        def resized(members):
            members["settings.json"] += b" "

        self.assertEqual(self.upload(rewritten(self.path, resized)).status_code, 422)
        uploaded = self.upload(rewritten(self.path, same_size))
        self.assertEqual(uploaded.status_code, 200, "the manifest alone still reads as a backup")
        name = uploaded.json()["name"]
        settings_before = main._SETTINGS_FILE.read_bytes() if main._SETTINGS_FILE.exists() else None
        self.assertEqual(self.client.post("/api/backups/preview", json={"name": name}).status_code, 422)
        self.assertEqual(self.client.post("/api/backups/restore", json={"name": name}).status_code, 422)
        self.assertEqual(main._SETTINGS_FILE.read_bytes() if main._SETTINGS_FILE.exists() else None, settings_before)
        self.assertFalse(list(main._STATE_BACKUP_DIR.glob(f"{main._BACKUP_KIND_BEFORE_RESTORE}-*")),
                         "a refused archive does not even start a restore")

    def test_an_edited_backup_with_matching_checksums_needs_trust(self):
        """A18: rewriting the checksums along with a member doesn't make an archive pass as ours."""
        def locale_changed(members):
            settings = json.loads(members["settings.json"])
            members["settings.json"] = json.dumps({**settings, "locale": "fr"}).encode()

        uploaded = self.upload(reforged(self.path, locale_changed))
        self.assertEqual(uploaded.status_code, 200, uploaded.text)
        name = uploaded.json()["name"]
        preview = self.client.post("/api/backups/preview", json={"name": name}).json()
        self.assertEqual((preview["problems"], preview["signed"]), ([], False))
        refused = self.client.post("/api/backups/restore", json={"name": name})
        self.assertEqual((refused.status_code, refused.json()["detail"]), (422, main.BACKUP_UNSIGNED_MESSAGE))

    def test_a_history_row_pointing_outside_the_undo_copies_is_refused_even_when_trusted(self):
        """A18: a planted undo row is caught at restore, not only at revert."""
        planted = {"id": "planted", "timestamp": "2026-01-01T00:00:00", "old_path": "/etc/passwd",
                   "new_path": "/media/clip.nfo", "action": "sidecar_replaced", "success": True}

        def history_planted(members):
            members["history.json"] = json.dumps(json.loads(members["history.json"]) + [planted]).encode()

        name = self.upload(reforged(self.path, history_planted)).json()["name"]
        preview = self.client.post("/api/backups/preview", json={"name": name}).json()
        self.assertIn(main.BACKUP_FOREIGN_UNDO_MESSAGE, preview["problems"])
        refused = self.client.post("/api/backups/restore", json={"name": name, "trust_unsigned": True})
        self.assertEqual(refused.status_code, 422)
        self.assertIn(main.BACKUP_FOREIGN_UNDO_MESSAGE, refused.json()["detail"])

    def test_a_history_row_that_is_not_a_row_reads_as_damaged(self):
        def history_damaged(members):
            members["history.json"] = json.dumps(json.loads(members["history.json"]) + ["not a row"]).encode()

        name = self.upload(reforged(self.path, history_damaged)).json()["name"]
        preview = self.client.post("/api/backups/preview", json={"name": name})
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertIn(main.BACKUP_STORE_DAMAGED_MESSAGE.format(store="history.json"), preview.json()["problems"])

    def test_added_removed_and_escaping_members_and_other_files_are_refused(self):
        def added(members):
            members["extra.json"] = b"{}"

        def removed(members):
            del members["settings.json"]

        def escaping(members):
            manifest = json.loads(members[backup.MANIFEST])
            manifest["files"]["../outside.json"] = {"size": 2, "sha256": "0" * 64}
            members["../outside.json"] = b"{}"
            members[backup.MANIFEST] = json.dumps(manifest).encode()

        def newer(members):
            manifest = json.loads(members[backup.MANIFEST])
            manifest["format_version"] = backup.FORMAT_VERSION + 1
            members[backup.MANIFEST] = json.dumps(manifest).encode()

        for change in (added, removed, escaping, newer):
            self.assertEqual(self.upload(rewritten(self.path, change)).status_code, 422, change.__name__)
        self.assertEqual(self.upload(b"not a zip").status_code, 422)
        self.assertFalse(list(main._STATE_BACKUP_DIR.glob("*.partial")), "a refused upload leaves nothing behind")

    def test_a_backup_from_a_newer_schema_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            manifest = backup.extract_archive(self.path, work, main._BACKUP_STORE_NAMES)
            with closing(sqlite3.connect(str(work / "catalog.db"))) as connection:
                connection.execute("PRAGMA user_version=999")
            members = {name: work / name for name in manifest["files"]}
            backup.write_archive(work / "newer.zip", members, {"app_version": "99.0.0"})
            name = self.upload((work / "newer.zip").read_bytes()).json()["name"]
        preview = self.client.post("/api/backups/preview", json={"name": name}).json()
        self.assertEqual(preview["problems"], [main.BACKUP_NEWER_SCHEMA_MESSAGE.format(store="catalog.db")])
        self.assertEqual(self.client.post("/api/backups/restore", json={"name": name}).status_code, 422)

    def test_a_restore_never_runs_while_files_are_being_changed(self):
        owner = "test-operation:1"
        self.assertTrue(main._path_claims.claim(owner, [Path(tempfile.gettempdir()) / "busy.mp4"]))
        try:
            self.assertEqual(self.client.post("/api/backups/restore", json={"name": self.name}).status_code, 409)
            self.assertEqual(self.client.post("/api/backups", json={}).status_code, 409)
            self.assertTrue(self.client.get("/api/backups").json()["busy"])
        finally:
            main._path_claims.release(owner)

    def test_a_backup_is_removed_only_when_asked(self):
        self.assertIn(self.name, [entry["name"] for entry in self.client.get("/api/backups").json()["backups"]])
        self.assertEqual(self.client.post("/api/backups/delete", json={"name": self.name}).status_code, 200)
        self.assertFalse(self.path.exists())
        self.assertEqual(self.client.post("/api/backups/delete", json={"name": "../history.json"}).status_code, 404)

    def test_names_outside_the_backup_folder_are_not_served(self):
        for name in ("../settings.json", "settings.json", ".hidden.zip"):
            self.assertEqual(self.client.post("/api/backups/preview", json={"name": name}).status_code, 404)
        self.assertFalse(main._is_allowed_path(self.path), "the file browser cannot reach backups")


class SettingsMergeTest(unittest.TestCase):
    def test_restored_settings_keep_keys_the_archive_lacks(self):
        self.assertEqual(backup.restored_settings({"locale": "de"}, {"locale": "fr", "tpdb_api_key": "k"}),
                         {"locale": "de", "tpdb_api_key": "k"})
        self.assertEqual(backup.restored_settings({"tpdb_api_key": "new"}, {"tpdb_api_key": "old"}),
                         {"tpdb_api_key": "new"})


if __name__ == "__main__":
    unittest.main()
