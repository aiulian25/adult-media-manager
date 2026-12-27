"""Watched folders feed a review inbox only with files that have finished arriving (R02)."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-watch-"))
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

import app.core.watchers as watchers
import app.main as main
from app.core.watchers import STATUS_PAUSED, STATUS_TRUNCATED, STATUS_UNAVAILABLE, STATUS_WATCHING, WatchStore
from tests.settled_client import SettledClient

STABLE = 60.0
VIDEO = (".mp4", ".mkv")


def is_video(path: Path) -> bool:
    return path.suffix.lower() in VIDEO


class Folder(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.base = Path(self.directory.name).resolve()
        self.root = self.base / "downloads"
        self.root.mkdir()
        self.database = self.base / "watch.db"
        self.store = WatchStore(self.database)
        self.store.add_root(str(self.root), self.root.stat().st_dev, 0.0)
        self.organized: set[str] = set()

    def tearDown(self):
        self.store.close()
        self.directory.cleanup()

    def poll(self, now: float, max_files: int = 1000) -> str:
        root = next(r for r in self.store.roots() if r["path"] == str(self.root))
        return watchers.poll_root(self.store, root, is_media=is_video,
                                  organized=lambda paths: {p for p in paths if p in self.organized},
                                  now=now, stable_seconds=STABLE, max_files=max_files)

    def inbox(self) -> list[str]:
        return [Path(item["path"]).name for item in self.store.inbox()]


class AdmissionTest(Folder):
    def test_a_growing_download_waits_until_it_stops_changing(self):
        growing = self.root / "scene.mp4"
        growing.write_bytes(b"x" * 10)
        self.poll(0)
        with growing.open("ab") as stream:
            stream.write(b"x" * 10)
        self.poll(50)
        self.poll(100)
        self.assertEqual(self.inbox(), [], "50 s unchanged is not yet stable")
        self.poll(111)
        self.assertEqual(self.inbox(), ["scene.mp4"])

    def test_seeing_a_file_again_keeps_one_entry(self):
        (self.root / "a.mkv").write_bytes(b"a")
        for now in range(0, 1000, 30):
            self.poll(now)
        self.assertEqual(self.inbox(), ["a.mkv"])

    def test_the_inbox_survives_a_restart_and_a_claim_sticks(self):
        (self.root / "a.mp4").write_bytes(b"a")
        (self.root / "b.mp4").write_bytes(b"b")
        self.poll(0)
        self.poll(STABLE)
        self.store.close()
        self.store = WatchStore(self.database)
        self.assertEqual(sorted(self.inbox()), ["a.mp4", "b.mp4"])
        self.assertEqual(self.store.claim([str(self.root / "a.mp4")], STABLE + 1), 1)
        self.store.close()
        self.store = WatchStore(self.database)
        self.poll(STABLE * 3)
        self.assertEqual(self.inbox(), ["b.mp4"])

    def test_only_visible_media_counts(self):
        (self.root / "notes.txt").write_text("x")
        (self.root / ".partial.mp4").write_bytes(b"x")
        hidden = self.root / ".hidden"
        hidden.mkdir()
        (hidden / "inside.mp4").write_bytes(b"x")
        nested = self.root / "season"
        nested.mkdir()
        (nested / "episode.mkv").write_bytes(b"x")
        self.poll(0)
        self.poll(STABLE)
        self.assertEqual(self.inbox(), ["episode.mkv"])

    def test_files_the_app_organized_are_not_arrivals(self):
        (self.root / "renamed by amm.mp4").write_bytes(b"x")
        self.organized.add(str(self.root / "renamed by amm.mp4"))
        self.poll(0)
        self.poll(STABLE)
        self.assertEqual(self.inbox(), [])


class IdentityTest(Folder):
    def test_a_rename_inside_the_folder_is_the_same_entry(self):
        (self.root / "download.part.mp4").write_bytes(b"a" * 5)
        self.poll(0)
        self.poll(STABLE)
        os.rename(self.root / "download.part.mp4", self.root / "download.mp4")
        self.poll(STABLE + 30)
        self.assertEqual(self.inbox(), ["download.mp4"], "no new wait, no second entry")

    def test_a_replaced_file_comes_back_once_stable(self):
        video = self.root / "a.mp4"
        video.write_bytes(b"a")
        self.poll(0)
        self.poll(STABLE)
        self.store.claim([str(video)], STABLE)
        video.unlink()
        video.write_bytes(b"new version")
        self.poll(STABLE * 2)
        self.assertEqual(self.inbox(), [])
        self.poll(STABLE * 3)
        self.assertEqual(self.inbox(), ["a.mp4"])

    def test_a_deleted_file_leaves_the_inbox(self):
        (self.root / "a.mp4").write_bytes(b"a")
        self.poll(0)
        self.poll(STABLE)
        (self.root / "a.mp4").unlink()
        self.poll(STABLE * 2)
        self.assertEqual(self.inbox(), [])


class UnavailableTest(Folder):
    def setUp(self):
        super().setUp()
        for name in ("a.mp4", "b.mp4"):
            (self.root / name).write_bytes(name.encode())
        self.poll(0)
        self.poll(STABLE)

    def test_a_disconnected_share_keeps_its_inbox(self):
        with mock.patch.object(watchers, "root_device", return_value=-1):   # the bare mount point
            self.assertEqual(self.poll(STABLE * 2), STATUS_UNAVAILABLE)
        self.assertEqual(sorted(self.inbox()), ["a.mp4", "b.mp4"])
        self.assertEqual(self.store.roots()[0]["status"], STATUS_UNAVAILABLE)
        self.assertEqual(self.poll(STABLE * 3), STATUS_WATCHING, "back once it is reconnected")

    def test_a_missing_folder_keeps_its_inbox(self):
        hidden_away = self.base / "elsewhere"
        self.root.rename(hidden_away)
        self.assertEqual(self.poll(STABLE * 2), STATUS_UNAVAILABLE)
        self.assertEqual(sorted(self.inbox()), ["a.mp4", "b.mp4"])

    def test_a_walk_cut_short_forgets_nothing(self):
        self.assertEqual(self.poll(STABLE * 2, max_files=1), STATUS_TRUNCATED)
        self.assertEqual(sorted(self.inbox()), ["a.mp4", "b.mp4"])

    def test_a_folder_bigger_than_one_poll_is_seen_a_slice_at_a_time(self):
        nested = self.root / "later"
        nested.mkdir()
        for name in ("c.mp4", "d.mp4", "e.mp4"):
            (nested / name).write_bytes(b"later")
        at = STABLE * 2
        for _poll in range(3):
            at += 1
            self.assertEqual(self.poll(at, max_files=2), STATUS_TRUNCATED)
        for _poll in range(3):
            at += STABLE
            self.poll(at, max_files=2)
        self.assertEqual(sorted(self.inbox()), ["a.mp4", "b.mp4", "c.mp4", "d.mp4", "e.mp4"],
                         "the files past the cap reach the inbox too")

    def test_a_slice_never_decides_that_a_file_is_gone(self):
        for name in ("c.mp4", "d.mp4"):
            (self.root / name).write_bytes(b"later")
        at = STABLE * 2
        for _poll in range(6):
            at += STABLE
            self.poll(at, max_files=2)
        self.assertEqual(sorted(self.inbox()), ["a.mp4", "b.mp4", "c.mp4", "d.mp4"])

    def test_a_folder_that_fits_again_is_watched_whole_again(self):
        self.assertEqual(self.poll(STABLE * 2, max_files=1), STATUS_TRUNCATED)
        (self.root / "a.mp4").unlink()
        self.assertEqual(self.poll(STABLE * 3, max_files=1), STATUS_TRUNCATED, "the rest of the round")
        self.assertEqual(self.poll(STABLE * 4), STATUS_WATCHING)
        self.assertEqual(self.inbox(), ["b.mp4"], "and a whole walk can tell that a file is gone")

    def test_a_paused_folder_is_left_alone(self):
        self.store.set_paused(str(self.root), True)
        (self.root / "a.mp4").unlink()
        self.assertEqual(self.poll(STABLE * 2), STATUS_PAUSED)
        self.assertEqual(sorted(self.inbox()), ["a.mp4", "b.mp4"])


class SubfolderMemoryTest(Folder):
    """A subfolder nothing has happened in is not looked at file by file again."""

    def setUp(self):
        super().setUp()
        self.looked_at: list[str] = []
        real_version = watchers._file_version

        def counted(path):
            self.looked_at.append(path.name)
            return real_version(path)

        patcher = mock.patch.object(watchers, "_file_version", counted)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.old = self.root / "old"
        self.old.mkdir()
        for name in ("a.mp4", "b.mp4"):
            (self.old / name).write_bytes(name.encode())
        self.at = 0
        self.poll_on()
        self.poll_on()
        self.store.claim([str(self.old / "a.mp4"), str(self.old / "b.mp4")], self.at)

    def poll_on(self, max_files: int = 1000) -> list[str]:
        """One more poll, a stable period later; the files it looked at."""
        self.at += STABLE
        self.looked_at.clear()
        self.status = self.poll(self.at, max_files=max_files)
        return sorted(self.looked_at)

    def rewrite_in_place(self, path: Path, content: bytes) -> None:
        folder_times = path.parent.stat()
        with path.open("r+b") as stream:
            stream.write(content)
        self.assertEqual(path.parent.stat().st_mtime_ns, folder_times.st_mtime_ns, "the folder itself did not change")

    def test_reviewed_files_in_a_quiet_subfolder_are_not_looked_at(self):
        self.assertEqual(self.poll_on(), [])
        self.assertEqual(self.poll_on(), [])

    def test_only_the_subfolder_that_changed_is_looked_at(self):
        new = self.root / "new"
        new.mkdir()
        (new / "c.mp4").write_bytes(b"c")
        self.assertEqual(self.poll_on(), ["c.mp4"])
        self.poll_on()
        self.assertEqual(self.inbox(), ["c.mp4"])

    def test_a_file_added_to_a_quiet_subfolder_is_seen_at_once(self):
        (self.old / "c.mp4").write_bytes(b"c")
        self.assertEqual(self.poll_on(), ["a.mp4", "b.mp4", "c.mp4"])
        self.poll_on()
        self.assertEqual(self.inbox(), ["c.mp4"])

    def test_a_file_replaced_under_the_same_name_is_seen_at_once(self):
        self.replace(self.old / "a.mp4", b"a new version")
        self.assertIn("a.mp4", self.poll_on())
        self.poll_on()
        self.assertEqual(self.inbox(), ["a.mp4"])

    def test_a_removed_file_is_forgotten(self):
        (self.old / "c.mp4").write_bytes(b"c")
        self.poll_on()
        self.poll_on()
        (self.old / "c.mp4").unlink()
        self.poll_on()
        self.assertEqual(self.inbox(), [])

    def test_a_file_still_arriving_is_looked_at_on_every_poll(self):
        growing = self.root / "new" / "c.mp4"
        growing.parent.mkdir()
        growing.write_bytes(b"c")
        for _poll in range(4):
            self.at -= STABLE - 10
            self.assertEqual(self.poll_on(), ["c.mp4"])
            self.rewrite_in_place(growing, b"more")
        self.assertEqual(self.inbox(), [], "it never held still for a whole stable period")

    def test_a_file_waiting_in_the_inbox_is_looked_at_on_every_poll(self):
        waiting = self.old / "c.mp4"
        waiting.write_bytes(b"c")
        self.poll_on()
        self.poll_on()
        self.assertEqual(self.poll_on(), ["c.mp4"], "the subfolder has settled, the inbox file is still checked")
        self.rewrite_in_place(waiting, b"changed while waiting")
        self.poll_on()
        self.assertEqual(self.inbox(), [], "rewritten in place: it leaves the inbox at the next poll")
        self.poll_on()
        self.assertEqual(self.inbox(), ["c.mp4"])
        self.store.claim([str(waiting)], self.at)
        self.assertEqual(self.poll_on(), [])
        self.assertEqual(self.inbox(), [], "and the version remembered for it is the new one")

    def test_a_reviewed_file_rewritten_in_place_is_found_by_the_full_look(self):
        self.rewrite_in_place(self.old / "a.mp4", b"z")
        polls = 0
        while "a.mp4" not in self.poll_on():
            polls += 1
            self.assertLess(polls, watchers.RECONCILE_EVERY_POLLS, "a full look comes round")
        self.assertGreater(polls, 0, "not before the full look")
        self.poll_on()
        self.assertEqual(self.inbox(), ["a.mp4"])

    def test_remembered_files_do_not_count_against_the_cap(self):
        self.assertEqual(self.poll_on(max_files=1), [])
        self.assertEqual(self.status, STATUS_WATCHING, "so a big quiet folder is walked whole")

    def test_a_subfolder_cut_short_is_not_remembered(self):
        new = self.root / "new"
        new.mkdir()
        for name in ("c.mp4", "d.mp4", "e.mp4"):
            (new / name).write_bytes(b"new")
            self.organized.add(str(new / name))
        seen = [self.poll_on(max_files=2) for _poll in range(4)]
        self.assertEqual(seen[:2], [["c.mp4", "d.mp4"], ["e.mp4"]])
        self.assertEqual(seen[2:], [["c.mp4", "d.mp4"], ["e.mp4"]])

    def stale_folder_times(self):
        """From here on the subfolders report the times they have now, whatever happens in them."""
        frozen = {str(folder): watchers._folder_signature(str(folder)) for folder in (self.root, self.old)}
        patcher = mock.patch.object(watchers, "_folder_signature", lambda directory: frozen[directory])
        patcher.start()
        self.addCleanup(patcher.stop)

    def replace(self, path: Path, content: bytes) -> None:
        replacement = self.base / "replacement.mp4"
        replacement.write_bytes(content)
        os.replace(replacement, path)

    def test_a_new_file_is_seen_even_when_the_folder_times_are_stale(self):
        self.stale_folder_times()
        (self.old / "c.mp4").write_bytes(b"c")
        self.assertEqual(self.poll_on(), ["a.mp4", "b.mp4", "c.mp4"])

    def test_a_subfolder_is_trusted_only_after_holding_still_for_a_stable_period(self):
        """A change in the same clock tick as a look leaves the folder's times as they were."""
        (self.old / "c.mp4").write_bytes(b"c")
        self.poll_on()
        self.stale_folder_times()
        step = STABLE // 6
        for number in range(8):
            self.replace(self.old / "a.mp4", b"version %d" % number)
            self.at -= STABLE - step
            self.assertIn("a.mp4", self.poll_on(), f"{(number + 1) * step} s after the folder was first looked at")

    def test_a_folder_no_longer_watched_is_not_remembered(self):
        memory = self.store.memory(str(self.root))
        self.store.remove_root(str(self.root))
        self.assertIsNot(self.store.memory(str(self.root)), memory)


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        base = Path(self.directory.name).resolve()
        self.media = base / "media"
        self.root = self.media / "downloads"
        self.root.mkdir(parents=True)
        self.outside = base / "outside"
        self.outside.mkdir()
        self.store = WatchStore(base / "watch.db")
        for patcher in (mock.patch.object(main, "_watch_store", self.store),
                        mock.patch.object(main, "_AMM_NATIVE", False),
                        mock.patch.object(main, "ALLOWED_ROOTS", frozenset({self.media})),
                        mock.patch.object(main, "_WATCH_STABLE_SECONDS", 0)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = SettledClient(main.app)

    def tearDown(self):
        self.store.close()
        self.directory.cleanup()

    def test_folders_outside_the_media_roots_are_refused(self):
        self.assertEqual(self.client.post("/api/watch/roots", json={"path": str(self.outside)}).status_code, 403)
        self.assertEqual(self.client.post("/api/watch/roots", json={"path": str(self.root / "missing")}).status_code, 400)
        self.assertEqual(self.client.get("/api/watch").json(), {"roots": [], "inbox": 0})

    def test_watch_review_and_stop_watching(self):
        video = self.root / "a.mp4"
        video.write_bytes(b"a")
        added = self.client.post("/api/watch/roots", json={"path": str(self.root)}).json()
        self.assertEqual([(r["path"], r["status"]) for r in added["roots"]], [(str(self.root), STATUS_WATCHING)])
        self.assertNotIn("device", added["roots"][0])
        main._poll_watched_folders()                       # the second look admits it
        self.assertEqual(self.client.get("/api/watch").json()["inbox"], 1)
        items = self.client.get("/api/watch/inbox").json()["items"]
        self.assertEqual([item["path"] for item in items], [str(video)])

        paused = self.client.post("/api/watch/roots/pause", json={"path": str(self.root), "paused": True}).json()
        self.assertEqual(paused["roots"][0]["status"], STATUS_PAUSED)
        self.assertEqual(self.client.post("/api/watch/inbox/claim", json={"paths": [str(video)]}).json(), {"claimed": 1})
        self.assertEqual(self.client.get("/api/watch").json()["inbox"], 0)

        self.client.post("/api/watch/roots/remove", json={"path": str(self.root)})
        self.assertEqual(self.client.get("/api/watch").json(), {"roots": [], "inbox": 0})
        self.assertTrue(video.exists(), "stopping a watch never touches the files")
        self.assertEqual(self.client.post("/api/watch/roots/remove", json={"path": str(self.root)}).status_code, 404)

    def test_a_folder_planted_outside_the_media_roots_is_never_walked(self):
        """S3: roots are checked when added, but a restored archive can carry its own."""
        (self.outside / "private.mp4").write_bytes(b"a")
        self.store.add_root(str(self.outside), self.outside.stat().st_dev, 0.0)
        main._poll_watched_folders()
        main._poll_watched_folders()                       # the second look would admit it
        self.assertEqual(self.client.get("/api/watch/inbox").json()["items"], [])

    def test_without_a_store_the_feature_says_so(self):
        with mock.patch.object(main, "_watch_store", None):
            self.assertEqual(self.client.get("/api/watch").status_code, 503)


if __name__ == "__main__":
    unittest.main()
