"""Metadata-only batch updates change the selected fields and nothing else (R08)."""

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-patch-"))
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

import app.main as main
from app.core import metadata_patch
from app.core.tools import ffmpeg_path, ffprobe_path
from tests.settled_client import SettledClient

FIXTURES = 10
OLD = {"title": "Old Title", "site": "Studio", "performers": ["Ann", "Bea"], "release_date": "2020-05-06",
       "tags": ["one", "two"], "description": "Old plot", "id": "s-1", "source": "stashdb", "network": "Network"}
NEW = {"title": "New Title", "site": "Other Studio", "performers": ["Zed"], "release_date": "2021-01-01",
       "tags": ["three"], "description": "New plot"}


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Library(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.media = Path(self.directory.name).resolve() / "media"
        self.media.mkdir()
        self.field_store = main._JsonStore(Path(self.directory.name) / "field_choices.json", dict)
        for patcher in (mock.patch.object(main, "_field_store", self.field_store),
                        mock.patch.object(main, "_AMM_NATIVE", False),
                        mock.patch.object(main, "ALLOWED_ROOTS", frozenset({self.media}))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = SettledClient(main.app)

    def tearDown(self):
        self.directory.cleanup()

    def video(self, name: str) -> Path:
        path = self.media / name
        path.write_bytes(os.urandom(128 * 1024))
        main.write_nfo(path, OLD)
        nfo = path.with_suffix(".nfo")
        # What other tools add, and what write_nfo adds beyond the patchable fields.
        nfo.write_text(nfo.read_text().replace("</movie>", "  <custom>keep me</custom>\n</movie>"))
        return path

    def request(self, paths, fields, mode="nfo_only", scene=None):
        return {"items": [{"file_path": str(p), "scene": {**(scene or NEW), "id": "t-2", "source": "tpdb"}} for p in paths],
                "fields": fields, "embed_mode": mode}


class NfoPatchTest(Library):
    def test_ten_named_files_change_only_the_selected_nfo_fields(self):
        videos = [self.video(f"Studio - Scene {i:02d}.mp4") for i in range(FIXTURES)]
        bytes_before = {p: digest(p) for p in videos}
        names_before = sorted(p.name for p in self.media.iterdir())
        nfo_before = {p: main._parse_nfo(p.with_suffix(".nfo")) for p in videos}

        plan = self.client.post("/api/metadata-patch/plan", json=self.request(videos, ["title", "tags"])).json()
        self.assertEqual(plan["changing"], FIXTURES)
        self.assertEqual(plan["bytes_written"], 0)
        first = plan["files"][0]["targets"]["nfo"]
        self.assertEqual(first["changes"], ["title", "tags"])
        self.assertEqual((first["before"]["title"], first["after"]["title"]), ("Old Title", "New Title"))
        self.assertNotIn("tags", plan["files"][0]["targets"], "an NFO-only patch touches no container")

        applied = self.client.post("/api/metadata-patch/apply", json=self.request(videos, ["title", "tags"])).json()
        self.assertIsNone(applied["embed_job_id"])
        self.assertEqual([r["changed"] for r in applied["results"]], [["tags", "title"]] * FIXTURES)
        self.assertEqual(sorted(p.name for p in self.media.iterdir()), names_before, "no path changed")
        for path in videos:
            self.assertEqual(digest(path), bytes_before[path], "the media bytes are identical")
            after = main._parse_nfo(path.with_suffix(".nfo"))
            self.assertEqual((after["title"], after["tags"]), ("New Title", ["three"]))
            for field in ("site", "performers", "release_date", "description", "scene_id", "source"):
                self.assertEqual(after[field], nfo_before[path][field], f"{field} is not touched")
            text = path.with_suffix(".nfo").read_text()
            self.assertIn("<custom>keep me</custom>", text)
            self.assertIn("<studio>Network</studio>", text, "the second studio stays")
            self.assertIn("<genre>Adult</genre>", text)
            self.assertNotIn("<genre>one</genre>", text, "genres that repeated the old tags follow them")
            self.assertIn("<genre>three</genre>", text)

    def test_a_value_that_would_not_change_is_not_written(self):
        video = self.video("a.mp4")
        identity = os.stat(video.with_suffix(".nfo"))
        applied = self.client.post("/api/metadata-patch/apply",
                                   json=self.request([video], ["title"], scene={**NEW, "title": "Old Title"})).json()
        self.assertEqual(applied["results"][0]["changed"], [])
        after = os.stat(video.with_suffix(".nfo"))
        self.assertEqual((identity.st_ino, identity.st_mtime_ns), (after.st_ino, after.st_mtime_ns))

    def test_a_locked_field_keeps_its_value(self):
        video = self.video("a.mp4")
        self.field_store.mutate(lambda store: store.__setitem__(main.compute_oshash(video), {
            "choices": {"title": {"source": "manual", "locked": True, "value": "Locked Title"}}}) or True)
        plan = self.client.post("/api/metadata-patch/plan", json=self.request([video], ["title", "site"])).json()
        nfo = plan["files"][0]["targets"]["nfo"]
        self.assertEqual(nfo["after"]["title"], "Locked Title")
        self.assertEqual(plan["files"][0]["locked"], ["title"])

    def test_a_file_without_an_nfo_gets_only_the_selected_fields(self):
        path = self.media / "bare.mp4"
        path.write_bytes(b"x" * 1024)
        self.client.post("/api/metadata-patch/apply", json=self.request([path], ["title"]))
        nfo = main._parse_nfo(path.with_suffix(".nfo"))
        self.assertEqual((nfo["title"], nfo["site"], nfo["performers"]), ("New Title", "", []))

    def test_a_broken_nfo_is_reported_and_left_alone(self):
        video = self.video("a.mp4")
        video.with_suffix(".nfo").write_text("<movie><title>unclosed")
        plan = self.client.post("/api/metadata-patch/plan", json=self.request([video], ["title"])).json()
        self.assertTrue(plan["files"][0]["targets"]["nfo"]["unreadable"])
        applied = self.client.post("/api/metadata-patch/apply", json=self.request([video], ["title"])).json()
        self.assertEqual(applied["results"][0]["error"], main.PATCH_NFO_UNREADABLE)
        self.assertEqual(video.with_suffix(".nfo").read_text(), "<movie><title>unclosed")

    def test_requests_outside_the_contract_are_refused(self):
        video = self.video("a.mp4")
        outside = Path(self.directory.name) / "outside.mp4"
        outside.write_bytes(b"x")
        self.assertEqual(self.client.post("/api/metadata-patch/apply", json=self.request([outside], ["title"])).status_code, 403)
        self.assertEqual(self.client.post("/api/metadata-patch/plan", json=self.request([video], ["quality"])).status_code, 422)
        self.assertEqual(self.client.post("/api/metadata-patch/plan", json=self.request([video], ["title"], mode="shred")).status_code, 422)
        self.assertEqual(self.client.post("/api/metadata-patch/plan", json={"items": [], "fields": ["title"], "embed_mode": "nfo_only"}).status_code, 422)


@unittest.skipUnless(shutil.which(ffmpeg_path()) and shutil.which(ffprobe_path()), "needs ffmpeg and ffprobe")
class ContainerPatchTest(Library):
    def mkv(self, name: str) -> Path:
        path = self.media / name
        subprocess.run([ffmpeg_path(), "-v", "error", "-nostdin", "-f", "lavfi", "-i", "testsrc=duration=1:size=64x64:rate=5",
                        "-metadata", "title=Old Title", "-metadata", "artist=Ann, Bea", "-metadata", "album=Studio",
                        "-metadata", "comment=one, two", "-c:v", "mpeg4", str(path)], check=True)
        return path

    def tags(self, path: Path) -> dict:
        out = subprocess.run([ffprobe_path(), "-v", "error", "-show_entries", "format_tags", "-of", "json", str(path)],
                             capture_output=True, text=True, check=True).stdout
        return metadata_patch.tags_to_metadata(json.loads(out)["format"].get("tags", {}))

    def test_a_remux_plan_shows_its_writes_and_changes_only_the_selected_tags(self):
        video = self.mkv("clip.mkv")
        size = video.stat().st_size
        plan = self.client.post("/api/metadata-patch/plan", json=self.request([video], ["title"], mode="remux_only")).json()
        tags = plan["files"][0]["targets"]["tags"]
        self.assertEqual((tags["strategy"], tags["changes"]), ("remux", ["title"]))
        self.assertEqual(tags["bytes_written"], 2 * size)
        self.assertEqual(plan["bytes_written"], 2 * size)

        applied = self.client.post("/api/metadata-patch/apply", json=self.request([video], ["title"], mode="remux_only")).json()
        self.assertTrue(applied["embed_job_id"])
        after = self.tags(video)
        self.assertEqual(after["title"], "New Title")
        self.assertEqual((after["performers"], after["site"], after["tags"]), (["Ann", "Bea"], "Studio", ["one", "two"]),
                         "excluded tags keep their values")
        self.assertFalse(video.with_suffix(".nfo").exists(), "a container-only mode writes no sidecar")
        status = self.client.get(f"/api/embed-status/{applied['embed_job_id']}").json()
        self.assertEqual((status["complete"], status["done"], status["total"]), (True, 1, 1))

    def test_a_file_that_cannot_be_tagged_is_not_counted_as_changing(self):
        fake = self.media / "not really.mp4"
        fake.write_bytes(os.urandom(4096))
        plan = self.client.post("/api/metadata-patch/plan", json=self.request([fake], ["title"], mode="remux_only")).json()
        tags = plan["files"][0]["targets"]["tags"]
        self.assertEqual((tags["strategy"], plan["changing"], plan["bytes_written"]), ("none", 0, 0))
        self.assertTrue(tags["problem"])

    def test_unchanged_tags_are_not_rewritten(self):
        video = self.mkv("clip.mkv")
        before = digest(video)
        plan = self.client.post("/api/metadata-patch/plan",
                                json=self.request([video], ["title"], mode="remux_only", scene={**NEW, "title": "Old Title"})).json()
        self.assertEqual((plan["changing"], plan["bytes_written"]), (0, 0))
        self.client.post("/api/metadata-patch/apply",
                         json=self.request([video], ["title"], mode="remux_only", scene={**NEW, "title": "Old Title"}))
        self.assertEqual(digest(video), before)


class PatchNfoTest(unittest.TestCase):
    def test_actor_portraits_survive_for_kept_names(self):
        xml = ("<movie><title>T</title><actor><name>Ann</name><thumb>ann.jpg</thumb></actor>"
               "<actor><name>Bea</name></actor></movie>")
        patched = metadata_patch.patch_nfo(xml, {"performers": ["Cid", "Ann"]}, ["performers"])
        self.assertIn("<thumb>ann.jpg</thumb>", patched)
        self.assertLess(patched.index("Cid"), patched.index("Ann"), "the new order is written")
        self.assertNotIn("Bea", patched)


class ControlCharacterTest(unittest.TestCase):
    """A17: neither NFO writer lets a character XML 1.0 forbids through."""

    hostile = "Scene\x0bTitle \x1b[1m\ufffe\tdone"
    cleaned = "SceneTitle [1m\tdone"

    def test_a_patched_nfo_stays_valid_xml(self):
        patched = metadata_patch.patch_nfo("<movie><title>T</title></movie>", {"title": self.hostile}, ["title"])
        self.assertEqual(ET.fromstring(patched.encode()).findtext("title"), self.cleaned)

    def test_a_written_nfo_stays_valid_xml(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        video = Path(directory.name) / "clip.mp4"
        video.write_bytes(b"x")
        main.write_nfo(video, {"title": self.hostile, "description": self.hostile, "site": "S",
                               "performers": [self.hostile], "tags": [self.hostile]})
        root = ET.parse(video.with_suffix(".nfo")).getroot()
        self.assertEqual([root.findtext("title"), root.findtext("plot"), root.findtext("actor/name")],
                         [self.cleaned] * 3)


if __name__ == "__main__":
    unittest.main()
