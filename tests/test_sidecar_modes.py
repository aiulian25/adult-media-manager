"""Sidecar-only modes write exactly the files they name, and a missing poster is reported.
A frame chosen in the manual editor becomes a full-resolution 2:3 poster, not its preview."""

import json
import os
import shutil
import subprocess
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

    def size(self, image):
        probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width,height", "-of", "json",
                                str(image)], capture_output=True, text=True, check=True)
        stream = json.loads(probe.stdout)["streams"][0]
        return stream["width"], stream["height"]

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
    def test_a_chosen_frame_is_saved_as_a_full_resolution_2_by_3_poster(self):
        # A wide video loses its sides, a tall one its top and bottom.
        for source, poster in (("1280x720", (480, 720)), ("400x900", (400, 600))):
            with self.subTest(source):
                subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                                "-i", f"testsrc=s={source}:d=2", "-c:v", "mpeg4", str(self.video)], check=True)
                frames = self.client.post("/api/extract-thumbnails", json={"file_path": str(self.video)})
                self.assertEqual(frames.status_code, 200, frames.text)
                chosen = frames.json()["thumbnails"][0]
                self.assertEqual(self.size(chosen["path"])[0], main._THUMBNAIL_PREVIEW_WIDTH,
                                 "the picker stays light")
                response = self.client.post("/api/save-manual-metadata", json={
                    "file_path": str(self.video), "title": "Scene Title", "embed_mode": "poster_only",
                    "thumbnail_index": chosen["index"]})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(self.size(self.poster), poster)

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
