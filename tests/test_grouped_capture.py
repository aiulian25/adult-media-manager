"""The sprite hash is the same however its frames are fetched, and OSHash is unchanged.

    python -m unittest tests.test_grouped_capture

AMM_PHASH_GROUPED takes the 25 screenshots with 5 FFmpeg runs instead of 25. That
is only worth having if every frame is the same bytes, so these tests decode real
clips made on the spot with FFmpeg and compare. They are skipped without FFmpeg.
"""

import asyncio
import shutil
import struct
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from app.api import stashdb
from app.core.tools import ffmpeg_path, ffprobe_path

HAS_FFMPEG = bool(shutil.which(ffmpeg_path()) and shutil.which(ffprobe_path()))
FRAMES = 25
RUNS_GROUPED = 5
# Each: lavfi source, encoder options. All encoders are FFmpeg's own, so any build has them.
CLIPS = {
    "plain.avi": ("testsrc2=size=640x360:rate=24:duration=10", ["-c:v", "mpeg4"]),
    "odd-height.mkv": ("testsrc2=size=642x361:rate=30000/1001:duration=7", ["-c:v", "mpeg4"]),
    "long-keyframes.mkv": ("testsrc2=size=320x240:rate=25:duration=30", ["-c:v", "mpeg4", "-g", "300"]),
    "tall.mp4": ("testsrc2=size=360x640:rate=24:duration=6", ["-c:v", "mpeg4"]),
}
# Kinds of video the report asks to be checked. Each is made only if this FFmpeg
# has the encoder; the frames are then compared, which settles the hash too.
SOURCE = ["-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=8"]
HARDER_CLIPS = {
    "h264.mp4": (SOURCE, ["-c:v", "libx264", "-g", "48", "-pix_fmt", "yuv420p"]),
    "h264-long-gop.mkv": (SOURCE, ["-c:v", "libx264", "-g", "600", "-bf", "3", "-pix_fmt", "yuv420p"]),
    "hevc-10bit-hdr.mkv": (SOURCE, ["-c:v", "libx265", "-pix_fmt", "yuv420p10le", "-x265-params", "log-level=error",
                                    "-color_primaries", "bt2020", "-color_trc", "smpte2084", "-colorspace", "bt2020nc"]),
    "vp9.webm": (SOURCE, ["-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8"]),
    "variable-frame-rate.mkv": (SOURCE, ["-vf", "select='lt(mod(n,7),4)'", "-fps_mode", "vfr", "-c:v", "mpeg4"]),
    "interlaced.mkv": (SOURCE, ["-vf", "tinterlace=interleave_top", "-flags", "+ildct+ilme", "-c:v", "mpeg4"]),
}
SLOW_FFMPEG = "#!/bin/sh\necho $$ > \"$AMM_TEST_PID_FILE\"\nexec sleep 60\n"
GIVE_UP_AFTER_SECONDS = 0.3
PROMPTLY_SECONDS = 5

OSHASH_CHUNK = 65536
OSHASH_SIZES = (1, 7, 8, 9, 15, 16, 4097, OSHASH_CHUNK - 1, OSHASH_CHUNK, OSHASH_CHUNK + 1, OSHASH_CHUNK + 7,
                OSHASH_CHUNK + 8, 2 * OSHASH_CHUNK - 1, 2 * OSHASH_CHUNK, 2 * OSHASH_CHUNK + 1, 200_003)


def reference_oshash(path: Path) -> str:
    """OSHash as it was computed before, one word at a time."""
    size = path.stat().st_size
    total = size
    with open(path, "rb") as stream:
        head = stream.read(min(OSHASH_CHUNK, size))
        for offset in range(0, len(head) - 7, 8):
            total += struct.unpack_from("<Q", head, offset)[0]
        if size > OSHASH_CHUNK:
            stream.seek(-OSHASH_CHUNK, 2)
            tail = stream.read(OSHASH_CHUNK)
            for offset in range(0, len(tail) - 7, 8):
                total += struct.unpack_from("<Q", tail, offset)[0]
    return format(total & 0xFFFFFFFFFFFFFFFF, "016x")


class OshashTest(unittest.TestCase):
    def test_the_hash_is_what_it_always_was_at_every_boundary(self):
        with tempfile.TemporaryDirectory() as directory:
            for size in OSHASH_SIZES:
                path = Path(directory) / f"{size}.bin"
                path.write_bytes(bytes((index * 31 + size) % 256 for index in range(size)))
                with self.subTest(size=size):
                    self.assertEqual(stashdb.compute_oshash(path), reference_oshash(path))

    def test_an_empty_or_missing_file_has_none(self):
        with tempfile.TemporaryDirectory() as directory:
            empty = Path(directory) / "empty.bin"
            empty.write_bytes(b"")
            self.assertIsNone(stashdb.compute_oshash(empty))
            self.assertIsNone(stashdb.compute_oshash(Path(directory) / "missing.bin"))


@unittest.skipUnless(HAS_FFMPEG, "FFmpeg is not installed")
class GroupedCaptureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        cls.root = Path(cls.directory.name)
        for name, (source, encoder) in CLIPS.items():
            cls.make(name, ["-f", "lavfi", "-i", source], encoder)
        cls.make("two-video-streams.mkv",
                 ["-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=8",
                  "-f", "lavfi", "-i", "smptebars=size=320x240:rate=24:duration=8"],
                 ["-map", "0:v", "-map", "1:v", "-c:v", "mpeg4"])
        damaged = cls.root / "damaged.avi"
        whole = (cls.root / "plain.avi").read_bytes()
        damaged.write_bytes(whole[:len(whole) // 3])
        cls.harder = [name for name, (inputs, encoder) in HARDER_CLIPS.items() if cls.try_to_make(name, inputs, encoder)]
        rotated = cls.root / "rotated.mp4"
        turned = subprocess.run([ffmpeg_path(), "-v", "error", "-display_rotation:v:0", "90", "-i",
                                 str(cls.root / "plain.avi"), "-c", "copy", "-y", str(rotated)], capture_output=True)
        if turned.returncode == 0:
            cls.harder.append("rotated.mp4")

    @classmethod
    def try_to_make(cls, name, inputs, encoder):
        """Make a clip that needs an encoder not every FFmpeg has; False when this one lacks it."""
        made = subprocess.run([ffmpeg_path(), "-v", "error", *inputs, *encoder, "-y", str(cls.root / name)],
                              capture_output=True)
        return made.returncode == 0

    @classmethod
    def make(cls, name, inputs, encoder):
        subprocess.run([ffmpeg_path(), "-v", "error", *inputs, *encoder, "-y", str(cls.root / name)],
                       check=True, capture_output=True)

    def hashes(self, name):
        """(one run per frame, grouped, grouped on the match path) for one clip."""
        path = self.root / name
        with mock.patch.object(stashdb, "_PHASH_GROUPED", False):
            one_by_one = stashdb.compute_videophash_sync(path)
        with mock.patch.object(stashdb, "_PHASH_GROUPED", True):
            grouped = stashdb.compute_videophash_sync(path)
            grouped_async = asyncio.run(stashdb.compute_videophash(path))
        return one_by_one, grouped, grouped_async

    def test_every_frame_is_the_same_bytes(self):
        for name in CLIPS:
            path = self.root / name
            seeks = stashdb._videophash_timestamps(float(subprocess.run(
                [ffprobe_path(), "-v", "quiet", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                capture_output=True, text=True).stdout))
            with self.subTest(clip=name):
                one_by_one = stashdb._sprite_frames_sync(path, seeks)
                grouped = stashdb._sprite_frames_grouped_sync(path, seeks)
                on_match_path = asyncio.run(stashdb._sprite_frames_grouped(path, seeks))
                self.assertEqual(len(grouped), FRAMES)
                self.assertEqual(len(set(one_by_one)), FRAMES, "the clip gives 25 different frames to tell apart")
                # Compared as a whole: a failing assertEqual would try to print megabytes.
                self.assertEqual([index for index in range(FRAMES) if grouped[index] != one_by_one[index]], [])
                self.assertEqual([index for index in range(FRAMES) if on_match_path[index] != one_by_one[index]], [])

    def test_the_hash_is_the_same_either_way(self):
        for name in CLIPS:
            with self.subTest(clip=name):
                one_by_one, grouped, grouped_async = self.hashes(name)
                self.assertRegex(one_by_one, r"^[0-9a-f]{1,16}$")
                self.assertEqual((grouped, grouped_async), (one_by_one, one_by_one))

    def test_grouping_starts_ffmpeg_five_times_not_twenty_five(self):
        path = self.root / "plain.avi"
        real_run = subprocess.run
        for grouped, expected in ((True, RUNS_GROUPED), (False, FRAMES)):
            started = []

            def counted(command, **options):
                started.append(command[0])
                return real_run(command, **options)

            with mock.patch.object(stashdb, "_PHASH_GROUPED", grouped), \
                    mock.patch.object(stashdb.subprocess, "run", counted):
                stashdb.compute_videophash_sync(path)
            with self.subTest(grouped=grouped):
                self.assertEqual(started.count(ffmpeg_path()), expected)

    def test_every_input_of_a_grouped_run_is_kept_to_local_files(self):
        command = stashdb._grouped_frames_cmd(Path("/in/clip.mp4"), [1.0, 2.0, 3.0],
                                              [Path(f"/out/{index}.rgb") for index in range(3)])
        allowlist = list(stashdb.LOCAL_INPUT_ONLY)
        inputs = [index for index, word in enumerate(command) if word == "-i"]
        self.assertEqual(len(inputs), 3)
        for position, at in enumerate(inputs):
            since_last_input = command[(inputs[position - 1] + 1 if position else 0):at]
            with self.subTest(input=position):
                self.assertTrue(any(since_last_input[start:start + len(allowlist)] == allowlist
                                    for start in range(len(since_last_input))))

    def probes_and_hash(self, path, duration, grouped=False):
        real_run = subprocess.run
        probes = []

        def counted(command, **options):
            if command[0] == ffprobe_path():
                probes.append(command)
            return real_run(command, **options)

        with mock.patch.object(stashdb, "_PHASH_GROUPED", grouped), mock.patch.object(stashdb.subprocess, "run", counted):
            made = stashdb.compute_videophash_sync(path, duration)
        return len(probes), made

    def probed_duration(self, path):
        return float(subprocess.run([ffprobe_path(), "-v", "error", "-show_entries", "format=duration",
                                     "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
                                    capture_output=True, text=True).stdout)

    def test_a_known_duration_saves_the_probe_and_gives_the_same_hash(self):
        for name in CLIPS:
            path = self.root / name
            with self.subTest(clip=name):
                probes, expected = self.probes_and_hash(path, None)
                self.assertEqual(probes, 1)
                probes, with_duration = self.probes_and_hash(path, self.probed_duration(path))
                self.assertEqual((probes, with_duration), (0, expected))
                on_match_path = asyncio.run(stashdb.compute_videophash(path, self.probed_duration(path)))
                self.assertEqual(on_match_path, expected)

    def test_a_duration_that_is_not_one_is_probed_instead(self):
        path = self.root / "plain.avi"
        _probes, expected = self.probes_and_hash(path, None)
        for not_a_duration in (0, -5.0, None):
            with self.subTest(duration=not_a_duration):
                self.assertEqual(self.probes_and_hash(path, not_a_duration), (1, expected))

    def test_grouped_capture_still_probes_because_it_needs_the_stream_count(self):
        path = self.root / "plain.avi"
        _probes, expected = self.probes_and_hash(path, None)
        self.assertEqual(self.probes_and_hash(path, self.probed_duration(path), grouped=True), (1, expected))

    def test_it_is_off_unless_asked_for(self):
        self.assertFalse(stashdb._PHASH_GROUPED)
        with mock.patch.object(stashdb, "_sprite_frames_grouped_sync") as grouped:
            stashdb.compute_videophash_sync(self.root / "plain.avi")
        grouped.assert_not_called()

    def test_a_file_with_two_video_streams_is_never_grouped(self):
        path = self.root / "two-video-streams.mkv"
        with mock.patch.object(stashdb, "_PHASH_GROUPED", False):
            expected = stashdb.compute_videophash_sync(path)
        with mock.patch.object(stashdb, "_PHASH_GROUPED", True), \
                mock.patch.object(stashdb, "_sprite_frames_grouped_sync") as grouped:
            self.assertEqual(stashdb.compute_videophash_sync(path), expected)
        grouped.assert_not_called()

    def test_a_grouped_run_that_fails_falls_back_to_one_run_per_frame(self):
        path = self.root / "plain.avi"
        expected, _grouped, _async = self.hashes("plain.avi")
        for failure in (None, [b"too short"] * FRAMES, [b""] * FRAMES):
            with self.subTest(failure=str(failure)[:20]), mock.patch.object(stashdb, "_PHASH_GROUPED", True), \
                    mock.patch.object(stashdb, "_sprite_frames_grouped_sync", return_value=failure):
                self.assertEqual(stashdb.compute_videophash_sync(path), expected)

        async def fails(*_arguments):
            return None

        with mock.patch.object(stashdb, "_PHASH_GROUPED", True), \
                mock.patch.object(stashdb, "_sprite_frames_grouped", fails):
            self.assertEqual(asyncio.run(stashdb.compute_videophash(path)), expected)

    def test_a_damaged_clip_gets_the_same_answer_either_way(self):
        one_by_one, grouped, grouped_async = self.hashes("damaged.avi")
        self.assertEqual((grouped, grouped_async), (one_by_one, one_by_one))

    def seeks_for(self, path):
        return stashdb._videophash_timestamps(float(subprocess.run(
            [ffprobe_path(), "-v", "error", "-show_entries", "format=duration", "-of",
             "default=noprint_wrappers=1:nokey=1", str(path)], capture_output=True, text=True).stdout))

    def test_harder_kinds_of_video_give_the_same_frames(self):
        self.assertTrue(self.harder, "this FFmpeg could make none of the harder clips")
        for name in self.harder:
            path = self.root / name
            seeks = self.seeks_for(path)
            with self.subTest(clip=name):
                one_by_one = stashdb._sprite_frames_sync(path, seeks)
                grouped = stashdb._sprite_frames_grouped_sync(path, seeks)
                self.assertIsNotNone(one_by_one)
                self.assertEqual(len(grouped), FRAMES)
                self.assertEqual([index for index in range(FRAMES) if grouped[index] != one_by_one[index]], [])

    def test_a_rotated_video_is_turned_the_same_way_in_both(self):
        if "rotated.mp4" not in self.harder:
            self.skipTest("this FFmpeg cannot set a display rotation")
        frames = stashdb._sprite_frames_grouped_sync(self.root / "rotated.mp4", self.seeks_for(self.root / "rotated.mp4"))
        upright = stashdb._sprite_frames_grouped_sync(self.root / "plain.avi", self.seeks_for(self.root / "plain.avi"))
        self.assertGreater(len(frames[0]), len(upright[0]), "the turned frame is taller at the same width")

    def test_one_run_opens_the_file_five_times_and_no_more(self):
        seeks = stashdb._videophash_timestamps(100.0)
        groups = stashdb._seek_groups(seeks)
        self.assertEqual([len(group) for group in groups], [RUNS_GROUPED] * RUNS_GROUPED)
        command = stashdb._grouped_frames_cmd(Path("/in/clip.mp4"), groups[0],
                                              stashdb._frame_files("/tmp/x", 0, len(groups[0])))
        self.assertEqual(command.count("-i"), stashdb._GROUPED_SEEKS)

    def slow_ffmpeg(self):
        """A stand-in FFmpeg that never finishes, and where it writes its process id."""
        script = self.root / "slow-ffmpeg.sh"
        script.write_text(SLOW_FFMPEG)
        script.chmod(0o755)
        pid_file = self.root / f"slow-ffmpeg-{self._testMethodName}.pid"
        pid_file.unlink(missing_ok=True)   # never one left by another test
        return str(script), pid_file

    @staticmethod
    def has_started(pid_file):
        """The stand-in has written its process id, all of it: the file appears a moment before."""
        return pid_file.exists() and pid_file.read_text().endswith("\n")

    def assert_stopped(self, pid_file):
        deadline = time.monotonic() + PROMPTLY_SECONDS
        while not self.has_started(pid_file) and time.monotonic() < deadline:
            time.sleep(0.02)
        pid = int(pid_file.read_text())
        deadline = time.monotonic() + PROMPTLY_SECONDS
        while self.is_running(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(self.is_running(pid), "the FFmpeg run was left behind")

    @staticmethod
    def is_running(pid):
        """Whether the process is still doing anything; one that was killed and only
        awaits collection by its parent is not."""
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except (OSError, IndexError):
            return False
        return state != "Z"

    def test_a_grouped_run_that_takes_too_long_is_stopped_and_not_tried_again_frame_by_frame(self):
        script, pid_file = self.slow_ffmpeg()
        path = self.root / "plain.avi"
        for on_match_path in (False, True):
            pid_file.unlink(missing_ok=True)
            with self.subTest(match_path=on_match_path), \
                    mock.patch.dict("os.environ", {"AMM_TEST_PID_FILE": str(pid_file)}), \
                    mock.patch.object(stashdb, "_PHASH_GROUPED", True), \
                    mock.patch.object(stashdb, "_GROUPED_TIMEOUT_SECONDS", GIVE_UP_AFTER_SECONDS), \
                    mock.patch.object(stashdb, "ffmpeg_path", lambda: script), \
                    mock.patch.object(stashdb, "_sprite_frames_sync") as one_by_one, \
                    mock.patch.object(stashdb, "_sprite_frames") as one_by_one_async:
                started = time.monotonic()
                made = (asyncio.run(stashdb.compute_videophash(path)) if on_match_path
                        else stashdb.compute_videophash_sync(path))
                self.assertIsNone(made)
                self.assertLess(time.monotonic() - started, PROMPTLY_SECONDS)
                one_by_one.assert_not_called()
                one_by_one_async.assert_not_called()
                self.assert_stopped(pid_file)

    def test_a_caller_that_gives_up_stops_the_run_and_leaves_nothing_behind(self):
        script, pid_file = self.slow_ffmpeg()
        folders = []
        real = tempfile.TemporaryDirectory

        def remembered(*arguments, **options):
            folder = real(*arguments, **options)
            folders.append(Path(folder.name))
            return folder

        async def give_up():
            decoding = asyncio.create_task(stashdb.compute_videophash(self.root / "plain.avi"))
            while not self.has_started(pid_file):
                await asyncio.sleep(0.02)
            started = time.monotonic()
            decoding.cancel()
            await asyncio.gather(decoding, return_exceptions=True)
            return time.monotonic() - started

        with mock.patch.dict("os.environ", {"AMM_TEST_PID_FILE": str(pid_file)}), \
                mock.patch.object(stashdb, "_PHASH_GROUPED", True), \
                mock.patch.object(stashdb, "ffmpeg_path", lambda: script), \
                mock.patch.object(stashdb.tempfile, "TemporaryDirectory", remembered):
            waited = asyncio.run(give_up())
        self.assertLess(waited, PROMPTLY_SECONDS)
        self.assert_stopped(pid_file)
        self.assertEqual([folder.exists() for folder in folders], [False])

    def test_grouped_frames_leave_no_files_behind(self):
        made = []
        real = tempfile.TemporaryDirectory

        def remembered(*arguments, **options):
            folder = real(*arguments, **options)
            made.append(Path(folder.name))
            return folder

        with mock.patch.object(stashdb, "_PHASH_GROUPED", True), \
                mock.patch.object(stashdb.tempfile, "TemporaryDirectory", remembered):
            stashdb.compute_videophash_sync(self.root / "plain.avi")
        self.assertEqual(len(made), 1)
        self.assertFalse(made[0].exists())


if __name__ == "__main__":
    unittest.main()
