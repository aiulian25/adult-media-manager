"""Sidecar-only modes write exactly the files they name, and a missing poster is reported."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-sidecar-modes-"))
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

import app.main as main
from app.core.image_fetcher import REASON_UNREACHABLE, ImageFetchRefused
from tests.settled_client import SettledClient

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
POSTER_URL = "https://cdn.example/poster.png"
SCENE = {"title": "Scene Title", "site": "Studio", "performers": ["Ann"], "poster_url": POSTER_URL}


class SidecarModeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.media = Path(directory.name).resolve() / "media"
        self.media.mkdir()
        # Already named as the template names it, so the rename leaves it in place.
        self.video = self.media / "Scene Title.mp4"
        self.content = os.urandom(4096)
        self.video.write_bytes(self.content)
        self.poster = self.media / "Scene Title-poster.jpg"
        self.nfo = self.media / "Scene Title.nfo"
        self.fetched = []
        for patcher in (mock.patch.object(main, "_AMM_NATIVE", False),
                        mock.patch.object(main, "ALLOWED_ROOTS", frozenset({self.media})),
                        mock.patch.object(main, "_FETCH_POSTERS", True),
                        mock.patch.object(main, "fetch_image", self.fake_fetch)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = SettledClient(main.app)
        self.fetch_error = None

    async def fake_fetch(self, url, **_options):
        self.fetched.append(url)
        if self.fetch_error:
            raise self.fetch_error
        return PNG

    def rename(self, mode, scene=SCENE):
        response = self.client.post("/api/rename", json={
            "action": "move", "embed_mode": mode, "operations": [{
                "old_path": str(self.video), "template": "{scene}", "flat": True, "scene_data": scene,
                "file_data": {"path": str(self.video), "filename": self.video.name}}]})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["results"][0]["success"], response.text)
        status = self.client.get(f"/api/embed-status/{response.json()['embed_job_id']}").json()
        return status["files"][0]

    def test_each_mode_writes_only_what_it_names(self):
        for mode, poster, nfo in (("poster_only", True, False), ("nfo_without_poster", False, True),
                                  ("nfo_only", True, True)):
            with self.subTest(mode):
                self.poster.unlink(missing_ok=True)
                self.nfo.unlink(missing_ok=True)
                row = self.rename(mode)
                self.assertEqual(row["status"], "done", row)
                self.assertEqual(self.poster.exists(), poster)
                self.assertEqual(self.nfo.exists(), nfo)
                self.assertEqual(self.video.read_bytes(), self.content, "the video is untouched")
        self.assertEqual(len(self.fetched), 2, "NFO only fetched nothing")

    def test_poster_only_replaces_an_existing_poster(self):
        self.poster.write_bytes(b"old art")
        self.rename("poster_only")
        self.assertEqual(self.poster.read_bytes(), PNG)

    def test_a_poster_that_cannot_be_downloaded_is_reported(self):
        self.fetch_error = ImageFetchRefused(REASON_UNREACHABLE)
        for mode, status in (("nfo_only", "warning"), ("poster_only", "error")):
            with self.subTest(mode):
                row = self.rename(mode)
                self.assertEqual(row["status"], status, row)
                self.assertIn(REASON_UNREACHABLE, row["detail"])
        self.assertFalse(self.poster.exists())

    def test_poster_only_says_when_the_scene_has_no_poster(self):
        row = self.rename("poster_only", {**SCENE, "poster_url": ""})
        self.assertEqual(row["status"], "error", row)
        self.assertIn("has none", row["detail"])
        row = self.rename("nfo_only", {**SCENE, "poster_url": ""})
        self.assertEqual(row["status"], "done", "a scene without art is not a problem when the NFO is the job")

    def test_a_manual_save_in_poster_only_mode_writes_just_the_poster(self):
        response = self.client.post("/api/save-manual-metadata", json={
            "file_path": str(self.video), "title": "Scene Title", "embed_mode": "poster_only",
            "poster_url": POSTER_URL})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(response.json()["embed_job_id"])
        self.assertEqual(self.poster.read_bytes(), PNG)
        self.assertFalse(self.nfo.exists())


if __name__ == "__main__":
    unittest.main()
