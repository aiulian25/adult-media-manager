"""Saved review workspaces survive restarts, show conflicts and distrust changed files (R03)."""

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-review-"))
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

import app.main as main
from app.core.catalog import file_generation
from app.core.review_sessions import ReviewSessionStore, RevisionConflict
from tests.settled_client import SettledClient

EDITED_DECISIONS = 100


def scanned(path: Path) -> dict:
    """A scan entry as the page holds it: the path plus the version it was scanned at."""
    return {"path": str(path), "filename": path.name, **file_generation(path.stat())}


def review_with(entries: list[dict]) -> dict:
    return {"scan_path": "/m", "scanned_files": entries, "selected_scanned": list(range(len(entries))),
            "matched_results": [{"original": entry, "match": {"title": f"Scene {i}"}, "confidence": 90}
                                for i, entry in enumerate(entries)],
            "selected_matches": list(range(len(entries))), "match_filter": "all"}


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.database = Path(self.directory.name) / "review_sessions.db"
        self.store = ReviewSessionStore(self.database)

    def tearDown(self):
        self.store.close()
        self.directory.cleanup()

    def test_edited_decisions_survive_a_restart(self):
        state = {"scanned_files": [{"path": f"/m/{i}.mp4"} for i in range(EDITED_DECISIONS)],
                 "matched_results": [{"original": {"path": f"/m/{i}.mp4"},
                                      "match": {"title": f"Edited {i}", "performers": [f"P{i}", "Q"]}}
                                     for i in range(EDITED_DECISIONS)],
                 "selected_matches": list(range(0, EDITED_DECISIONS, 2))}
        created = self.store.create("Downloads", state)
        saved = self.store.save(created["id"], created["revision"], state)
        self.store.close()
        self.store = ReviewSessionStore(self.database)
        restored = self.store.get(created["id"])
        self.assertEqual(restored["state"], state)
        self.assertEqual((restored["revision"], restored["files"], restored["matched"]),
                         (saved["revision"], EDITED_DECISIONS, EDITED_DECISIONS))
        self.assertEqual([summary["id"] for summary in self.store.list()], [created["id"]])

    def test_a_save_from_an_older_revision_is_refused(self):
        created = self.store.create("Review", {"scanned_files": []})
        first_tab = self.store.save(created["id"], created["revision"], {"scanned_files": [{"path": "/a"}]})
        with self.assertRaises(RevisionConflict) as refused:
            self.store.save(created["id"], created["revision"], {"scanned_files": [{"path": "/b"}]})
        self.assertEqual(refused.exception.current["revision"], first_tab["revision"])
        self.assertEqual(self.store.get(created["id"])["state"], {"scanned_files": [{"path": "/a"}]},
                         "the other tab's save is kept")

    def test_a_deleted_review_cannot_be_saved(self):
        created = self.store.create("Review", {})
        self.assertTrue(self.store.delete(created["id"]))
        self.assertFalse(self.store.delete(created["id"]))
        with self.assertRaises(KeyError):
            self.store.save(created["id"], created["revision"], {})
        self.assertIsNone(self.store.get(created["id"]))


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name).resolve()
        self.media = self.root / "media"
        self.media.mkdir()
        self.store = ReviewSessionStore(self.root / "review_sessions.db")
        for patcher in (mock.patch.object(main, "_review_store", self.store),
                        mock.patch.object(main, "_AMM_NATIVE", False),
                        mock.patch.object(main, "ALLOWED_ROOTS", frozenset({self.media}))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = SettledClient(main.app)

    def tearDown(self):
        self.store.close()
        self.directory.cleanup()

    def file(self, name: str, content: bytes) -> Path:
        path = self.media / name
        path.write_bytes(content)
        return path

    def test_changed_missing_and_outside_files_lose_their_saved_decisions(self):
        kept = self.file("kept.mp4", b"a" * 64)
        replaced = self.file("replaced.mp4", b"b" * 64)
        removed = self.file("removed.mp4", b"c" * 64)
        outside = self.root / "outside.mp4"
        outside.write_bytes(b"d" * 64)
        entries = [scanned(kept), scanned(replaced), scanned(removed), scanned(outside)]
        created = self.client.post("/api/review-sessions", json={"name": "Inbox", "state": review_with(entries)}).json()

        time.sleep(0.01)
        replaced.write_bytes(b"e" * 64)            # same size, new content and time
        removed.unlink()
        looked_at = []
        real_check = main._changed_since_scan
        with mock.patch.object(main, "_changed_since_scan",
                               side_effect=lambda entry, path: looked_at.append(str(path)) or real_check(entry, path)):
            restored = self.client.get(f"/api/review-sessions/{created['id']}").json()
        self.assertEqual(sorted(restored["stale"]), sorted([str(replaced), str(removed), str(outside)]))
        self.assertNotIn(str(outside), looked_at, "a path outside the media folders is never examined")
        self.assertEqual(restored["state"]["matched_results"][0]["match"]["title"], "Scene 0")

    def test_a_conflicting_save_answers_409_with_the_current_revision(self):
        created = self.client.post("/api/review-sessions", json={"name": "R", "state": review_with([])}).json()
        first = self.client.put(f"/api/review-sessions/{created['id']}",
                                json={"revision": created["revision"], "state": review_with([])})
        self.assertEqual(first.status_code, 200)
        second = self.client.put(f"/api/review-sessions/{created['id']}",
                                 json={"revision": created["revision"], "state": review_with([])})
        self.assertEqual(second.status_code, 409)
        self.assertEqual(second.json()["detail"]["code"], main.REVIEW_CONFLICT_CODE)
        self.assertEqual(second.json()["detail"]["current"]["revision"], first.json()["revision"])

    def test_unknown_malformed_and_oversized_reviews_are_refused(self):
        self.assertEqual(self.client.get(f"/api/review-sessions/{'0' * 32}").status_code, 404)
        self.assertEqual(self.client.get("/api/review-sessions/..%2F..%2Fetc").status_code, 404)
        self.assertEqual(self.client.delete("/api/review-sessions/short").status_code, 400)
        with mock.patch.object(main, "_REVIEW_STATE_MAX_BYTES", 10):
            response = self.client.post("/api/review-sessions", json={"name": "R", "state": review_with([])})
        self.assertEqual(response.status_code, 413)
        self.assertEqual(self.client.get("/api/review-sessions").json()["sessions"], [])

    def test_picked_scan_paths_come_back_whole(self):
        """A08: a review keeps the picked paths as a list, so a folder named "x," stays one."""
        state = {**review_with([]), "scan_paths": [str(self.media / "x,"), str(self.media / "Ann, Bea.mp4")]}
        created = self.client.post("/api/review-sessions", json={"name": "R", "state": state}).json()
        restored = self.client.get(f"/api/review-sessions/{created['id']}").json()
        self.assertEqual(restored["state"]["scan_paths"], state["scan_paths"])

    def test_without_a_store_the_feature_says_so(self):
        with mock.patch.object(main, "_review_store", None):
            self.assertEqual(self.client.get("/api/review-sessions").status_code, 503)


if __name__ == "__main__":
    unittest.main()
