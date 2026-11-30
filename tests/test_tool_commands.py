"""FFmpeg and ffprobe open media as local files only (A21).

    python -m unittest tests.test_tool_commands

A file that is really a playlist must not make FFmpeg fetch URLs. FFmpeg 8 refuses
that on its own; every command also passes a protocol allowlist so a change in
FFmpeg's defaults can't reopen it.
"""

import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from app.core.tools import LOCAL_INPUT_ONLY, ffprobe_path

ROOT = Path(__file__).resolve().parent.parent
SOURCES = [ROOT / "app" / "main.py", ROOT / "app" / "api" / "stashdb.py"]
# A segment named like real media, so only the allowlist stands between it and a fetch.
PLAYLIST = "#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXTINF:10.0,\nhttp://127.0.0.1:9/segment.ts\n#EXT-X-ENDLIST\n"
PROBE_TIMEOUT_SECONDS = 30


class CommandTest(unittest.TestCase):
    def test_every_command_carries_the_allowlist(self):
        for source in SOURCES:
            for number, line in enumerate(source.read_text().splitlines(), start=1):
                if not re.search(r"\b(ffmpeg|ffprobe)_path\(\),", line) or "shutil.which" in line:
                    continue
                with self.subTest(source=source.name, line=number):
                    self.assertIn("*LOCAL_INPUT_ONLY", line)

    @unittest.skipUnless(shutil.which(ffprobe_path()), "needs ffprobe")
    def test_a_forced_playlist_cannot_reach_the_network(self):
        with tempfile.TemporaryDirectory() as directory:
            playlist = Path(directory) / "Downloaded.Scene.m3u8"
            playlist.write_text(PLAYLIST)
            probe = subprocess.run([ffprobe_path(), *LOCAL_INPUT_ONLY, "-v", "error", "-f", "hls", str(playlist)],
                                   capture_output=True, text=True, timeout=PROBE_TIMEOUT_SECONDS)
        self.assertNotEqual(probe.returncode, 0)
        self.assertIn("not on whitelist", probe.stderr)


if __name__ == "__main__":
    unittest.main()
