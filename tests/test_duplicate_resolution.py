"""Regression tests for /api/catalog/resolve-duplicates (audit finding F01).

    python -m unittest tests.test_duplicate_resolution

Stdlib unittest and disposable temporary directories only: no media, no NAS, no
provider credentials. The route is driven over HTTP so the status codes and
response shapes the UI depends on are covered too.
"""

import asyncio
import errno
import hashlib
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-dedupe-test-"))
os.environ.setdefault("AMM_NATIVE", "1")
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

from tests.settled_client import SettledClient  # noqa: E402

import app.main as main  # noqa: E402
from app.api.stashdb import compute_oshash  # noqa: E402

ROUTE = "/api/catalog/resolve-duplicates"
OSHASH_SAMPLE_BYTES = 64 * 1024
HEAD_AND_TAIL = b"h" * OSHASH_SAMPLE_BYTES
TAIL = b"t" * OSHASH_SAMPLE_BYTES
IDENTICAL_CONTENT = HEAD_AND_TAIL + b"m" * OSHASH_SAMPLE_BYTES + TAIL
SAME_SAMPLES_DIFFERENT_MIDDLE = HEAD_AND_TAIL + b"X" * OSHASH_SAMPLE_BYTES + TAIL


class ResolveDuplicatesTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.client = SettledClient(main.app)
        self.keep = self.write("keep.mp4", IDENTICAL_CONTENT)
        self.copy = self.write("copy.mp4", IDENTICAL_CONTENT)

    def write(self, name: str, content: bytes) -> Path:
        path = self.root / name
        path.write_bytes(content)
        return path

    def resolve(self, mode: str, *remove: Path):
        return self.client.post(ROUTE, json={
            "keep": str(self.keep),
            "remove": [str(path) for path in remove],
            "mode": mode,
        })

    def assert_only_temporary_link_is_absent(self):
        self.assertEqual(list(self.root.glob("*.amm_ln")), [])

    def test_the_change_goes_through_pinned_folders(self):
        """S2: the route hands its path policy to settle_duplicate, which pins both folders."""
        with mock.patch.object(main, "settle_duplicate", wraps=main.settle_duplicate) as settle:
            self.assertEqual(self.resolve("delete", self.copy).status_code, 200)
        self.assertIs(settle.call_args.kwargs["is_allowed"], main._is_allowed_path)
        self.assertFalse(self.copy.exists())

    def test_same_samples_different_middle_is_never_touched(self):
        different = self.write("different.mp4", SAME_SAMPLES_DIFFERENT_MIDDLE)
        self.assertEqual(compute_oshash(self.keep), compute_oshash(different))

        for mode in ("delete", "hardlink"):
            with self.subTest(mode=mode):
                response = self.resolve(mode, different)
                self.assertEqual(response.status_code, 409)
                detail = response.json()["detail"]
                self.assertEqual(detail["code"], "hash_mismatch")
                self.assertEqual(detail["files"][0]["path"], str(different))
                self.assertEqual(different.read_bytes(),
                                 SAME_SAMPLES_DIFFERENT_MIDDLE)

    def test_one_bad_candidate_blocks_the_whole_group(self):
        different = self.write("different.mp4", SAME_SAMPLES_DIFFERENT_MIDDLE)
        response = self.resolve("delete", self.copy, different)
        self.assertEqual(response.status_code, 409)
        self.assertTrue(self.copy.exists())
        self.assertTrue(different.exists())

    def test_different_size_is_refused(self):
        shorter = self.write("short.mp4", IDENTICAL_CONTENT[:-8])
        response = self.resolve("delete", shorter)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "hash_mismatch")
        self.assertTrue(shorter.exists())

    def test_true_duplicate_delete_succeeds(self):
        response = self.resolve("delete", self.copy)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "success": True,
            "results": [{"path": str(self.copy), "ok": True, "code": "ok"}],
            "freed_bytes": len(IDENTICAL_CONTENT),
        })
        self.assertFalse(self.copy.exists())
        self.assertEqual(self.keep.read_bytes(), IDENTICAL_CONTENT)

    def test_true_duplicate_hardlink_succeeds(self):
        response = self.resolve("hardlink", self.copy)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["freed_bytes"], len(IDENTICAL_CONTENT))
        self.assertTrue(os.path.samefile(self.keep, self.copy))
        self.assert_only_temporary_link_is_absent()

    def test_each_separate_copy_is_reclaimed_when_hardlinking(self):
        second = self.write("second.mp4", IDENTICAL_CONTENT)
        response = self.resolve("hardlink", self.copy, second)
        self.assertEqual(response.json()["freed_bytes"], 2 * len(IDENTICAL_CONTENT))
        self.assertTrue(os.path.samefile(self.keep, second))

    def test_refused_commit_is_recorded_in_history(self):
        replacement = self.write("replacement.tmp", SAME_SAMPLES_DIFFERENT_MIDDLE)
        self.run_with_swap_after_verification(
            lambda: os.replace(replacement, self.copy))
        latest = main.history.get_recent(1)[0]
        self.assertEqual(latest.action, "dedupe_delete")
        self.assertFalse(latest.success)

    def test_existing_hardlink_to_keep_reclaims_nothing(self):
        linked = self.root / "linked.mp4"
        os.link(self.keep, linked)
        for mode, expected_code in (("hardlink", "already_linked"), ("delete", "ok")):
            with self.subTest(mode=mode):
                response = self.resolve(mode, linked)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["freed_bytes"], 0)
                self.assertEqual(response.json()["results"][0]["code"], expected_code)

    def test_hardlink_outside_the_batch_keeps_the_data_alive(self):
        outside = self.root / "outside.mp4"
        os.link(self.copy, outside)
        response = self.resolve("delete", self.copy)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["freed_bytes"], 0)
        self.assertEqual(outside.read_bytes(), IDENTICAL_CONTENT)

    def test_all_links_of_one_inode_reclaim_its_bytes_once(self):
        sibling = self.root / "sibling.mp4"
        os.link(self.copy, sibling)
        response = self.resolve("delete", self.copy, sibling)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["freed_bytes"], len(IDENTICAL_CONTENT))

    def test_symlink_candidate_is_refused(self):
        other = self.write("other.mp4", IDENTICAL_CONTENT)
        alias = self.root / "alias.mp4"
        alias.symlink_to(other)
        response = self.resolve("delete", alias)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "not_regular_file")
        self.assertTrue(alias.is_symlink())

    def test_alias_of_keep_is_still_refused(self):
        alias = self.root / "alias.mp4"
        alias.symlink_to(self.keep)
        self.assertEqual(self.resolve("delete", alias).status_code, 400)
        self.assertTrue(self.keep.exists())

    def test_missing_candidate_keeps_its_code(self):
        response = self.resolve("delete", self.root / "gone.mp4")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "not_found")

    def test_empty_keep_is_still_refused(self):
        self.keep = self.write("empty.mp4", b"")
        response = self.resolve("delete", self.write("empty2.mp4", b""))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "hash_failed")

    def test_path_outside_allowed_roots_is_still_refused(self):
        with mock.patch.object(main, "_is_allowed_path", return_value=False):
            self.assertEqual(self.resolve("delete", self.copy).status_code, 403)
        self.assertTrue(self.copy.exists())

    def test_change_while_reading_aborts(self):
        real_sha256 = hashlib.sha256

        class WritesToFileWhileHashing:
            def __init__(inner):
                inner.digest_object = real_sha256()

            def update(inner, chunk):
                with open(copy_path, "ab") as appended:
                    appended.write(b"!")
                inner.digest_object.update(chunk)

            def hexdigest(inner):
                return inner.digest_object.hexdigest()

        copy_path = self.copy
        keep_digest_done = {"value": False}
        real_digest = main.sha256_of_unchanged_file

        def digest_with_writer(path, identity):
            if path != self.copy:
                return real_digest(path, identity)
            keep_digest_done["value"] = True
            with mock.patch("app.core.dedupe.hashlib.sha256",
                            WritesToFileWhileHashing):
                return real_digest(path, identity)

        with mock.patch.object(main, "sha256_of_unchanged_file", digest_with_writer):
            response = self.resolve("delete", self.copy)
        self.assertTrue(keep_digest_done["value"])
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "changed_during_verify")
        self.assertTrue(self.copy.exists())

    def run_with_swap_after_verification(self, swap, mode="delete"):
        """Apply ``swap`` once verification has finished, before any commit."""
        real_digest = main.sha256_of_unchanged_file

        def digest_then_swap(path, identity):
            digest = real_digest(path, identity)
            if path == self.copy:
                swap()
            return digest

        with mock.patch.object(main, "sha256_of_unchanged_file", digest_then_swap):
            return self.resolve(mode, self.copy)

    def test_candidate_replaced_after_verification_is_not_deleted(self):
        replacement = self.write("replacement.tmp", SAME_SAMPLES_DIFFERENT_MIDDLE)
        for mode in ("delete", "hardlink"):
            with self.subTest(mode=mode):
                self.copy.write_bytes(IDENTICAL_CONTENT)
                replacement.write_bytes(SAME_SAMPLES_DIFFERENT_MIDDLE)
                response = self.run_with_swap_after_verification(
                    lambda: os.replace(replacement, self.copy), mode)
                self.assertEqual(response.status_code, 200)
                body = response.json()
                self.assertFalse(body["success"])
                self.assertEqual(body["freed_bytes"], 0)
                self.assertEqual(body["results"][0]["code"], "changed")
                self.assertEqual(self.copy.read_bytes(),
                                 SAME_SAMPLES_DIFFERENT_MIDDLE)
                self.assert_only_temporary_link_is_absent()

    def test_keep_replaced_after_verification_stops_the_commit(self):
        replacement = self.write("replacement.tmp", SAME_SAMPLES_DIFFERENT_MIDDLE)
        response = self.run_with_swap_after_verification(
            lambda: os.replace(replacement, self.keep))
        self.assertFalse(response.json()["success"])
        self.assertEqual(response.json()["results"][0]["code"], "changed")
        self.assertEqual(self.copy.read_bytes(), IDENTICAL_CONTENT)

    def test_keep_deleted_after_verification_stops_the_commit(self):
        response = self.run_with_swap_after_verification(self.keep.unlink)
        self.assertEqual(response.json()["results"][0]["code"], "changed")
        self.assertEqual(self.copy.read_bytes(), IDENTICAL_CONTENT)

    def test_existing_temporary_link_name_is_not_overwritten(self):
        foreign = self.write("copy.mp4.amm_ln", b"someone else's file")
        response = self.resolve("hardlink", self.copy)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["results"][0]["code"], "error")
        self.assertEqual(foreign.read_bytes(), b"someone else's file")
        self.assertEqual(self.copy.read_bytes(), IDENTICAL_CONTENT)

    def test_disk_full_while_linking_keeps_the_original(self):
        with mock.patch("app.core.dedupe.os.link",
                        side_effect=OSError(errno.ENOSPC, "No space left")):
            response = self.resolve("hardlink", self.copy)
        self.assertFalse(response.json()["success"])
        self.assertEqual(response.json()["freed_bytes"], 0)
        self.assertEqual(self.copy.read_bytes(), IDENTICAL_CONTENT)

    def test_failed_replace_removes_only_our_temporary_link(self):
        with mock.patch("app.core.dedupe.os.replace",
                        side_effect=OSError(errno.EIO, "I/O error")):
            response = self.resolve("hardlink", self.copy)
        self.assertEqual(response.json()["results"][0]["code"], "error")
        self.assertEqual(self.copy.read_bytes(), IDENTICAL_CONTENT)
        self.assert_only_temporary_link_is_absent()

    def test_cancellation_during_verification_changes_nothing(self):
        real_digest = main.sha256_of_unchanged_file
        verifying = None
        release = None

        def blocking_digest(path, identity):
            loop.call_soon_threadsafe(verifying.set)
            release.wait(timeout=5)
            return real_digest(path, identity)

        async def cancel_mid_verification():
            nonlocal verifying
            verifying = asyncio.Event()
            request = main.ResolveDuplicatesRequest(
                keep=str(self.keep), remove=[str(self.copy)], mode="delete")
            task = asyncio.create_task(main.resolve_duplicates(request))
            await verifying.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            release.set()

        release = threading.Event()
        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        with mock.patch.object(main, "sha256_of_unchanged_file", blocking_digest):
            loop.run_until_complete(cancel_mid_verification())
        self.assertEqual(self.copy.read_bytes(), IDENTICAL_CONTENT)
        self.assertEqual(self.keep.read_bytes(), IDENTICAL_CONTENT)


if __name__ == "__main__":
    unittest.main()
