"""F08: one protocol for every change to media files.

Crash tests really kill a process at each boundary and read the result from a new
one. Everything runs on temporary files; the embed is stubbed unless it says so.
"""

import asyncio
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-operations-test-"))
os.environ.setdefault("AMM_NATIVE", "1")
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

import app.main as m  # noqa: E402
from app.core import file_commit  # noqa: E402
from app.core.operations import AdjustableGate, PathClaims, file_identity  # noqa: E402
from app.core.renamer import RenameAction, execute_rename  # noqa: E402

REPOSITORY = Path(__file__).resolve().parent.parent
TEMPLATE = "{title}"
PROCESS_TIMEOUT_SECONDS = 60
SERVER_START_SECONDS = 40
EXIT_AT_BOUNDARY = 9


def rename_request(sources, operation_id=None, action="move", title="Renamed", **extra):
    return m.RenameRequest(
        operation_id=operation_id, action=action, embed_mode="nfo_only",
        operations=[{"old_path": str(source), "template": TEMPLATE, "flat": True,
                     "scene_data": {"title": title if len(sources) == 1 else f"{title} {index}"},
                     "file_data": {}}
                    for index, source in enumerate(sources)],
        **extra)


class MediaCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "original.mp4"
        self.source.write_bytes(b"video bytes")
        self.target = self.root / "Renamed.mp4"
        self.release_embed = asyncio.Event()
        patcher = mock.patch.object(m, "write_nfo", lambda *_: None)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(m._path_claims._by_owner.clear)
        m._operation_store.prune()

    async def asyncTearDown(self):
        self.release_embed.set()
        if m._tracked_tasks:
            await asyncio.gather(*m._tracked_tasks, return_exceptions=True)

    def hold_embeds(self):
        """Keep each file in its embed until the test lets go."""
        release = self.release_embed
        patcher = mock.patch.object(m.asyncio, "to_thread", _to_thread_holding_nfo(release))
        patcher.start()
        self.addCleanup(patcher.stop)


def _to_thread_holding_nfo(release):
    real_to_thread = asyncio.to_thread

    async def to_thread(function, *arguments, **options):
        if function is m.write_nfo:
            await release.wait()
        return await real_to_thread(function, *arguments, **options)

    return to_thread


class ReplayTests(MediaCase):
    async def test_a_replay_returns_the_first_outcome_without_running_again(self):
        request = rename_request([self.source], "replay-operation")
        first = await m.rename_files(request, m.BackgroundTasks())
        with mock.patch.object(m, "execute_rename_with_companions") as execute:
            second = await m.rename_files(request, m.BackgroundTasks())
        execute.assert_not_called()
        self.assertEqual(first, second)
        self.assertTrue(self.target.exists())

    async def test_a_retry_during_the_first_attempt_waits_and_shares_it(self):
        request = rename_request([self.source], "parallel-operation")
        real = m.execute_rename_with_companions
        calls = []

        def counted(*arguments):
            calls.append(arguments)
            time.sleep(0.05)
            return real(*arguments)

        with mock.patch.object(m, "execute_rename_with_companions", counted):
            first, second = await asyncio.gather(
                m.rename_files(request, m.BackgroundTasks()),
                m.rename_files(request, m.BackgroundTasks()))
        self.assertEqual(len(calls), 1)
        self.assertEqual(first, second)

    async def test_the_same_id_on_a_different_request_is_refused(self):
        await m.rename_files(rename_request([self.source], "reused-operation"), m.BackgroundTasks())
        other = self.root / "other.mp4"
        other.write_bytes(b"other")
        with self.assertRaises(m.HTTPException) as refused:
            await m.rename_files(rename_request([other], "reused-operation"), m.BackgroundTasks())
        self.assertEqual(refused.exception.status_code, 409)
        self.assertTrue(other.exists())

    async def test_a_replayed_refusal_stays_a_refusal(self):
        missing = self.root / "missing.mp4"
        request = m.ManualMetadataRequest(
            operation_id="manual-missing", file_path=str(missing), title="T", embed_mode="nfo_only")
        for _attempt in range(2):
            with self.assertRaises(m.HTTPException) as refused:
                await m.save_manual_metadata(request)
            self.assertEqual(refused.exception.status_code, 404)

    async def test_a_preview_records_nothing_and_needs_no_id(self):
        response = await m.rename_files(rename_request([self.source], action="test"), m.BackgroundTasks())
        self.assertTrue(response["results"][0]["success"])
        self.assertEqual(m._path_claims.held(), set())
        self.assertTrue(self.source.exists())

    async def test_a_scripted_caller_without_an_id_still_works(self):
        response = await m.rename_files(rename_request([self.source]), m.BackgroundTasks())
        self.assertTrue(response["results"][0]["success"])

    def test_a_malformed_id_is_rejected(self):
        with self.assertRaises(ValueError):
            rename_request([self.source], "../../etc")

    async def test_an_unrecordable_operation_changes_nothing(self):
        with mock.patch.object(m, "_operation_store", None):
            with self.assertRaises(m.HTTPException) as refused:
                await m.rename_files(rename_request([self.source]), m.BackgroundTasks())
        self.assertEqual(refused.exception.status_code, 503)
        self.assertTrue(self.source.exists())


class ExclusionTests(MediaCase):
    async def start_rename_and_hold(self):
        self.hold_embeds()
        response = await m.rename_files(rename_request([self.source]), m.BackgroundTasks())
        self.assertTrue(response["results"][0]["success"])
        await asyncio.sleep(0)
        return response

    async def test_a_file_in_its_embed_refuses_a_second_rename(self):
        await self.start_rename_and_hold()
        response = await m.rename_files(
            rename_request([self.target], title="Again"), m.BackgroundTasks())
        row = response["results"][0]
        self.assertFalse(row["success"])
        self.assertEqual(row["error"], m.PATH_BUSY_MESSAGE)
        self.assertTrue(self.target.exists())

    async def test_a_file_in_its_embed_refuses_a_manual_save(self):
        await self.start_rename_and_hold()
        with self.assertRaises(m.HTTPException) as refused:
            await m.save_manual_metadata(m.ManualMetadataRequest(
                file_path=str(self.target), title="T", embed_mode="nfo_only"))
        self.assertEqual(refused.exception.status_code, 409)

    async def test_a_file_in_its_embed_refuses_revert_and_undo(self):
        await self.start_rename_and_hold()
        entry = next(e for e in reversed(m.history.entries) if e.new_path == str(self.target))
        revert = await m.revert_history_entry(m.RevertRequest(id=entry.id))
        self.assertFalse(revert["success"])
        self.assertEqual(revert["code"], m.CODE_BUSY)
        undo = await m.undo_rename()
        self.assertEqual(undo["code"], m.CODE_BUSY)
        self.assertTrue(self.target.exists())
        self.assertFalse(self.source.exists())

    async def test_a_file_in_its_embed_refuses_duplicate_resolution(self):
        await self.start_rename_and_hold()
        other = self.root / "copy.mp4"
        shutil.copy(self.target, other)
        with self.assertRaises(m.HTTPException) as refused:
            await m.resolve_duplicates(m.ResolveDuplicatesRequest(
                keep=str(other), remove=[str(self.target)], mode="delete"))
        self.assertEqual(refused.exception.status_code, 409)
        self.assertTrue(self.target.exists())

    async def test_a_file_in_its_embed_refuses_a_sidecar_write(self):
        await self.start_rename_and_hold()
        with self.assertRaises(m.HTTPException) as refused:
            await m.write_nfo_endpoint(m.WriteNfoRequest(
                file_path=str(self.target), scene_data={"title": "T"}, file_data={}))
        self.assertEqual(refused.exception.status_code, 409)

    async def test_the_file_is_free_again_after_its_embed(self):
        await self.start_rename_and_hold()
        self.release_embed.set()
        await asyncio.gather(*m._tracked_tasks)
        self.assertEqual(m._path_claims.held(), set())
        entry = next(e for e in reversed(m.history.entries) if e.new_path == str(self.target))
        revert = await m.revert_history_entry(m.RevertRequest(id=entry.id))
        self.assertTrue(revert["success"])
        self.assertTrue(self.source.exists())

    async def test_two_requests_for_one_target_never_share_it(self):
        other = self.root / "other.mp4"
        other.write_bytes(b"other bytes")
        self.hold_embeds()
        first = await m.rename_files(rename_request([self.source]), m.BackgroundTasks())
        second = await m.rename_files(rename_request([other]), m.BackgroundTasks())
        self.assertTrue(first["results"][0]["success"])
        self.assertNotEqual(first["results"][0]["new_path"], second["results"][0]["new_path"])
        self.assertEqual(self.target.read_bytes(), b"video bytes")

    def test_aliases_of_one_file_collide(self):
        claims = PathClaims()
        link = self.root / "alias.mp4"
        link.symlink_to(self.source)
        hardlink = self.root / "hard.mp4"
        hardlink.hardlink_to(self.source)
        self.assertTrue(claims.claim("first", [self.source]))
        self.assertFalse(claims.claim("second", [link]))
        self.assertFalse(claims.claim("third", [hardlink]))
        self.assertTrue(claims.claim("first", [link]))
        claims.release("first")
        self.assertTrue(claims.claim("second", [link]))


class CommitTests(MediaCase):
    def test_a_target_appearing_at_the_last_moment_is_not_overwritten(self):
        self.target.write_bytes(b"precious")
        real_exists = Path.exists

        def stale_exists(path, **options):
            return False if path == self.target else real_exists(path, **options)

        with mock.patch.object(Path, "exists", stale_exists):
            result = execute_rename(self.source, self.target, RenameAction.MOVE)
        self.assertFalse(result.success)
        self.assertEqual(self.target.read_bytes(), b"precious")
        self.assertEqual(self.source.read_bytes(), b"video bytes")

    def test_a_changed_source_is_refused_at_the_commit(self):
        identity = file_identity(self.source)
        self.source.write_bytes(b"different and longer bytes")
        result = execute_rename(self.source, self.target, RenameAction.MOVE,
                                expected_source=identity)
        self.assertFalse(result.success)
        self.assertTrue(self.source.exists())
        self.assertFalse(self.target.exists())

    def test_a_source_changing_during_a_cross_device_copy_keeps_the_source(self):
        with self.assertRaises(OSError):
            file_commit.move_across_filesystems(self.source, self.target, lambda: False)
        self.assertTrue(self.source.exists())
        self.assertFalse(self.target.exists())

    def test_a_normal_move_keeps_the_identity_and_removes_the_old_name(self):
        identity = file_identity(self.source)
        result = execute_rename(self.source, self.target, RenameAction.MOVE,
                                expected_source=identity)
        self.assertTrue(result.success)
        self.assertFalse(self.source.exists())
        self.assertEqual(file_identity(self.target)["inode"], identity["inode"])


class GateTests(unittest.IsolatedAsyncioTestCase):
    async def run_workers(self, gate, count, after_start=None):
        release = asyncio.Event()
        peak = {"value": 0}

        async def worker():
            async with gate:
                peak["value"] = max(peak["value"], gate.active)
                await release.wait()

        workers = [asyncio.create_task(worker()) for _ in range(count)]
        await asyncio.sleep(0)
        if after_start:
            after_start()
        await asyncio.sleep(0)
        return workers, release, peak

    async def test_lowering_the_limit_admits_nothing_until_below_it(self):
        gate = AdjustableGate(3)
        late_started = asyncio.Event()

        async def holder(release):
            async with gate:
                await release.wait()

        async def late_worker():
            async with gate:
                late_started.set()

        releases = [asyncio.Event() for _ in range(3)]
        running = [asyncio.create_task(holder(release)) for release in releases]
        await asyncio.sleep(0)
        gate.set_limit(1)
        late = asyncio.create_task(late_worker())
        await asyncio.sleep(0)

        for release, still_running in zip(releases[:2], (2, 1)):
            release.set()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertEqual(gate.active, still_running)
            self.assertFalse(late_started.is_set())

        releases[2].set()
        await asyncio.gather(*running, late)
        self.assertTrue(late_started.is_set())
        self.assertEqual(gate.active, 0)

    async def test_raising_the_limit_admits_queued_work(self):
        gate = AdjustableGate(1)
        workers, release, peak = await self.run_workers(gate, 3, lambda: gate.set_limit(3))
        self.assertEqual(gate.active, 3)
        release.set()
        await asyncio.gather(*workers)
        self.assertEqual(peak["value"], 3)

    async def test_a_cancelled_waiter_loses_no_place(self):
        gate = AdjustableGate(1)
        workers, release, _peak = await self.run_workers(gate, 2)
        workers[1].cancel()
        await asyncio.gather(workers[1], return_exceptions=True)
        release.set()
        await workers[0]
        self.assertEqual(gate.active, 0)

    async def test_the_app_keeps_one_gate_across_a_setting_change(self):
        with mock.patch.object(m, "_effective_embed_concurrency", return_value=3):
            first = m._get_embed_gate()
        with mock.patch.object(m, "_effective_embed_concurrency", return_value=1):
            second = m._get_embed_gate()
        self.assertIs(first, second)


# Runs in its own process so os._exit is a real crash at an exact boundary.
CRASH_DRIVER = textwrap.dedent('''
    import asyncio, json, os, sys
    from pathlib import Path
    import app.main as m
    from app.core import renamer

    boundary, root = sys.argv[1], Path(sys.argv[2])
    crash = lambda: os._exit(9)
    source = root / "original.mp4"

    async def stuck(*_a, **_k):
        crash()

    if boundary == "after_intent":
        m.execute_rename_with_companions = lambda *a, **k: crash()
    elif boundary == "between_link_and_unlink":
        real_unlink = Path.unlink
        def unlink(path, *a, **k):
            if path.name == source.name:  # reached through its pinned folder (S2)
                crash()
            return real_unlink(path, *a, **k)
        Path.unlink = unlink
    elif boundary == "between_video_and_companion":
        real_execute = renamer.execute_rename
        def execute(old, *a, **k):
            if old.suffix == ".srt":
                crash()
            return real_execute(old, *a, **k)
        renamer.execute_rename = execute
    elif boundary == "after_move_before_history":
        m.history.add_entries = lambda *a, **k: crash()
    elif boundary == "after_history_before_response":
        real_add = m.history.add_entries
        def add(items):
            real_add(items)
            crash()
        m.history.add_entries = add
    elif boundary == "during_embed":
        m.write_nfo = lambda *a, **k: crash()

    async def rename(action="move"):
        request = m.RenameRequest(operation_id="crash-operation-id", action=action,
                                  embed_mode="nfo_only", operations=[
            {"old_path": str(source), "template": "{title}", "flat": True,
             "scene_data": {"title": "Renamed"}, "file_data": {}},
            {"old_path": str(root / "second.mp4"), "template": "{title}", "flat": True,
             "scene_data": {"title": "Second"}, "file_data": {}}])
        await m.rename_files(request, m.BackgroundTasks())
        await asyncio.gather(*m._tracked_tasks)

    async def main():
        if boundary == "inspect":
            await m._startup_single_worker_check()
            report = await m.interrupted_operations()
            print(json.dumps({"report": report["operations"],
                              "history": [[e.old_path, e.new_path, e.action, e.group_id, e.reverted_at]
                                          for e in m.history.entries]}))
            return
        if boundary == "copy_after_commit":
            real = m.execute_rename_with_companions
            def after(*a, **k):
                real(*a, **k)
                crash()
            m.execute_rename_with_companions = after
            await rename("copy")
        elif boundary in ("revert_after_move", "delete_revert_after_unlink"):
            action = "move" if boundary == "revert_after_move" else "copy"
            await rename(action)
            entry = next(e for e in m.history.entries if e.new_path.endswith("Renamed.mp4"))
            record = m.history._record_reverted
            m.history._record_reverted = lambda e: crash() if e.new_path.endswith(".mp4") else record(e)
            await m.revert_history_entry(m.RevertRequest(id=entry.id))
        elif boundary == "dedupe_after_delete":
            kept = root / "kept.mp4"
            kept.write_bytes(source.read_bytes())
            m.history.add_entries = lambda *a, **k: crash()
            await m.resolve_duplicates(m.ResolveDuplicatesRequest(
                keep=str(kept), remove=[str(source)], mode="delete"))
        elif boundary == "manual_during_save":
            m.write_nfo = lambda *a, **k: crash()
            await m.save_manual_metadata(m.ManualMetadataRequest(
                file_path=str(source), title="Manual", embed_mode="nfo_only"))
        else:
            await rename()
        print("finished without a crash")

    asyncio.run(main())
''')


def run_driver(boundary, root, data_directory):
    environment = {**os.environ, "DATA_DIR": str(data_directory), "AMM_NATIVE": "1",
                   "PYTHONPATH": str(REPOSITORY), "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run([sys.executable, "-c", CRASH_DRIVER, boundary, str(root)],
                          env=environment, capture_output=True, text=True,
                          timeout=PROCESS_TIMEOUT_SECONDS, cwd=REPOSITORY)


class CrashTests(unittest.TestCase):
    def crash_at(self, boundary):
        """Crash at a boundary, then return what a new process reports."""
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name) / "media"
        self.root.mkdir()
        self.data = Path(workspace.name) / "data"
        self.data.mkdir()
        (self.root / "original.mp4").write_bytes(b"video bytes")
        (self.root / "original.srt").write_bytes(b"subtitles")
        (self.root / "second.mp4").write_bytes(b"second bytes")
        crashed = run_driver(boundary, self.root, self.data)
        self.assertEqual(crashed.returncode, EXIT_AT_BOUNDARY, crashed.stdout + crashed.stderr)
        return self.inspect()

    def inspect(self):
        inspected = run_driver("inspect", self.root, self.data)
        self.assertEqual(inspected.returncode, 0, inspected.stderr)
        result = json.loads(inspected.stdout.strip().splitlines()[-1])
        self.history = result["history"]
        self.assertEqual(len(result["report"]), 1, result)
        return {Path(item["source"]).name: item["outcome"] for item in result["report"][0]["items"]}

    def receipts_for(self, name):
        return [row for row in self.history if Path(row[1]).name == name]

    def test_before_the_first_change_everything_is_pending(self):
        outcomes = self.crash_at("after_intent")
        self.assertEqual(outcomes["original.mp4"], "pending")
        self.assertEqual(outcomes["second.mp4"], "pending")
        self.assertTrue((self.root / "original.mp4").exists())
        self.assertEqual(self.history, [])

    def test_a_stop_with_both_names_is_uncertain_and_keeps_both(self):
        outcomes = self.crash_at("between_link_and_unlink")
        self.assertEqual(outcomes["original.mp4"], "uncertain")
        self.assertTrue((self.root / "original.mp4").exists())
        self.assertTrue((self.root / "Renamed.mp4").exists())
        self.assertEqual(outcomes["second.mp4"], "pending")

    def test_a_moved_video_with_an_unmoved_companion_is_told_apart(self):
        outcomes = self.crash_at("between_video_and_companion")
        self.assertEqual(outcomes["original.mp4"], "metadata_pending")
        self.assertEqual(outcomes["original.srt"], "pending")
        self.assertEqual(len(self.receipts_for("Renamed.mp4")), 1)
        self.assertEqual(self.receipts_for("Renamed.srt"), [])

    def test_a_move_before_its_history_gets_its_receipt_back(self):
        outcomes = self.crash_at("after_move_before_history")
        self.assertEqual(outcomes["original.mp4"], "metadata_pending")
        self.assertEqual(outcomes["original.srt"], "completed")
        video, subtitle = self.receipts_for("Renamed.mp4"), self.receipts_for("Renamed.srt")
        self.assertEqual((len(video), len(subtitle)), (1, 1))
        self.assertEqual(video[0][3], subtitle[0][3], "they must still revert together")

    def test_a_crash_after_the_history_adds_no_second_receipt(self):
        self.crash_at("after_history_before_response")
        self.assertEqual(len(self.receipts_for("Renamed.mp4")), 1)

    def test_a_crash_during_the_embed_keeps_the_rename_and_reports_the_metadata(self):
        outcomes = self.crash_at("during_embed")
        self.assertEqual(outcomes["original.mp4"], "metadata_pending")
        self.assertEqual(len(self.receipts_for("Renamed.mp4")), 1)

    def test_a_finished_copy_is_recognised(self):
        outcomes = self.crash_at("copy_after_commit")
        self.assertEqual(outcomes["original.mp4"], "metadata_pending")
        self.assertTrue((self.root / "original.mp4").exists())
        self.assertEqual(len(self.receipts_for("Renamed.mp4")), 1)

    def test_a_revert_cut_short_is_recorded_as_reverted(self):
        self.assertEqual(self.crash_at("revert_after_move")["Renamed.mp4"], "completed")
        self.assertTrue((self.root / "original.mp4").exists())
        entry = next(row for row in self.history if row[1].endswith("Renamed.mp4"))
        self.assertIsNotNone(entry[4])

    def test_a_deleting_revert_cut_short_is_recorded_as_reverted(self):
        self.assertEqual(self.crash_at("delete_revert_after_unlink")["Renamed.mp4"], "completed")
        self.assertFalse((self.root / "Renamed.mp4").exists())

    def test_a_duplicate_delete_cut_short_gets_its_receipt(self):
        self.assertEqual(self.crash_at("dedupe_after_delete")["original.mp4"], "completed")
        self.assertTrue(any(row[2] == "dedupe_delete" for row in self.history))

    def test_a_manual_save_cut_short_is_uncertain(self):
        self.assertEqual(self.crash_at("manual_during_save")["original.mp4"], "uncertain")

    def test_settling_twice_adds_nothing(self):
        self.crash_at("after_move_before_history")
        first = list(self.history)
        inspected = run_driver("inspect", self.root, self.data)
        self.assertEqual(json.loads(inspected.stdout.strip().splitlines()[-1])["history"], first)

    def test_a_replay_after_a_crash_reports_and_does_not_run_again(self):
        self.crash_at("after_intent")
        script = textwrap.dedent('''
            import asyncio, json, sys
            from pathlib import Path
            import app.main as m
            root = Path(sys.argv[1])
            async def main():
                await m._startup_single_worker_check()
                request = m.RenameRequest(operation_id="crash-operation-id", action="move",
                                          embed_mode="nfo_only", operations=[
                    {"old_path": str(root / "original.mp4"), "template": "{title}", "flat": True,
                     "scene_data": {"title": "Renamed"}, "file_data": {}},
                    {"old_path": str(root / "second.mp4"), "template": "{title}", "flat": True,
                     "scene_data": {"title": "Second"}, "file_data": {}}])
                print(json.dumps(await m.rename_files(request, m.BackgroundTasks())))
            asyncio.run(main())
        ''')
        environment = {**os.environ, "DATA_DIR": str(self.data), "AMM_NATIVE": "1",
                       "PYTHONPATH": str(REPOSITORY), "PYTHONDONTWRITEBYTECODE": "1"}
        replay = subprocess.run([sys.executable, "-c", script, str(self.root)], env=environment,
                                capture_output=True, text=True, cwd=REPOSITORY,
                                timeout=PROCESS_TIMEOUT_SECONDS)
        self.assertEqual(replay.returncode, 0, replay.stderr)
        response = json.loads(replay.stdout.strip().splitlines()[-1])
        self.assertTrue(response["interrupted"])
        self.assertEqual([row["success"] for row in response["results"]], [False, False])
        self.assertEqual(response["results"][0]["error"], m.PENDING_ITEM_MESSAGE)
        self.assertTrue((self.root / "original.mp4").exists())


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
class ShutdownTests(unittest.TestCase):
    """A real server, a real signal, and a child process that would run for minutes."""

    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.workspace = Path(workspace.name)
        self.media = self.workspace / "media"
        self.media.mkdir()
        self.data = self.workspace / "data"
        self.data.mkdir()
        self.pid_file = self.workspace / "child.pid"
        self.fake_ffmpeg = self.workspace / "ffmpeg"
        self.fake_ffmpeg.write_text(f'#!/bin/sh\necho $$ > "{self.pid_file}"\nexec sleep 300\n')
        self.fake_ffmpeg.chmod(self.fake_ffmpeg.stat().st_mode | stat.S_IEXEC)
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                        "-f", "lavfi", "-i", "testsrc=d=1:s=64x64", "-c:v", "mpeg4",
                        str(self.media / "original.mp4")], check=True)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]

    def start_server(self):
        environment = {
            **os.environ, "DATA_DIR": str(self.data), "AMM_NATIVE": "1", "AMM_UPDATE_CHECK": "0",
            "AMM_FFMPEG": str(self.fake_ffmpeg), "AMM_MKVPROPEDIT": "/nonexistent",
            "PYTHONPATH": str(REPOSITORY), "PYTHONDONTWRITEBYTECODE": "1", "AMM_API_TOKEN": "",
        }
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
             "--port", str(self.port)],
            env=environment, cwd=REPOSITORY,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop_if_running, server)
        deadline = time.monotonic() + SERVER_START_SECONDS
        while time.monotonic() < deadline:
            try:
                urllib.request.urlopen(self.url("/api/health"), timeout=1)
                return server
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                time.sleep(0.2)
        self.fail("the server did not start")

    def url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"

    @staticmethod
    def stop_if_running(server):
        if server.poll() is None:
            server.kill()
            server.wait()

    def begin_embed(self):
        body = json.dumps({
            "operation_id": "shutdown-operation", "action": "move", "embed_mode": "embed",
            "operations": [{"old_path": str(self.media / "original.mp4"), "template": "{title}",
                            "flat": True, "scene_data": {"title": "Renamed"}, "file_data": {}}],
        }).encode()
        request = urllib.request.Request(self.url("/api/rename"), data=body,
                                         headers={"Content-Type": "application/json"})
        urllib.request.urlopen(request, timeout=20)
        deadline = time.monotonic() + PROCESS_TIMEOUT_SECONDS
        while not self.pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertTrue(self.pid_file.exists(), "the embed never reached its child process")
        time.sleep(0.2)
        return int(self.pid_file.read_text())

    @staticmethod
    def is_running(pid):
        try:
            with open(f"/proc/{pid}/stat", encoding="ascii") as status:
                return status.read().rsplit(")", 1)[1].split()[0] != "Z"
        except OSError:
            return False

    def work_files(self):
        return [path for path in self.data.rglob("amm-work-*")]

    def outcomes_after_restart(self):
        self.start_server()
        with urllib.request.urlopen(self.url("/api/operations/interrupted"), timeout=10) as answer:
            return json.load(answer)["operations"]

    def test_sigterm_kills_the_child_leaves_no_partial_file_and_reports_the_file(self):
        server = self.start_server()
        child = self.begin_embed()
        self.assertTrue(self.is_running(child))
        server.send_signal(signal.SIGTERM)
        server.wait(timeout=20)
        self.assertFalse(self.is_running(child))
        self.assertEqual(self.work_files(), [])
        self.assertTrue((self.media / "Renamed.mp4").exists())

        report = self.outcomes_after_restart()
        self.assertEqual(report[0]["items"][0]["outcome"], "metadata_pending")

    def test_a_forced_stop_is_still_reported_on_the_next_start(self):
        server = self.start_server()
        child = self.begin_embed()
        self.addCleanup(lambda: self.is_running(child) and os.kill(child, signal.SIGKILL))
        server.kill()
        server.wait(timeout=20)
        os.kill(child, signal.SIGKILL)

        report = self.outcomes_after_restart()
        self.assertEqual(report[0]["items"][0]["outcome"], "metadata_pending")
        self.assertEqual(self.work_files(), [], "startup removes what the stopped process left")

    def test_acknowledging_clears_the_report(self):
        server = self.start_server()
        child = self.begin_embed()
        self.addCleanup(lambda: self.is_running(child) and os.kill(child, signal.SIGKILL))
        server.send_signal(signal.SIGTERM)
        server.wait(timeout=20)
        self.assertEqual(len(self.outcomes_after_restart()), 1)
        request = urllib.request.Request(self.url("/api/operations/interrupted/acknowledge"), method="POST")
        urllib.request.urlopen(request, timeout=10)
        with urllib.request.urlopen(self.url("/api/operations/interrupted"), timeout=10) as answer:
            self.assertEqual(json.load(answer)["operations"], [])


if __name__ == "__main__":
    unittest.main()
