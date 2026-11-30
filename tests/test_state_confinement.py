"""A revert never reaches outside the app's own undo copies (A18), which are state (A04).

    python -m unittest tests.test_state_confinement

A restore can bring in history rows from an edited archive, since the manifest is
not authenticated. Reverting a replaced sidecar copies the row's undo copy over the
sidecar and then deletes the copy, so the copy has to be one the app keeps in its
own backup folder. A row planted to point anywhere else is refused.
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-confinement-test-"))
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

from tests.settled_client import SettledClient  # noqa: E402

import app.main as main  # noqa: E402
from app.core.sidecars import ACTION_SIDECAR_REPLACED  # noqa: E402

OLD_NFO = "<movie><title>old</title></movie>"
PRECIOUS = "a file outside every allowed folder"


class Fixture(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.video = root / "media" / "clip.mp4"
        self.video.parent.mkdir()
        self.video.write_bytes(os.urandom(4096))
        self.nfo = self.video.with_suffix(".nfo")
        self.nfo.write_text(OLD_NFO)
        self.victim = root / "outside" / "victim.txt"
        self.victim.parent.mkdir()
        self.victim.write_text(PRECIOUS)
        patcher = mock.patch.object(main, "_AMM_NATIVE", True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = SettledClient(main.app)
        self.addCleanup(setattr, main.history, "entries", main.history.entries)
        main.history.entries = []

    def rewrite_nfo(self):
        response = self.client.post("/api/write-nfo", json={
            "file_path": str(self.video), "scene_data": {"title": "New"}, "file_data": {}})
        self.assertEqual(response.status_code, 200, response.text)
        return next(entry for entry in main.history.entries
                    if entry.action == ACTION_SIDECAR_REPLACED and entry.new_path == str(self.nfo))

    def revert(self, entry):
        response = self.client.post("/api/history/revert", json={"id": entry.id})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()


class PlantedRevertTest(Fixture):
    def test_a_row_pointing_outside_the_undo_copies_is_refused(self):
        entry = self.rewrite_nfo()
        rewritten = self.nfo.read_text()
        entry.old_path = str(self.victim)          # what an edited, restored archive carries
        result = self.revert(entry)
        self.assertEqual(result.get("code"), "forbidden", result)
        self.assertEqual(self.victim.read_text(), PRECIOUS, "the file outside was read or deleted")
        self.assertEqual(self.nfo.read_text(), rewritten, "the sidecar was overwritten")

    def test_a_row_pointing_into_the_data_folder_is_refused(self):
        entry = self.rewrite_nfo()
        state_file = main.DATA_DIR / "history.json"
        main.history._save()
        entry.old_path = str(state_file)
        self.assertEqual(self.revert(entry).get("code"), "forbidden")
        self.assertTrue(state_file.exists())

    def test_the_apps_own_undo_copy_still_reverts(self):
        entry = self.rewrite_nfo()
        result = self.revert(entry)
        self.assertTrue(result.get("success"), result)
        self.assertEqual(self.nfo.read_text(), OLD_NFO)


class StateTest(unittest.TestCase):
    def test_the_undo_copies_are_application_state(self):
        copy = main._SIDECAR_BACKUP_DIR / "0123456789abcdef0123456789abcdef-Old.nfo"
        # Native mode lifts the media allowlist, so only the state protection decides.
        with mock.patch.object(main, "_AMM_NATIVE", True):
            self.assertFalse(main._is_allowed_path(copy))
            self.assertFalse(main._is_allowed_path(main._SIDECAR_BACKUP_DIR))


if __name__ == "__main__":
    unittest.main()
