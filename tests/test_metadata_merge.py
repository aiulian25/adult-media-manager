"""Per-field choices and locks survive a re-match and reach name, NFO and tags alike (R05)."""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-merge-"))
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

import app.main as main
from app.core import metadata_merge
from app.core.metadata_merge import HISTORY_KEPT, SOURCE_MANUAL, apply, record_choices
from tests.settled_client import SettledClient

STASH = {"id": "s-1", "title": "The Right Title", "release_date": "2021-01-01", "site": "Studio",
         "performers": ["Ann", "Bea"], "tags": ["a"], "description": "Stash text"}
TPDB = {"id": "t-9", "title": "the wrong title", "release_date": "2021-03-14", "site": "Studio",
        "performers": ["Bea", "Ann", "Cid"], "tags": ["b"], "description": "TPDB text"}
CHOSEN = {"title": {"source": "stashdb", "locked": False},
          "release_date": {"source": "tpdb", "locked": False},
          "performers": {"source": "stashdb", "locked": True}}


def accepted_from(scenes_by_field: dict) -> dict:
    return {field: scene[field] for field, scene in scenes_by_field.items()}


class MergeTest(unittest.TestCase):
    def chosen_record(self):
        accepted = accepted_from({"title": STASH, "release_date": TPDB, "performers": STASH})
        return record_choices(None, CHOSEN, {"stashdb": STASH, "tpdb": TPDB}, accepted, now=1.0)

    def test_title_from_one_date_from_the_other_and_locked_performers_survive_a_rematch(self):
        record = self.chosen_record()
        refreshed = {**TPDB, "title": "still wrong", "release_date": "2021-03-15", "performers": ["Zed"]}
        merged, record, sources = apply(refreshed, "tpdb", record, now=2.0)
        self.assertEqual(merged["title"], "The Right Title", "title keeps following StashDB")
        self.assertEqual(merged["release_date"], "2021-03-15", "the date follows TPDB's correction")
        self.assertEqual(merged["performers"], ["Ann", "Bea"], "locked")
        self.assertEqual(merged["tags"], ["b"], "an unchosen field is the match's own")
        self.assertEqual((merged["id"], merged.get("source")), ("t-9", None), "the scene the match points at is unchanged")
        self.assertEqual({field: (s["source"], s["locked"]) for field, s in sources.items()},
                         {"title": ("stashdb", False), "release_date": ("tpdb", False), "performers": ("stashdb", True)})
        self.assertEqual(sources["performers"]["offered"], ["Zed"], "what the source says now is kept for the diff")
        self.assertEqual(record["history"]["release_date"][-1], {"value": "2021-03-15", "source": "tpdb", "at": 2.0})

        renamed_by_stash = {**STASH, "title": "The Right Title (4K)", "performers": ["Ann", "Bea", "Dee"]}
        merged, record, _ = apply(renamed_by_stash, "stashdb", record, now=3.0)
        self.assertEqual(merged["title"], "The Right Title (4K)")
        self.assertEqual(merged["release_date"], "2021-03-15", "the value TPDB gave last time")
        self.assertEqual(merged["performers"], ["Ann", "Bea"], "a lock holds against its own source too")

    def test_a_value_its_source_never_gave_is_the_users_own(self):
        record = record_choices(None, {"title": {"source": "tpdb", "locked": False}}, {"tpdb": TPDB},
                                {"title": "Typed By Hand"}, now=1.0)
        self.assertEqual(record["choices"]["title"]["source"], SOURCE_MANUAL)
        self.assertTrue(record["choices"]["title"]["locked"])
        merged, _, _ = apply({**TPDB, "title": "anything"}, "tpdb", record, now=2.0)
        self.assertEqual(merged["title"], "Typed By Hand")

    def test_a_missing_value_and_an_empty_saved_one_agree(self):
        record = record_choices(None, {"site": {"source": "tpdb", "locked": False}},
                                {"tpdb": {**TPDB, "site": None}}, {"site": ""}, now=1.0)
        self.assertEqual(record["choices"]["site"]["source"], "tpdb")

    def test_files_nobody_chose_for_are_untouched(self):
        self.assertEqual(apply(TPDB, "tpdb", None, now=1.0), (TPDB, None, {}))
        self.assertIsNone(record_choices(None, {}, {"tpdb": TPDB}, {}, now=1.0))

    def test_unchoosing_a_field_lets_it_follow_the_match_again(self):
        record = self.chosen_record()
        record = record_choices(record, {"performers": CHOSEN["performers"]}, {}, {"performers": ["Ann", "Bea"]}, now=2.0)
        merged, _, sources = apply(TPDB, "tpdb", record, now=3.0)
        self.assertEqual(merged["title"], TPDB["title"])
        self.assertEqual(list(sources), ["performers"])

    def test_history_is_bounded(self):
        record = record_choices(None, {"title": {"source": "tpdb", "locked": False}}, {"tpdb": TPDB},
                                {"title": TPDB["title"]}, now=0.0)
        for step in range(1, HISTORY_KEPT * 2):
            _, record, _ = apply({**TPDB, "title": f"Title {step}"}, "tpdb", record, now=float(step))
        self.assertEqual(len(record["history"]["title"]), HISTORY_KEPT)
        self.assertEqual(record["history"]["title"][-1]["value"], f"Title {HISTORY_KEPT * 2 - 1}")


class FlowTest(unittest.TestCase):
    """The real API: an editor save records choices; a re-match and a rename use them."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.media = Path(self.directory.name).resolve() / "media"
        self.media.mkdir()
        self.video = self.media / "clip.mp4"
        self.video.write_bytes(os.urandom(256 * 1024))
        self.oshash = main.compute_oshash(self.video)
        self.field_store = main._JsonStore(Path(self.directory.name) / "field_choices.json", dict)
        self.match_cache = main._JsonStore(Path(self.directory.name) / "match_cache.json", dict)
        for patcher in (mock.patch.object(main, "_field_store", self.field_store),
                        mock.patch.object(main, "_match_cache_store", self.match_cache),
                        mock.patch.object(main, "_AMM_NATIVE", False),
                        mock.patch.object(main, "ALLOWED_ROOTS", frozenset({self.media}))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = SettledClient(main.app)

    def tearDown(self):
        self.directory.cleanup()

    def save_with_choices(self, choices):
        response = self.client.post("/api/save-manual-metadata", json={
            "file_path": str(self.video), "title": STASH["title"], "site": "Studio",
            "performers": STASH["performers"], "release_date": TPDB["release_date"], "tags": ["b"],
            "description": "", "scene_id": TPDB["id"], "source": "tpdb", "embed_mode": "nfo_only",
            "field_choices": choices, "sources": {"stashdb": STASH, "tpdb": TPDB}})
        self.assertEqual(response.status_code, 200, response.text)

    def rematch(self, scene) -> dict:
        file_data = {"path": str(self.video), "filename": self.video.name, "oshash": self.oshash}

        async def provider():
            return {"original": file_data, "match": dict(scene), "confidence": 80, "alternatives": []}

        return asyncio.run(main._cached_match(file_data, provider, True, "tpdb", {}))

    def test_choices_survive_a_rematch_and_name_nfo_and_tags_agree(self):
        self.save_with_choices(CHOSEN)
        stored = self.client.get(f"/api/field-choices/{self.oshash}").json()
        self.assertEqual(stored["choices"]["performers"]["locked"], True)
        self.assertEqual(sorted(stored["snapshots"]), ["stashdb", "tpdb"])

        updates = {}
        result = self.rematch({**TPDB, "performers": ["Zed"]})
        self.assertEqual((result["match"]["title"], result["match"]["performers"]), (STASH["title"], STASH["performers"]))
        self.assertEqual(result["field_sources"]["title"]["source"], "stashdb")
        file_data = result["original"]

        async def provider():
            return {"original": file_data, "match": {**TPDB, "performers": ["Zed"]}, "confidence": 80}
        asyncio.run(main._cached_match(file_data, provider, True, "tpdb", updates))
        self.assertEqual(updates[self.oshash]["scene"]["performers"], ["Zed"], "the cache keeps the provider's own scene")

        embedded = []

        async def capture(path, meta, mode, **_):
            embedded.append(meta)
            return True, ""

        with mock.patch.object(main, "_embed_for_mode", side_effect=capture), \
                mock.patch.object(main, "_container_write_problem", return_value=None):
            response = self.client.post("/api/rename", json={
                "action": "move", "embed_mode": "embed",
                "operations": [{"old_path": str(self.video), "template": "{performers} - {scene} ({date})",
                                "flat": True, "scene_data": result["match"], "file_data": file_data}]})
        renamed = Path(response.json()["results"][0]["new_path"])
        self.assertEqual(renamed.name, "Ann, Bea - The Right Title (2021-03-14).mp4")
        nfo = renamed.with_suffix(".nfo").read_text()
        for value in (STASH["title"], TPDB["release_date"], "<name>Ann</name>", "<name>Bea</name>"):
            self.assertIn(value, nfo)
        self.assertNotIn("Zed", nfo)
        self.assertEqual((embedded[0]["title"], embedded[0]["release_date"], embedded[0]["performers"]),
                         (STASH["title"], TPDB["release_date"], STASH["performers"]))

    def test_a_save_from_an_older_page_keeps_the_recorded_choices(self):
        self.save_with_choices(CHOSEN)
        response = self.client.post("/api/save-manual-metadata", json={
            "file_path": str(self.video), "title": "Older Page", "performers": [], "embed_mode": "nfo_only"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(sorted(self.client.get(f"/api/field-choices/{self.oshash}").json()["choices"]),
                         ["performers", "release_date", "title"])

    def test_a_choice_follows_the_file_when_an_embed_rewrites_it(self):
        self.save_with_choices(CHOSEN)
        main._match_cache_rekey(self.oshash, "f" * 16, delete_old=True)
        self.field_store.flush()
        self.assertIn("f" * 16, self.field_store.get())
        self.assertNotIn(self.oshash, self.field_store.get())

    def test_unknown_fields_sources_and_hashes_are_refused(self):
        bad = {"file_path": str(self.video), "title": "x", "embed_mode": "nfo_only"}
        self.assertEqual(self.client.post("/api/save-manual-metadata", json={
            **bad, "field_choices": {"quality": {"source": "tpdb"}}}).status_code, 422)
        self.assertEqual(self.client.post("/api/save-manual-metadata", json={
            **bad, "field_choices": {"title": {"source": "imdb"}}}).status_code, 422)
        self.assertEqual(self.client.post("/api/save-manual-metadata", json={
            **bad, "sources": {"imdb": {}}}).status_code, 422)
        self.assertEqual(self.client.get("/api/field-choices/..%2Fsecret").status_code, 404)
        self.assertEqual(self.client.get("/api/field-choices/NOT-HEX").status_code, 400)
        self.assertEqual(self.client.get(f"/api/field-choices/{'0' * 16}").json(),
                         {"choices": {}, "snapshots": {}, "history": {}})


if __name__ == "__main__":
    unittest.main()
