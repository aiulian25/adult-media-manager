"""Regression tests for safe file commits (audit finding F03).

    python -m unittest tests.test_file_commit

Disposable temporary files only. FFmpeg is stubbed except in the one test that
runs a real remux, which skips when no ffmpeg is on PATH.
"""

import asyncio
import errno
import os
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-commit-test-"))
os.environ.setdefault("AMM_NATIVE", "1")
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

import app.main as main  # noqa: E402
from app.core.renamer import RenameAction, execute_rename  # noqa: E402

ORIGINAL = b"original-bytes" * 1024
REMUXED = b"remuxed-output" * 2048
GROUP_READABLE = 0o664


def partial_copy_then_fail(error_number):
    def copy(source, destination, **_):
        Path(destination).write_bytes(b"partial")
        raise OSError(error_number, os.strerror(error_number))
    return copy


class Fixture(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.media = self.root / "media"
        self.media.mkdir()
        self.staging = self.root / "staging"
        self.staging.mkdir()
        self.source = self.media / "scene.mp4"
        self.source.write_bytes(ORIGINAL)
        self.source.chmod(GROUP_READABLE)

    def media_names(self) -> list[str]:
        return sorted(path.name for path in self.media.iterdir())


class EmbedCommitTest(Fixture):
    def setUp(self):
        super().setUp()
        for patcher in (
            mock.patch.object(main, "_EMBED_STAGING_DIR", self.staging),
            mock.patch.object(main, "_run_ffmpeg_with_progress", self.fake_ffmpeg),
            mock.patch.object(main, "_read_stream_inventory",
                              return_value={"streams": [], "chapters": []}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def fake_ffmpeg(self, command, **_):
        Path(command[-1]).write_bytes(REMUXED)
        return 0, ""

    def embed(self):
        return asyncio.run(main._embed_metadata_staged(
            self.source, {"title": "x"}, ".mp4", len(ORIGINAL)))

    def assert_original_preserved(self):
        self.assertEqual(self.source.read_bytes(), ORIGINAL)
        self.assertEqual(self.media_names(), ["scene.mp4"])
        self.assertEqual(list(self.staging.iterdir()), [])

    def test_success_replaces_data_and_keeps_permissions(self):
        for mode in (GROUP_READABLE, 0o640, 0o600):
            with self.subTest(mode=oct(mode)):
                self.source.write_bytes(ORIGINAL)
                self.source.chmod(mode)
                self.assertEqual(self.embed(), (True, ""))
                self.assertEqual(self.source.read_bytes(), REMUXED)
                self.assertEqual(stat.S_IMODE(self.source.stat().st_mode), mode)
                self.assertEqual(self.media_names(), ["scene.mp4"])

    def test_success_records_a_new_modification_time(self):
        old = time.time() - 100000
        os.utime(self.source, (old, old))
        self.embed()
        self.assertGreater(self.source.stat().st_mtime, old + 1000)

    def test_copy_failure_preserves_original(self):
        for error_number in (errno.ENOSPC, errno.EACCES, errno.EIO):
            with self.subTest(error=errno.errorcode[error_number]):
                with mock.patch("shutil.copyfile",
                                partial_copy_then_fail(error_number)):
                    ok, message = self.embed()
                self.assertFalse(ok)
                self.assertIn("unchanged", message)
                self.assert_original_preserved()

    def test_refused_sibling_temp_preserves_original(self):
        real_mkstemp = tempfile.mkstemp

        def refuse_in_media(*args, **kwargs):
            if Path(kwargs.get("dir", "")) == self.media:
                raise PermissionError(errno.EACCES, "Permission denied")
            return real_mkstemp(*args, **kwargs)

        with mock.patch("tempfile.mkstemp", refuse_in_media):
            ok, _ = self.embed()
        self.assertFalse(ok)
        self.assert_original_preserved()

    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_real_read_only_directory_preserves_original(self):
        self.media.chmod(0o555)
        self.addCleanup(self.media.chmod, 0o755)
        ok, message = self.embed()
        self.assertFalse(ok)
        self.assertIn("unchanged", message)
        self.assert_original_preserved()

    def test_failed_replace_preserves_original(self):
        with mock.patch("os.replace",
                        side_effect=OSError(errno.EIO, "I/O error")):
            ok, _ = self.embed()
        self.assertFalse(ok)
        self.assert_original_preserved()

    def test_short_copy_is_not_committed(self):
        def short_copy(source, destination, **_):
            Path(destination).write_bytes(b"short")
            return destination

        with mock.patch("shutil.copyfile", short_copy):
            ok, _ = self.embed()
        self.assertFalse(ok)
        self.assert_original_preserved()

    def test_failed_flush_is_not_committed(self):
        with mock.patch("os.fsync", side_effect=OSError(errno.EIO, "I/O error")):
            ok, _ = self.embed()
        self.assertFalse(ok)
        self.assert_original_preserved()

    def test_flush_unsupported_by_filesystem_still_commits(self):
        with mock.patch("os.fsync", side_effect=OSError(errno.EINVAL, "Invalid")):
            self.assertEqual(self.embed(), (True, ""))
        self.assertEqual(self.source.read_bytes(), REMUXED)

    def test_metadata_failure_keeps_result_and_does_not_copy_twice(self):
        denied = OSError(errno.EPERM, "Operation not permitted")
        real_copyfile = shutil.copyfile
        copies = []

        def counting_copy(source, destination, **kwargs):
            copies.append(destination)
            return real_copyfile(source, destination, **kwargs)

        with mock.patch("shutil.copyfile", counting_copy), \
                mock.patch("shutil.copystat", side_effect=denied), \
                mock.patch("os.chmod", side_effect=denied), \
                mock.patch("os.chown", side_effect=denied):
            self.assertEqual(self.embed(), (True, ""))
        self.assertEqual(len(copies), 1)
        self.assertEqual(self.source.read_bytes(), REMUXED)

    def test_original_changed_during_remux_is_not_overwritten(self):
        newer = b"edited by someone else while remuxing"

        async def ffmpeg_then_edit(command, **_):
            Path(command[-1]).write_bytes(REMUXED)
            self.source.write_bytes(newer)
            return 0, ""

        with mock.patch.object(main, "_run_ffmpeg_with_progress", ffmpeg_then_edit):
            ok, _ = self.embed()
        self.assertFalse(ok)
        self.assertEqual(self.source.read_bytes(), newer)
        self.assertEqual(self.media_names(), ["scene.mp4"])

    def test_ffmpeg_failure_keeps_existing_message(self):
        async def failing(command, **_):
            return 1, "ffmpeg said no"

        with mock.patch.object(main, "_run_ffmpeg_with_progress", failing):
            self.assertEqual(self.embed(), (False, "ffmpeg said no"))
        self.assert_original_preserved()

    def test_cancellation_during_copy_cleans_up(self):
        async def scenario():
            started = asyncio.Event()
            loop = asyncio.get_running_loop()
            release = asyncio.Event()

            def slow_copy(source, destination, **_):
                Path(destination).write_bytes(b"partial")
                loop.call_soon_threadsafe(started.set)
                asyncio.run_coroutine_threadsafe(release.wait(), loop).result(5)
                return destination

            with mock.patch("shutil.copyfile", slow_copy):
                task = asyncio.create_task(main._embed_metadata_staged(
                    self.source, {"title": "x"}, ".mp4", len(ORIGINAL)))
                await started.wait()
                task.cancel()
                await asyncio.sleep(0)
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task

        asyncio.run(scenario())
        self.assert_original_preserved()

    @unittest.skipUnless(shutil.which("ffmpeg"), "no ffmpeg on PATH")
    def test_real_remux_keeps_permissions(self):
        mock.patch.stopall()
        patcher = mock.patch.object(main, "_EMBED_STAGING_DIR", self.staging)
        patcher.start()
        self.addCleanup(patcher.stop)
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
             "-i", "color=c=black:s=64x64:d=1", "-c:v", "mpeg4", str(self.source)],
            check=True)
        self.source.chmod(GROUP_READABLE)
        ok, message = asyncio.run(main.embed_metadata(
            self.source, {"title": "Fixture title"}))
        self.assertTrue(ok, message)
        self.assertEqual(stat.S_IMODE(self.source.stat().st_mode), GROUP_READABLE)
        self.assertEqual(self.media_names(), ["scene.mp4"])


class RenameCommitTest(Fixture):
    def setUp(self):
        super().setUp()
        self.target = self.media / "sub" / "renamed.mp4"

    def run_action(self, action):
        return execute_rename(self.source, self.target, action)

    def target_directory_names(self) -> list[str]:
        if not self.target.parent.exists():
            return []
        return sorted(path.name for path in self.target.parent.iterdir())

    def test_copy_success_keeps_bytes_mode_and_time(self):
        self.source.chmod(0o640)
        old = time.time() - 100000
        os.utime(self.source, (old, old))
        result = self.run_action(RenameAction.COPY)
        self.assertTrue(result.success, result.error)
        self.assertEqual(self.target.read_bytes(), ORIGINAL)
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o640)
        self.assertAlmostEqual(self.target.stat().st_mtime, old, delta=2)
        self.assertEqual(self.target_directory_names(), ["renamed.mp4"])
        self.assertEqual(self.source.read_bytes(), ORIGINAL)

    def test_copy_failure_leaves_no_partial_target(self):
        with mock.patch("shutil.copyfile", partial_copy_then_fail(errno.ENOSPC)):
            result = self.run_action(RenameAction.COPY)
        self.assertFalse(result.success)
        self.assertEqual(self.target_directory_names(), [])
        self.assertEqual(self.source.read_bytes(), ORIGINAL)

    def test_data_failure_is_not_retried(self):
        calls = []

        def failing(source, destination, **_):
            calls.append(destination)
            raise OSError(errno.ENOSPC, "No space left")

        with mock.patch("shutil.copyfile", failing):
            self.assertFalse(self.run_action(RenameAction.COPY).success)
        self.assertEqual(len(calls), 1)

    def test_metadata_failure_does_not_copy_twice(self):
        real_copyfile = shutil.copyfile
        copies = []

        def counting_copy(source, destination, **kwargs):
            copies.append(destination)
            return real_copyfile(source, destination, **kwargs)

        denied = OSError(errno.EPERM, "Operation not permitted")
        with mock.patch("shutil.copyfile", counting_copy), \
                mock.patch("shutil.copystat", side_effect=denied), \
                mock.patch("os.chmod", side_effect=denied):
            result = self.run_action(RenameAction.COPY)
        self.assertTrue(result.success, result.error)
        self.assertEqual(len(copies), 1)
        self.assertEqual(self.target.read_bytes(), ORIGINAL)

    def test_target_appearing_during_copy_is_not_overwritten(self):
        real_copyfile = shutil.copyfile
        foreign = b"appeared while copying"

        def copy_then_collide(source, destination, **kwargs):
            real_copyfile(source, destination, **kwargs)
            self.target.write_bytes(foreign)
            return destination

        with mock.patch("shutil.copyfile", copy_then_collide):
            result = self.run_action(RenameAction.COPY)
        self.assertFalse(result.success)
        self.assertEqual(self.target.read_bytes(), foreign)
        self.assertEqual(self.target_directory_names(), ["renamed.mp4"])

    def test_copy_commits_where_hardlinks_are_unsupported(self):
        with mock.patch("os.link", side_effect=OSError(errno.EPERM, "Not permitted")):
            result = self.run_action(RenameAction.COPY)
        self.assertTrue(result.success, result.error)
        self.assertEqual(self.target.read_bytes(), ORIGINAL)
        self.assertEqual(self.target_directory_names(), ["renamed.mp4"])

    def test_existing_target_keeps_its_error(self):
        self.target.parent.mkdir()
        self.target.write_bytes(b"existing")
        result = self.run_action(RenameAction.COPY)
        self.assertIn("already exists", result.error)
        self.assertEqual(self.target.read_bytes(), b"existing")

    def test_cross_device_move_succeeds(self):
        cross_device = OSError(errno.EXDEV, "Invalid cross-device link")
        with mock.patch("app.core.renamer.commit_without_overwrite", side_effect=cross_device):
            result = self.run_action(RenameAction.MOVE)
        self.assertTrue(result.success, result.error)
        self.assertEqual(self.target.read_bytes(), ORIGINAL)
        self.assertFalse(self.source.exists())

    def test_other_rename_errors_do_not_trigger_a_copy(self):
        denied = OSError(errno.EACCES, "Permission denied")
        with mock.patch("app.core.renamer.commit_without_overwrite", side_effect=denied), \
                mock.patch("shutil.copyfile") as copy:
            result = self.run_action(RenameAction.MOVE)
        self.assertFalse(result.success)
        copy.assert_not_called()
        self.assertEqual(self.source.read_bytes(), ORIGINAL)
        self.assertEqual(self.target_directory_names(), [])

    def test_cross_device_copy_failure_keeps_source(self):
        cross_device = OSError(errno.EXDEV, "Invalid cross-device link")
        with mock.patch("app.core.renamer.commit_without_overwrite", side_effect=cross_device), \
                mock.patch("shutil.copyfile", partial_copy_then_fail(errno.ENOSPC)):
            result = self.run_action(RenameAction.MOVE)
        self.assertFalse(result.success)
        self.assertEqual(self.source.read_bytes(), ORIGINAL)
        self.assertEqual(self.target_directory_names(), [])

    def test_undeletable_source_rolls_back_the_new_copy(self):
        cross_device = OSError(errno.EXDEV, "Invalid cross-device link")
        real_unlink = Path.unlink

        def refuse_source(path, *args, **kwargs):
            if path == self.source:
                raise PermissionError(errno.EACCES, "Permission denied")
            return real_unlink(path, *args, **kwargs)

        with mock.patch("app.core.renamer.commit_without_overwrite", side_effect=cross_device), \
                mock.patch.object(Path, "unlink", refuse_source):
            result = self.run_action(RenameAction.MOVE)
        self.assertFalse(result.success)
        self.assertEqual(self.source.read_bytes(), ORIGINAL)
        self.assertEqual(self.target_directory_names(), [])

    def test_undeletable_source_rolls_back_the_new_link(self):
        """A07: a same-filesystem move links first, so a refused unlink undoes the link."""
        real_unlink = Path.unlink

        def refuse_source(path, *args, **kwargs):
            if path == self.source:
                raise PermissionError(errno.EACCES, "Permission denied")
            return real_unlink(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", refuse_source):
            result = self.run_action(RenameAction.MOVE)
        self.assertFalse(result.success)
        self.assertEqual(self.source.read_bytes(), ORIGINAL)
        self.assertEqual(os.stat(self.source).st_nlink, 1)
        self.assertEqual(self.target_directory_names(), [])

    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_real_read_only_source_folder_moves_nothing(self):
        self.target = self.root / "library" / "renamed.mp4"
        self.source.parent.chmod(0o555)
        self.addCleanup(self.source.parent.chmod, 0o755)
        result = self.run_action(RenameAction.MOVE)
        self.assertFalse(result.success)
        self.assertEqual(self.target_directory_names(), [])

    @unittest.skipUnless(
        os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK)
        and os.stat("/dev/shm").st_dev != os.stat(tempfile.gettempdir()).st_dev,
        "no second writable filesystem")
    def test_real_cross_filesystem_move(self):
        self.source.chmod(0o640)
        with tempfile.TemporaryDirectory(dir="/dev/shm") as other:
            self.target = Path(other) / "sub" / "renamed.mp4"
            result = self.run_action(RenameAction.MOVE)
            self.assertTrue(result.success, result.error)
            self.assertEqual(self.target.read_bytes(), ORIGINAL)
            self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o640)
            self.assertFalse(self.source.exists())


if __name__ == "__main__":
    unittest.main()
