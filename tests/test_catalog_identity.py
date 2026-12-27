"""F12: what the catalog knows about a file belongs to one version of that file.

Real files and a real SQLite catalog in temporary folders. A "replacement" is new
content written under the same path, as another tool or a re-download would.
"""

import os
import sqlite3
from decimal import Decimal
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-identity-test-"))
os.environ.setdefault("AMM_NATIVE", "1")
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

from app import main  # noqa: E402
from app.core.catalog import (  # noqa: E402
    PHASH_FRAME_DECIMAL, PHASH_SPRITE_HEX, Catalog, file_generation,
)
from tests.settled_client import SettledClient  # noqa: E402

CHUNK = 64 * 1024          # OSHash reads this much from each end
MIDDLE = 4 * CHUNK
SCENE_ID = "scene-1"
FIRST_DURATION = 111.0
SECOND_DURATION = 222.0
SPRITE = "1234567890123456"


def content(head: bytes, middle: bytes = b"m") -> bytes:
    return head * CHUNK + middle * MIDDLE + head * CHUNK


class Fixture(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.catalog = Catalog(self.root / "catalog.db")
        self.addCleanup(self.catalog.close)
        patcher = mock.patch.object(main, "catalog", self.catalog)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.video = self.root / "scene.mp4"
        self.video.write_bytes(content(b"a"))
        self.probes = []
        for target, value in (("_SCAN_PROBE_DURATION", True), ("_SCAN_PHASH", True)):
            p = mock.patch.object(main, target, value)
            p.start()
            self.addCleanup(p.stop)
        durations = iter([FIRST_DURATION, SECOND_DURATION, 333.0, 444.0])

        def probe(path):
            self.probes.append(path)
            return next(durations)

        def phash(path, duration=None):
            return SPRITE if path.read_bytes()[:1] == b"a" else "abcdefabcdefabcd"

        for target, replacement in (("_probe_duration_seconds", probe),
                                    ("compute_phash_ffmpeg_sync", phash)):
            p = mock.patch.object(main, target, replacement)
            p.start()
            self.addCleanup(p.stop)

    def scan(self, compute_phash=True):
        with mock.patch.object(main, "_SCAN_PHASH", compute_phash):
            known = self.catalog.get_scanned([str(self.video)])
            entry = main._build_file_entry(self.video, set(), False, known)
        self.catalog.upsert_scanned([entry])
        main._annotate_catalog_states([entry])
        return entry

    def confirm(self, entry):
        self.catalog.mark_organized(str(self.video), oshash=entry["oshash"], scene_id=SCENE_ID,
                                    source="stashdb", confidence=100.0, confirmed=True)

    def stored_phash(self):
        return self.catalog.get_phash(str(self.video), file_generation(self.video.stat()), PHASH_SPRITE_HEX)

    def replace(self, data, keep_time=False):
        before = self.video.stat()
        self.video.write_bytes(data)
        if keep_time:
            os.utime(self.video, ns=(before.st_atime_ns, before.st_mtime_ns))


class GenerationTest(Fixture):
    def test_an_unchanged_file_reuses_everything(self):
        self.confirm(self.scan())
        again = self.scan(compute_phash=False)
        self.assertEqual(len(self.probes), 1, "no second probe")
        self.assertEqual(again["duration_seconds"], FIRST_DURATION)
        self.assertEqual(self.stored_phash(), SPRITE)
        self.assertTrue(again["user_confirmed"])
        self.assertEqual(again["canonical_scene_id"], SCENE_ID)

    def test_an_equal_size_replacement_loses_its_derived_data_and_trust(self):
        self.confirm(self.scan())
        self.replace(content(b"b"))
        self.assertEqual(self.video.stat().st_size, len(content(b"a")))
        again = self.scan(compute_phash=False)
        self.assertEqual(len(self.probes), 2, "the duration is measured again")
        self.assertEqual(again["duration_seconds"], SECOND_DURATION)
        self.assertIsNone(self.stored_phash())
        self.assertTrue(again["content_changed"])
        self.assertFalse(again["user_confirmed"])
        self.assertIsNone(again["canonical_scene_id"])
        self.assertFalse(again["catalog_organized"])

    def test_a_replacement_that_keeps_the_old_timestamp_is_still_caught(self):
        self.confirm(self.scan())
        inode = self.video.stat().st_ino
        self.replace(content(b"b"), keep_time=True)    # as cp -p or rsync -t would
        self.assertEqual(self.video.stat().st_ino, inode, "same inode, size and time: only the content differs")
        again = self.scan(compute_phash=False)
        self.assertIsNone(self.stored_phash())
        stored = self.catalog._conn.execute("SELECT phash, phash_algorithm FROM files").fetchone()
        self.assertEqual((stored[0], stored[1]), (None, None), "the stale value is gone, not just unusable")
        self.assertEqual(len(self.probes), 2)
        self.assertTrue(again["content_changed"])

    def test_the_old_decision_is_kept_as_history(self):
        self.confirm(self.scan())
        self.replace(content(b"b"))
        self.scan(compute_phash=False)
        row = self.catalog._conn.execute("SELECT canonical_scene_id, user_confirmed FROM files").fetchone()
        self.assertEqual((row[0], row[1]), (SCENE_ID, 1))

    def test_confirming_the_new_content_trusts_it_again(self):
        self.confirm(self.scan())
        self.replace(content(b"b"))
        self.confirm(self.scan())
        self.assertTrue(self.scan(compute_phash=False)["user_confirmed"])

    def test_a_changed_middle_with_the_same_sample_drops_derived_data(self):
        self.scan()
        self.replace(content(b"a", b"x"))
        self.video.touch()
        entry = self.scan(compute_phash=False)
        self.assertEqual(len(self.probes), 2)
        self.assertIsNone(self.stored_phash())
        self.assertNotIn("content_changed", entry, "same sampled hash: no evidence the match is wrong")

    def test_a_new_inode_with_the_same_bytes_and_time_drops_derived_data(self):
        self.scan()
        data = self.video.read_bytes()
        times = self.video.stat()
        replacement = self.root / "new.tmp"
        replacement.write_bytes(data)
        os.utime(replacement, ns=(times.st_atime_ns, times.st_mtime_ns))
        os.replace(replacement, self.video)
        self.scan(compute_phash=False)
        self.assertEqual(len(self.probes), 2)
        self.assertIsNone(self.stored_phash())

    def test_a_touched_file_drops_derived_data(self):
        self.scan()
        later = self.video.stat().st_mtime_ns + 1_000_000_000
        os.utime(self.video, ns=(later, later))
        self.scan(compute_phash=False)
        self.assertEqual(len(self.probes), 2)

    def test_the_apps_own_rewrite_keeps_trust_and_derived_data(self):
        self.confirm(self.scan())
        self.replace(content(b"a", b"t"))   # an embed: new tags in the middle
        new_hash = main.compute_oshash(self.video)
        self.catalog.update_fingerprint(str(self.video), new_hash, file_generation(self.video.stat()))
        again = self.scan(compute_phash=False)
        self.assertEqual(len(self.probes), 1, "the recorded version is reused")
        self.assertEqual(self.stored_phash(), SPRITE, "tags don't change the picture")
        self.assertTrue(again["user_confirmed"])


class PhashEncodingTest(unittest.TestCase):
    def rows(self, *values):
        return [{"path": f"/m/{index}", "oshash": f"o{index}", "phash": value,
                 "phash_algorithm": algorithm, "size": 1}
                for index, (value, algorithm) in enumerate(values)]

    def test_all_digit_sprite_hex_is_read_as_hex(self):
        # One bit apart, but only one of them happens to contain a hex letter, so
        # guessing the base from the characters read them as different numbers.
        near = format(int(SPRITE, 16) ^ 0b1000, "016x")
        self.assertRegex(near, "[a-f]")
        groups, _ = Catalog._phash_groups(self.rows((SPRITE, PHASH_SPRITE_HEX), (near, PHASH_SPRITE_HEX)))
        self.assertEqual(len(groups), 1)

    def test_different_algorithms_never_group(self):
        groups, _ = Catalog._phash_groups(self.rows(("1311768467294899695", PHASH_FRAME_DECIMAL),
                                                 (format(1311768467294899695, "016x"), PHASH_SPRITE_HEX)))
        self.assertEqual(groups, [])

    def test_unknown_or_legacy_values_are_ignored(self):
        groups, _ = Catalog._phash_groups(self.rows((SPRITE, None), (SPRITE, None), (SPRITE, "made-up")))
        self.assertEqual(groups, [])

    def test_frame_hashes_still_group_with_each_other(self):
        groups, _ = Catalog._phash_groups(self.rows(("1000", PHASH_FRAME_DECIMAL), ("1001", PHASH_FRAME_DECIMAL)))
        self.assertEqual(len(groups), 1)


class MigrationTest(unittest.TestCase):
    def test_a_version_one_catalog_upgrades_and_keeps_its_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "catalog.db"
            old = sqlite3.connect(database)
            old.execute("""CREATE TABLE files (path TEXT PRIMARY KEY, oshash TEXT, phash TEXT,
                size INTEGER, duration REAL, normalized_filename TEXT, extracted_date TEXT,
                source_system TEXT, canonical_scene_id TEXT, confidence_score REAL,
                user_confirmed INTEGER NOT NULL DEFAULT 0, organized INTEGER NOT NULL DEFAULT 0,
                matched_at REAL, updated_at REAL NOT NULL)""")
            old.execute("INSERT INTO files (path, oshash, phash, size, duration, canonical_scene_id, "
                        "user_confirmed, updated_at) VALUES ('/m/a', 'h', ?, 10, 5.0, 's', 1, ?)",
                        (SPRITE, time.time()))
            old.execute("PRAGMA user_version=1")
            old.commit()
            old.close()

            catalog = Catalog(database)
            try:
                self.assertEqual(catalog._conn.execute("PRAGMA user_version").fetchone()[0], 2)
                states = catalog.get_states(["/m/a"])
                self.assertTrue(states["/m/a"]["user_confirmed"], "decisions survive the upgrade")
                generation = {"size": 10, "modified_ns": None, "inode": None, "device": None}
                self.assertIsNone(catalog.get_phash("/m/a", generation, PHASH_SPRITE_HEX),
                                  "a hash of unknown kind is never used")
                self.assertEqual(catalog._conn.execute("SELECT phash FROM files").fetchone()[0], SPRITE,
                                 "but it is kept")
                self.assertEqual(catalog.find_duplicates(), {"groups": [], "complete": True})
            finally:
                catalog.close()
            Catalog(database).close()   # opening again is a no-op


class RenameCheckTest(Fixture):
    def setUp(self):
        super().setUp()
        self.client = SettledClient(main.app)

    def rename(self, file_data):
        response = self.client.post("/api/rename", json={
            "action": "move", "embed_mode": "nfo_only",
            "operations": [{"old_path": str(self.video), "template": "Renamed", "flat": True,
                            "scene_data": {"title": "Renamed"}, "file_data": file_data}]})
        return response.json()["results"][0]

    def test_a_file_replaced_since_the_scan_is_not_renamed(self):
        entry = self.scan()
        self.replace(content(b"b"))
        later = self.video.stat().st_mtime_ns + 1_000_000_000
        os.utime(self.video, ns=(later, later))
        row = self.rename(entry)
        self.assertFalse(row["success"])
        self.assertIn("changed since it was scanned", row["error"])
        self.assertTrue(self.video.exists())

    def test_an_unchanged_file_is_renamed(self):
        self.assertTrue(self.rename(self.scan())["success"])

    def test_an_unchanged_file_is_renamed_from_the_page(self):
        # A page holds the scan's nanosecond mtime as a double and sends back its
        # shortest decimal form, 1793716703678953700 for ...847. Found by R03.
        exact = 1_793_716_703_678_953_847
        os.utime(self.video, ns=(exact, exact))
        entry = self.scan()
        entry["modified_ns"] = int(Decimal(repr(float(entry["modified_ns"]))))
        self.assertNotEqual(entry["modified_ns"], exact)
        self.assertTrue(self.rename(entry)["success"])

    def test_a_file_the_app_rewrote_is_still_renamed(self):
        entry = self.scan()
        self.replace(content(b"a", b"t"))
        self.catalog.update_fingerprint(str(self.video), main.compute_oshash(self.video),
                                        file_generation(self.video.stat()))
        self.assertTrue(self.rename(entry)["success"])

    def test_a_request_without_a_scan_version_is_not_checked(self):
        self.replace(content(b"b"))
        self.assertTrue(self.rename({})["success"])


class MatchReuseTest(Fixture):
    def test_a_pasted_or_stale_phash_is_not_reused(self):
        entry = self.scan()
        self.assertEqual(main._cheap_phash(entry, self.video), SPRITE)
        legacy = {**entry, "phash_algorithm": None}
        self.catalog._conn.execute("UPDATE files SET phash_algorithm=NULL")
        self.assertIsNone(main._cheap_phash(legacy, self.video), "an unlabelled hash is never sent")
        self.catalog._conn.execute("UPDATE files SET phash_algorithm=?", (PHASH_SPRITE_HEX,))
        self.replace(content(b"b"))
        self.assertIsNone(main._cheap_phash(entry, self.video), "neither the payload nor the catalog")


if __name__ == "__main__":
    unittest.main()
