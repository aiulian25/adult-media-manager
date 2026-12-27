"""A folder swapped for a symlink during an embed can't redirect it (S2).

    python -m unittest tests.test_embed_swap_race

The remux, mkvpropedit and AtomicParsley all reach the video by path, and the in-place
editors write to it directly. The embed now pins the video's folder first, every tool
inherits that descriptor and is handed the pinned path, so swapping the folder for a
link outside afterwards changes nothing outside. Runs the real tools.
"""

import asyncio
import inspect
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-embed-swap-test-"))
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

import app.main as main  # noqa: E402
from app.core.file_commit import pinned_entry  # noqa: E402
from app.core.path_policy import FORBIDDEN_MESSAGE  # noqa: E402

QUIET = ("-hide_banner", "-loglevel", "error", "-y")
VIDEO = ("-f", "lavfi", "-i", "testsrc=d=1:s=64x64", "-c:v", "mpeg4")
METADATA = {"title": "Pinned Title", "site": "Studio"}
TOOLS_PRESENT = all((shutil.which("ffmpeg"), shutil.which("ffprobe"), main._mkvpropedit_path(),
                     main._mkvextract_path(), main._atomicparsley_path()))


def swap_for_link(path: Path, target: Path) -> Path:
    """Set ``path`` aside and leave a symlink to ``target`` in its place; returns where it went."""
    aside = path.with_name(f"{path.name}.aside")
    path.rename(aside)
    path.symlink_to(target)
    return aside


def title_of(path: Path) -> str:
    return subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format_tags=title",
                           "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
                          capture_output=True, text=True, check=True).stdout.strip()


@unittest.skipUnless(TOOLS_PRESENT, "needs ffmpeg, ffprobe, mkvpropedit, mkvextract and AtomicParsley")
class EmbedSwapTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.media, self.outside, staging = root / "media", root / "outside", root / "staging"
        self.folder = self.media / "scenes"
        for folder in (self.folder, self.outside, staging):
            folder.mkdir(parents=True)
        for patcher in (mock.patch.object(main, "_AMM_NATIVE", False),
                        mock.patch.object(main, "ALLOWED_ROOTS", frozenset({self.media})),
                        mock.patch.object(main, "_EMBED_STAGING_DIR", staging)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def video(self, name: str) -> Path:
        """A one-second clip in the library, and a copy of the same name outside it."""
        path = self.folder / name
        subprocess.run(["ffmpeg", *QUIET, *VIDEO, str(path)], check=True)
        shutil.copy(path, self.outside / name)
        return path

    def embed_with_swap(self, path: Path, mode: str, trigger: str) -> Path:
        """Embed ``path`` with its folder swapped for a link outside as soon as the
        app's ``trigger`` runs, after the pin was taken. Returns where the folder went.
        In "smart" mode the remux fallback is switched off, so the in-place tool alone
        must succeed."""
        swaps = []
        real = getattr(main, trigger)

        def swap():
            if not swaps:
                swaps.append(swap_for_link(self.folder, self.outside))

        def swapped_then_called(*arguments, **options):
            swap()
            return real(*arguments, **options)

        async def swapped_then_awaited(*arguments, **options):
            swap()
            return await real(*arguments, **options)
        side_effect = swapped_then_awaited if inspect.iscoroutinefunction(real) else swapped_then_called

        async def no_remux():
            return False, "the remux fallback must not be needed"
        fallback = {} if mode == "embed" else {"remux": lambda *_arguments: no_remux()}
        outside_before = (self.outside / path.name).read_bytes()
        with mock.patch.object(main, trigger, side_effect=side_effect), \
                mock.patch.dict(main._EMBED_EXECUTORS, fallback):
            result = asyncio.run(main._embed_for_mode(path, METADATA, mode))
        self.assertEqual(result, (True, ""))
        self.assertEqual(len(swaps), 1, "the swap must have happened")
        self.assertEqual((self.outside / path.name).read_bytes(), outside_before, "nothing outside changed")
        return swaps[0]

    def test_a_remux_writes_back_into_the_folder_it_pinned(self):
        aside = self.embed_with_swap(self.video("clip.mp4"), "embed", "_read_stream_inventory")
        self.assertEqual(title_of(aside / "clip.mp4"), METADATA["title"])

    def test_mkvpropedit_edits_the_file_in_the_folder_it_pinned(self):
        mkv = self.video("clip.mkv")
        aside = self.embed_with_swap(mkv, "smart", "_read_mkv_tags")
        self.assertEqual(title_of(aside / "clip.mkv"), METADATA["title"])

    def test_atomicparsley_edits_the_file_in_the_folder_it_pinned(self):
        aside = self.embed_with_swap(self.video("clip.mp4"), "smart", "_atomicparsley_path")
        self.assertEqual(title_of(aside / "clip.mp4"), METADATA["title"])
        self.assertEqual(sorted(os.listdir(aside)), ["clip.mp4"], "its temporary file stayed there too")

    def test_a_folder_swapped_before_the_embed_is_refused(self):
        path = self.video("clip.mp4")
        outside_before = (self.outside / path.name).read_bytes()
        swap_for_link(self.folder, self.outside)
        self.assertEqual(asyncio.run(main._embed_for_mode(path, METADATA, "embed")), (False, FORBIDDEN_MESSAGE))
        self.assertEqual((self.outside / path.name).read_bytes(), outside_before)

    def test_every_probe_reaches_a_pinned_file(self):
        """The probes run ffprobe on the pinned path too, so each must hand it the descriptor."""
        tagged = self.folder / "tagged.mp4"
        subprocess.run(["ffmpeg", *QUIET, "-i", str(self.video("clip.mp4")), "-c", "copy",
                        "-metadata", "title=Old", str(tagged)], check=True)
        with pinned_entry(tagged, lambda _path: True) as reachable:
            self.assertTrue(str(reachable).startswith("/proc/self/fd/"), "the folder is pinned")
            self.assertGreater(main._probe_duration_seconds(reachable), 0)
            self.assertIsNotNone(main._read_stream_inventory(reachable))
            self.assertIsNone(main._container_write_problem(reachable))
            self.assertIn("title=", main._clear_global_tags_args(reachable))

    def test_messages_name_the_real_path_not_the_pin(self):
        path = self.video("clip.mp4")

        async def failed(reachable, *_arguments):
            return False, f"mkvpropedit: cannot open {reachable}"
        with mock.patch.object(main, "_embed_reachable", side_effect=failed):
            self.assertEqual(asyncio.run(main._embed_for_mode(path, METADATA, "embed")),
                             (False, f"mkvpropedit: cannot open {path}"))


if __name__ == "__main__":
    unittest.main()
