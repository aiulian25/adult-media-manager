"""The name a preview shows is the name a rename uses, and an unusable one is refused (F18)."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-plans-"))
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

import app.main as main
from app.core.formatter import UnusableName, build_new_path
from tests.settled_client import SettledClient

SCENE = {"title": "Scene Title", "site": "Studio", "performers": ["Ann", "Bea", "Cid", "Dee"]}
NO_DATA = {"site": "", "scene": "", "performers": ""}
UNUSABLE_TEMPLATES = {
    "every character is unusable": ("***", NO_DATA),
    "the file-name part is empty, though its folder is not": ("{site}/{scene}", {**NO_DATA, "site": "Studio"}),
    "the blank variables' separators collapse away": ("{performers} - {scene}", NO_DATA),
    "only a symbol is left": ("{scene} ~ {site}", NO_DATA),
}


class FormatterTest(unittest.TestCase):
    original = Path("/media/old.mp4")

    def test_unusable_names_are_refused_not_invented(self):
        for case, (template, bindings) in UNUSABLE_TEMPLATES.items():
            with self.subTest(case), self.assertRaises(UnusableName):
                build_new_path(self.original, template, bindings)

    def test_the_same_inputs_always_give_the_same_name(self):
        bindings = {"site": "Studio", "scene": "Title"}
        self.assertEqual(build_new_path(self.original, "{site}/{scene}", bindings),
                         build_new_path(self.original, "{site}/{scene}", bindings))

    def test_an_empty_folder_part_is_skipped_and_other_scripts_count(self):
        self.assertEqual(build_new_path(self.original, "{site}/{scene}", {"site": "", "scene": "Title"}),
                         Path("/media/Title.mp4"))
        self.assertEqual(build_new_path(self.original, "{scene}", {"scene": "日本語"}), Path("/media/日本語.mp4"))


class Library(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.media = Path(self.directory.name).resolve() / "media"
        self.media.mkdir()
        self.video = self.media / "clip.mp4"
        self.video.write_bytes(os.urandom(4096))
        for patcher in (mock.patch.object(main, "_AMM_NATIVE", False),
                        mock.patch.object(main, "ALLOWED_ROOTS", frozenset({self.media}))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = SettledClient(main.app)

    def tearDown(self):
        self.directory.cleanup()

    def operation(self, template, **overrides):
        return {"old_path": str(self.video), "template": template, "flat": True, "scene_data": SCENE,
                "file_data": {"path": str(self.video), "filename": self.video.name}, **overrides}

    def rename(self, template, action="test", **request):
        response = self.client.post("/api/rename", json={
            "action": action, "embed_mode": "nfo_only", "operations": [self.operation(template)], **request})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["results"][0]


class UnusableTemplateTest(Library):
    def test_the_preview_flags_it(self):
        preview = self.client.post("/api/preview-paths", json={"operations": [self.operation("***")]}).json()
        self.assertEqual((preview["previews"][0]["degenerate"], preview["previews"][0]["new_path"]), (True, None))

    def test_a_dry_run_and_a_move_refuse_it_and_nothing_changes(self):
        before = sorted(path.name for path in self.media.iterdir())
        for action in ("test", "move"):
            with self.subTest(action):
                row = self.rename("***", action)
                self.assertFalse(row["success"])
                self.assertIn("without a name", row["error"])
        self.assertEqual(sorted(path.name for path in self.media.iterdir()), before)

    def test_a_manual_save_keeps_the_metadata_and_says_why_it_did_not_rename(self):
        response = self.client.post("/api/save-manual-metadata", json={
            "file_path": str(self.video), "title": "", "embed_mode": "nfo_only",
            "rename": True, "template": "{scene}"}).json()
        self.assertIn("without a name", response["rename_note"])
        self.assertTrue(self.video.exists() and self.video.with_suffix(".nfo").exists())


class SamePlanTest(Library):
    def test_the_dry_run_uses_the_conflict_policy_the_rename_will(self):
        (self.media / "Scene Title.mp4").write_bytes(b"taken")
        for policy, expected in (("skip", "target_exists"), ("suffix", None)):
            with self.subTest(policy):
                preview = self.rename("{scene}", on_conflict=policy)
                self.assertEqual(preview.get("skipped"), expected)
        self.assertTrue(self.rename("{scene}", on_conflict="fail")["error"])

    def test_a_manual_save_caps_performers_like_every_preview(self):
        limit = 2
        names = self.client.post("/api/preview-names", json={
            "operations": [self.operation("{performers} - {scene}")], "template": "{performers} - {scene}",
            "flat": True, "performer_limit": limit}).json()["names"]
        self.client.post("/api/save-manual-metadata", json={
            "file_path": str(self.video), "title": SCENE["title"], "performers": SCENE["performers"],
            "embed_mode": "nfo_only", "rename": True, "template": "{performers} - {scene}", "flat": True,
            "performer_limit": limit})
        renamed = [path.name for path in self.media.iterdir() if path.suffix == ".mp4"]
        self.assertEqual(renamed, names, "the manual save gives the name the preview showed")


if __name__ == "__main__":
    unittest.main()
