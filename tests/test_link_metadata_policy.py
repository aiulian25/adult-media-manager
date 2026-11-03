"""Linked files keep their link and their source (audit finding F28).

    python -m unittest tests.test_link_metadata_policy

Uses the real in-place tools and FFmpeg where available, on disposable files.
"""

import asyncio
import hashlib
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-link-test-"))
os.environ.setdefault("AMM_NATIVE", "1")
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

from tests.settled_client import SettledClient  # noqa: E402

import app.main as main  # noqa: E402
from app.core.embedder import LINKED_FILE_NOTE, plan_embed  # noqa: E402

METADATA = {"title": "New Title", "performers": ["Ada"]}
CONTAINER_MODES = ("embed", "smart", "embed_only", "remux_only")
TOOLS_PRESENT = all(shutil.which(tool) for tool in
                    ("ffmpeg", "mkvpropedit", "mkvextract", "AtomicParsley"))


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class PlanTest(unittest.TestCase):
    def test_linked_files_get_no_container_strategy_in_any_mode(self):
        for mode in (*CONTAINER_MODES, "nfo_only"):
            for clear in (False, True):
                with self.subTest(mode=mode, clear=clear):
                    self.assertEqual(plan_embed(".mkv", mode, has_mkvpropedit=True,
                                                clear_metadata=clear, is_linked=True), [])


@unittest.skipUnless(TOOLS_PRESENT, "needs ffmpeg, mkvpropedit, mkvextract and AtomicParsley")
class RealToolTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def media(self, name):
        path = self.root / name
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                        "-i", "color=c=black:s=64x64:d=1", "-c:v", "mpeg4", str(path)],
                       check=True)
        return path

    def test_hardlink_is_untouched_for_every_writer_and_mode(self):
        for extension in (".mkv", ".mp4"):
            for mode in CONTAINER_MODES:
                with self.subTest(extension=extension, mode=mode):
                    source = self.media(f"source-{mode}{extension}")
                    linked = self.root / f"linked-{mode}{extension}"
                    os.link(source, linked)
                    before = digest(source)
                    result = asyncio.run(main._embed_for_mode(linked, METADATA, mode))
                    self.assertEqual(result, (True, LINKED_FILE_NOTE))
                    self.assertEqual(digest(source), before)
                    self.assertTrue(os.path.samefile(source, linked))

    def test_symlink_stays_a_symlink_and_its_target_is_untouched(self):
        for extension in (".mkv", ".mp4"):
            for mode in CONTAINER_MODES:
                with self.subTest(extension=extension, mode=mode):
                    target = self.media(f"target-{mode}{extension}")
                    link = self.root / f"link-{mode}{extension}"
                    link.symlink_to(target)
                    before = digest(target)
                    result = asyncio.run(main._embed_for_mode(link, METADATA, mode))
                    self.assertEqual(result, (True, LINKED_FILE_NOTE))
                    self.assertTrue(link.is_symlink())
                    self.assertEqual(digest(target), before)

    def test_clear_metadata_does_not_override_the_link_policy(self):
        source = self.media("source.mkv")
        linked = self.root / "linked.mkv"
        os.link(source, linked)
        before = digest(source)
        with mock.patch.object(main, "_effective_clear_metadata", return_value=True):
            asyncio.run(main._embed_for_mode(linked, METADATA, "embed"))
        self.assertEqual(digest(source), before)

    def test_link_known_only_from_the_action_is_respected(self):
        # Some network mounts report a link count of 1 for a hardlink.
        video = self.media("scene.mkv")
        before = digest(video)
        result = asyncio.run(main._embed_for_mode(video, METADATA, "smart", known_linked=True))
        self.assertEqual(result, (True, LINKED_FILE_NOTE))
        self.assertEqual(digest(video), before)

    def test_ordinary_file_is_still_tagged_in_every_mode(self):
        for extension in (".mkv", ".mp4"):
            for mode in CONTAINER_MODES:
                with self.subTest(extension=extension, mode=mode):
                    video = self.media(f"plain-{mode}{extension}")
                    before = digest(video)
                    self.assertEqual(asyncio.run(main._embed_for_mode(video, METADATA, mode)),
                                     (True, ""))
                    self.assertNotEqual(digest(video), before)

    def test_nfo_only_on_a_linked_file_has_nothing_to_report(self):
        source = self.media("source.mkv")
        linked = self.root / "linked.mkv"
        os.link(source, linked)
        self.assertEqual(asyncio.run(main._embed_for_mode(linked, METADATA, "nfo_only")),
                         (True, ""))


class WorkflowFixture(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "old.mp4"
        self.source.write_bytes(b"source video bytes")
        self.client = SettledClient(main.app)
        self.addCleanup(setattr, main.history, "entries", main.history.entries)
        main.history.entries = []
        self.container_writes = []

        async def record_write(path, metadata, mode, progress_cb=None, stage_cb=None,
                               known_linked=False):
            self.container_writes.append(path)
            return True, ""

        self.record_write = record_write

    def rename(self, action, embed_mode="embed"):
        response = self.client.post("/api/rename", json={
            "action": action, "embed_mode": embed_mode, "on_conflict": "fail",
            "operations": [{"old_path": str(self.source),
                            "scene_data": {"title": "New"},
                            "file_data": {"path": str(self.source)},
                            "template": "{scene}", "flat": True}],
        })
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def job_row(self, body):
        status = self.client.get(f"/api/embed-status/{body['embed_job_id']}").json()
        return status, status["files"][0]


class WorkflowTest(WorkflowFixture):
    def test_hardlink_rename_warns_and_leaves_the_source_alone(self):
        for mode in ("embed", "smart", "embed_only"):
            with self.subTest(mode=mode):
                self.source.write_bytes(b"source video bytes")
                body = self.rename("hardlink", mode)
                target = self.root / "New.mp4"
                self.assertEqual(self.source.read_bytes(), b"source video bytes")
                self.assertTrue(os.path.samefile(self.source, target))
                status, row = self.job_row(body)
                self.assertEqual(row["status"], "warning")
                self.assertEqual(row["detail"], LINKED_FILE_NOTE)
                self.assertEqual(status["warnings"][0]["warning"], LINKED_FILE_NOTE)
                target.unlink()
                target.with_suffix(".nfo").unlink(missing_ok=True)

    def test_symlink_rename_warns_and_keeps_the_link(self):
        body = self.rename("symlink")
        target = self.root / "New.mp4"
        self.assertTrue(target.is_symlink())
        self.assertEqual(self.source.read_bytes(), b"source video bytes")
        self.assertEqual(self.job_row(body)[1]["status"], "warning")

    def test_action_is_passed_even_when_the_link_count_looks_ordinary(self):
        real_lstat = os.lstat

        class OneLink:
            def __init__(self, status):
                self.status = status
                self.st_nlink = 1
                self.st_mode = status.st_mode

            def __getattr__(self, name):
                return getattr(self.status, name)

        with mock.patch.object(main, "_link_status", lambda path: OneLink(real_lstat(path))):
            body = self.rename("hardlink")
        self.assertEqual(self.job_row(body)[1]["detail"], LINKED_FILE_NOTE)
        self.assertEqual(self.source.read_bytes(), b"source video bytes")

    def test_hardlink_nfo_writes_a_separate_file(self):
        companion = self.root / "old.nfo"
        companion.write_text("<movie>source</movie>")
        self.rename("hardlink")
        self.assertEqual(companion.read_text(), "<movie>source</movie>")
        new_nfo = self.root / "New.nfo"
        self.assertIn("<title>New</title>", new_nfo.read_text())
        self.assertFalse(os.path.samefile(companion, new_nfo))

    def test_symlinked_nfo_is_replaced_not_written_through(self):
        companion = self.root / "old.nfo"
        companion.write_text("<movie>source</movie>")
        self.rename("symlink")
        new_nfo = self.root / "New.nfo"
        self.assertEqual(companion.read_text(), "<movie>source</movie>")
        self.assertFalse(new_nfo.is_symlink())

    def test_revert_of_a_hardlink_still_works(self):
        companion = self.root / "old.nfo"
        companion.write_text("<movie>source</movie>")
        self.rename("hardlink")
        entry = next(row for row in main.history.entries if row.action == "hardlink")
        result = self.client.post("/api/history/revert", json={"id": entry.id}).json()
        self.assertTrue(all(member["ok"] for member in result["group"]), result)
        self.assertEqual(self.source.read_bytes(), b"source video bytes")
        self.assertEqual(companion.read_text(), "<movie>source</movie>")

    def test_move_of_a_file_with_other_links_is_protected_too(self):
        other = self.root / "seeding-copy.mp4"
        os.link(self.source, other)
        body = self.rename("move", "smart")
        self.assertEqual(other.read_bytes(), b"source video bytes")
        self.assertEqual(self.job_row(body)[1]["detail"], LINKED_FILE_NOTE)

    def test_ordinary_move_is_not_warned_about(self):
        with mock.patch.object(main, "_embed_for_mode", self.record_write):
            body = self.rename("move")
        self.assertEqual(self.job_row(body)[1]["status"], "done")
        self.assertEqual(len(self.container_writes), 1)

    def test_manual_save_on_a_linked_file_warns(self):
        other = self.root / "seeding-copy.mp4"
        os.link(self.source, other)
        response = self.client.post("/api/save-manual-metadata", json={
            "file_path": str(self.source), "title": "Manual", "embed_mode": "smart"})
        self.assertEqual(response.status_code, 200, response.text)
        job = response.json()["embed_job_id"]
        row = self.client.get(f"/api/embed-status/{job}").json()["files"][0]
        self.assertEqual(row["status"], "warning")
        self.assertEqual(row["detail"], LINKED_FILE_NOTE)
        self.assertEqual(other.read_bytes(), b"source video bytes")


if __name__ == "__main__":
    unittest.main()
