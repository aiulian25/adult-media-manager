"""Regression tests for embed staging ownership (audit finding F04).

    python -m unittest tests.test_staging_cleanup

Disposable directories only. Startup is exercised by importing app.main in a
subprocess, because that is where the cleanup runs.
"""

import fcntl
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parent.parent
PRINT_STAGING_DIR = "import app.main as m; print('STAGING=' + str(m._EMBED_STAGING_DIR))"


class Fixture(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.base = self.root / "shared"
        self.base.mkdir()
        self.data = self.root / "data"
        self.data.mkdir()

    def start_app(self, staging_setting=None):
        environment = {**os.environ, "DATA_DIR": str(self.data), "AMM_NATIVE": "1",
                       "AMM_UPDATE_CHECK": "0", "PYTHONPATH": str(REPOSITORY),
                       "PYTHONDONTWRITEBYTECODE": "1"}
        environment.pop("AMM_EMBED_STAGING", None)
        if staging_setting:
            environment["AMM_EMBED_STAGING"] = str(staging_setting)
        completed = subprocess.run([sys.executable, "-c", PRINT_STAGING_DIR],
                                   env=environment, capture_output=True, text=True,
                                   timeout=60)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.startup_output = completed.stdout
        line = next(row for row in completed.stdout.splitlines()
                    if row.startswith("STAGING="))
        return Path(line.removeprefix("STAGING="))


class StartupTest(Fixture):
    def test_foreign_files_in_the_configured_directory_survive(self):
        foreign = self.base / "family-photos.zip"
        foreign.write_bytes(b"irreplaceable")
        target = self.root / "elsewhere.txt"
        target.write_bytes(b"target")
        link = self.base / "link.txt"
        link.symlink_to(target)
        nested = self.base / "folder"
        nested.mkdir()
        (nested / "inner.txt").write_bytes(b"inner")

        staging = self.start_app(self.base)

        self.assertEqual(foreign.read_bytes(), b"irreplaceable")
        self.assertTrue(link.is_symlink())
        self.assertEqual(target.read_bytes(), b"target")
        self.assertEqual((nested / "inner.txt").read_bytes(), b"inner")
        self.assertTrue(staging.is_relative_to(self.base))
        self.assertNotEqual(staging, self.base)

    def test_foreign_file_in_the_default_directory_survives(self):
        default = self.data / "embed-tmp"
        default.mkdir()
        foreign = default / "note.txt"
        foreign.write_bytes(b"keep")
        staging = self.start_app()
        self.assertEqual(foreign.read_bytes(), b"keep")
        self.assertTrue(staging.is_relative_to(default))

    def test_legacy_leftover_is_listed_but_not_deleted(self):
        default = self.data / "embed-tmp"
        default.mkdir()
        leftover = default / "tmpab12cd34.mp4"
        leftover.write_bytes(b"x" * 2048)
        self.start_app()
        self.assertTrue(leftover.exists())
        self.assertIn("tmpab12cd34.mp4", self.startup_output)

    def test_unusable_setting_still_falls_back_to_the_default(self):
        for setting in ("relative/path", self.base / "file-not-dir"):
            with self.subTest(setting=str(setting)):
                (self.base / "file-not-dir").write_bytes(b"file")
                staging = self.start_app(setting)
                self.assertTrue(staging.is_relative_to(self.data / "embed-tmp"))
                self.assertEqual((self.base / "file-not-dir").read_bytes(), b"file")

    def test_restart_reclaims_the_previous_runs_work(self):
        first = self.start_app(self.base)
        work_file = first / "amm-work-abandoned.mp4"
        work_file.write_bytes(b"partial remux")
        second = self.start_app(self.base)
        self.assertNotEqual(first, second)
        self.assertFalse(work_file.exists())

    def test_real_embed_creates_only_marked_work_files(self):
        script = textwrap.dedent("""
            import asyncio, sys
            from pathlib import Path
            import app.main as m
            source = Path(sys.argv[1])
            seen = []
            async def ffmpeg(command, **_):
                seen.append(Path(command[-1]))
                Path(command[-1]).write_bytes(b"remuxed")
                return 0, ""
            m._run_ffmpeg_with_progress = ffmpeg
            m._read_stream_inventory = lambda path: {"streams": [], "chapters": []}
            result = asyncio.run(m._embed_metadata_staged(source, {"title": "x"}, ".mp4", 8))
            print("RESULT", result[0], seen[0].name, seen[0].parent == m._EMBED_STAGING_DIR,
                  seen[0].exists())
        """)
        source = self.root / "scene.mp4"
        source.write_bytes(b"original")
        environment = {**os.environ, "DATA_DIR": str(self.data), "AMM_NATIVE": "1",
                       "AMM_UPDATE_CHECK": "0", "PYTHONPATH": str(REPOSITORY),
                       "PYTHONDONTWRITEBYTECODE": "1", "AMM_EMBED_STAGING": str(self.base)}
        completed = subprocess.run([sys.executable, "-c", script, str(source)],
                                   env=environment, capture_output=True, text=True,
                                   timeout=60)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        fields = next(row for row in completed.stdout.splitlines()
                      if row.startswith("RESULT")).split()
        self.assertEqual(fields[1], "True")
        self.assertTrue(fields[2].startswith("amm-work-"))
        self.assertEqual(fields[3:], ["True", "False"])
        self.assertEqual(source.read_bytes(), b"remuxed")

    def test_staging_is_writable_and_reports_the_same_filesystem(self):
        staging = self.start_app(self.base)
        self.assertEqual(staging.stat().st_dev, self.base.stat().st_dev)


class OwnershipTest(Fixture):
    def setUp(self):
        super().setUp()
        from app.core import staging
        self.staging = staging

    def prepare(self, base=None):
        area = self.staging.prepare_staging(base or self.base)
        self.addCleanup(area.release)
        return area

    def abandoned_instance(self):
        """A previous run's work area, whose owner has died."""
        area = self.staging.prepare_staging(self.base)
        descriptor, name = tempfile.mkstemp(prefix=self.staging.WORK_FILE_PREFIX,
                                            suffix=".mp4", dir=area.work_dir)
        os.close(descriptor)
        area.release()
        return area.work_dir, Path(name)

    def test_abandoned_work_is_reclaimed(self):
        work_dir, work_file = self.abandoned_instance()
        self.prepare()
        self.assertFalse(work_file.exists())
        self.assertFalse(work_dir.exists())

    def test_active_instance_survives_another_start(self):
        first = self.prepare()
        descriptor, name = tempfile.mkstemp(prefix=self.staging.WORK_FILE_PREFIX,
                                            dir=first.work_dir)
        os.close(descriptor)
        second = self.prepare()
        self.assertNotEqual(first.work_dir, second.work_dir)
        self.assertTrue(Path(name).exists())

    def test_killed_process_is_reclaimed_while_a_live_one_is_not(self):
        script = textwrap.dedent(f"""
            import os, sys, tempfile
            from pathlib import Path
            sys.path.insert(0, {str(REPOSITORY)!r})
            from app.core import staging
            area = staging.prepare_staging(Path({str(self.base)!r}))
            tempfile.mkstemp(prefix=staging.WORK_FILE_PREFIX, dir=area.work_dir)
            print(area.work_dir, flush=True)
            sys.stdin.read()
        """)
        worker = subprocess.Popen([sys.executable, "-c", script], text=True,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(worker.wait)
        self.addCleanup(worker.stdin.close)
        worker_dir = Path(worker.stdout.readline().strip())
        worker.stdout.close()

        self.prepare()
        self.assertTrue(worker_dir.exists(), "a live process lost its work")

        worker.send_signal(signal.SIGKILL)
        worker.wait(timeout=10)
        time.sleep(0.05)
        self.prepare()
        self.assertFalse(worker_dir.exists(), "abandoned work was not reclaimed")

    def test_unmarked_files_inside_an_abandoned_instance_are_kept(self):
        work_dir, work_file = self.abandoned_instance()
        foreign = work_dir / "someone-elses.txt"
        foreign.write_bytes(b"keep")
        target = self.root / "target.txt"
        target.write_bytes(b"target")
        link = work_dir / (self.staging.WORK_FILE_PREFIX + "link")
        link.symlink_to(target)
        self.prepare()
        self.assertFalse(work_file.exists())
        self.assertEqual(foreign.read_bytes(), b"keep")
        self.assertTrue(link.is_symlink())
        self.assertEqual(target.read_bytes(), b"target")

    def test_symlinked_instance_is_not_followed(self):
        area = self.prepare()
        root = area.work_dir.parent
        victim = self.root / "victim"
        victim.mkdir()
        precious = victim / (self.staging.WORK_FILE_PREFIX + "precious")
        precious.write_bytes(b"keep")
        (victim / self.staging.LOCK_FILE_NAME).write_bytes(b"")
        (root / (self.staging.INSTANCE_DIR_PREFIX + "evil")).symlink_to(victim)
        self.prepare()
        self.assertEqual(precious.read_bytes(), b"keep")

    def test_symlinked_lock_is_not_followed(self):
        work_dir, _ = self.abandoned_instance()
        lock = work_dir / self.staging.LOCK_FILE_NAME
        lock.unlink()
        target = self.root / "lock-target"
        target.write_bytes(b"keep")
        lock.symlink_to(target)
        self.prepare()
        self.assertEqual(target.read_bytes(), b"keep")
        self.assertTrue(work_dir.exists())

    def test_instance_without_a_lock_is_left_alone(self):
        root = self.prepare().work_dir.parent
        unproven = root / (self.staging.INSTANCE_DIR_PREFIX + "unproven")
        unproven.mkdir()
        work = unproven / (self.staging.WORK_FILE_PREFIX + "x")
        work.write_bytes(b"x")
        self.prepare()
        self.assertTrue(work.exists())

    def test_foreign_entries_in_the_staging_root_are_left_alone(self):
        root = self.prepare().work_dir.parent
        foreign = root / "note.txt"
        foreign.write_bytes(b"keep")
        other = root / "other-dir"
        other.mkdir()
        self.prepare()
        self.assertEqual(foreign.read_bytes(), b"keep")
        self.assertTrue(other.is_dir())

    def test_foreign_directory_using_our_name_is_refused(self):
        taken = self.base / self.staging.STAGING_DIR_NAME
        taken.mkdir()
        (taken / "theirs.txt").write_bytes(b"keep")
        with self.assertRaises(OSError):
            self.staging.prepare_staging(self.base)
        self.assertEqual((taken / "theirs.txt").read_bytes(), b"keep")
        self.assertEqual(sorted(path.name for path in taken.iterdir()), ["theirs.txt"])

    def test_symlink_using_our_name_is_refused(self):
        victim = self.root / "victim"
        victim.mkdir()
        (self.base / self.staging.STAGING_DIR_NAME).symlink_to(victim)
        with self.assertRaises(OSError):
            self.staging.prepare_staging(self.base)
        self.assertEqual(list(victim.iterdir()), [])

    def test_unreadable_lock_contention_counts_as_active(self):
        work_dir, work_file = self.abandoned_instance()
        descriptor = os.open(work_dir / self.staging.LOCK_FILE_NAME, os.O_RDONLY)
        self.addCleanup(os.close, descriptor)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        self.prepare()
        self.assertTrue(work_file.exists())

    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_read_only_base_fails_without_changes(self):
        self.base.chmod(0o555)
        self.addCleanup(self.base.chmod, 0o755)
        with self.assertRaises(OSError):
            self.staging.prepare_staging(self.base)
        self.assertEqual(list(self.base.iterdir()), [])

    def test_undeletable_work_does_not_stop_startup(self):
        work_dir, work_file = self.abandoned_instance()
        real_unlink = os.unlink

        def refuse_work(path, *args, **kwargs):
            if Path(path) == work_file:
                raise PermissionError(13, "Permission denied")
            return real_unlink(path, *args, **kwargs)

        from unittest import mock
        with mock.patch("os.unlink", refuse_work):
            self.prepare()
        self.assertTrue(work_file.exists())


if __name__ == "__main__":
    unittest.main()
