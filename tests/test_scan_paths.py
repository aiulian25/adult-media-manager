"""A comma in a file or folder name doesn't split the scan path (A08).

    python -m unittest tests.test_scan_paths

Picked paths travel joined by commas. Each is absolute, so only a comma right before
a "/" separates two; anything that exists as written is one path.
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-scan-paths-test-"))
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

from pydantic import ValidationError  # noqa: E402

import app.main as main  # noqa: E402


class ScanPathTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        patcher = mock.patch.object(main, "_AMM_NATIVE", True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def video(self, relative):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        return path

    def scanned(self, value="", picked=()):
        paths, error = main._resolve_scan_paths_req(main.ScanRequest(path=value, paths=list(picked)))
        self.assertIsNone(error)
        return sorted(path.name for path in paths if path.is_file())

    def test_a_folder_and_a_file_with_commas(self):
        video = self.video("Ann, Bea - Studio/Ann, Bea - Scene.mp4")
        self.assertEqual(self.scanned(str(video.parent)), [video.name])
        self.assertEqual(self.scanned(str(video)), [video.name])

    def test_several_picked_paths_still_split(self):
        first, second = self.video("a/One.mp4"), self.video("b/Ann, Bea.mp4")
        self.assertEqual(self.scanned(f"{first},{second}"), ["Ann, Bea.mp4", "One.mp4"])
        self.assertEqual(self.scanned(f"{first.parent}, {second.parent}"), ["Ann, Bea.mp4", "One.mp4"])

    def test_picked_paths_sent_as_a_list_are_used_exactly(self):
        """A08: a folder named "x," would split a joined string; a list carries it whole."""
        first, second = self.video("x,/One.mp4"), self.video("Ann, Bea.mp4")
        self.assertEqual(self.scanned(picked=[str(first), str(second)]), ["Ann, Bea.mp4", "One.mp4"])
        self.assertEqual(self.scanned(picked=[str(first.parent)]), ["One.mp4"])

    def test_a_request_needs_some_path(self):
        with self.assertRaises(ValidationError):
            main.ScanRequest()

    def test_a_missing_comma_path_never_scans_a_different_folder(self):
        self.video("Ann/other.mp4")
        with self.assertRaises(ValidationError):
            main.ScanRequest(path=str(self.root / "Ann, Bea"))


if __name__ == "__main__":
    unittest.main()
