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

    def test_a_slash_in_provider_text_is_part_of_the_name(self):
        """A02: only a "/" written in the template makes a folder."""
        for title, name in (("24/7 Party", "Ann - 24-7 Party (Studio).mp4"),
                            ("Part 1/2", "Ann - Part 1-2 (Studio).mp4"),
                            ("../../etc/passwd", "Ann - ..-..-etc-passwd (Studio).mp4")):
            with self.subTest(title=title):
                path = build_new_path(self.original, "{performer} - {scene} ({site})",
                                      {"scene": title, "site": "Studio", "performers": ["Ann"]})
                self.assertEqual(path, self.original.parent / name)
        self.assertEqual(build_new_path(self.original, "{site}/{scene}", {"site": "AC/DC", "scene": "Live"}),
                         Path("/media/AC-DC/Live.mp4"), "the template's own slash still makes the folder")

    def test_a_date_with_a_time_names_the_day(self):
        """A03: {date} and its parts ignore a time the provider sent along."""
        path = build_new_path(self.original, "{date} {day} {scene}", {"scene": "S", "date": "2023-07-28T10:00:00"})
        self.assertEqual(path.name, "2023-07-28 28 S.mp4")

    def test_provider_text_keeps_its_own_punctuation(self):
        """A05: only separators that empty variables leave behind are tidied."""
        name = lambda template, **bindings: build_new_path(self.original, template, bindings).name  # noqa: E731
        self.assertEqual(name("{performer} - {scene} ({site})", performers=["Ann"], scene="Wait... A -- B", site=""),
                         "Ann - Wait... A -- B.mp4")
        self.assertEqual(name("{site}.{code}.{scene}", site="Site", code="", scene="Scene"), "Site.Scene.mp4")
        self.assertEqual(name("{performer} - {site} - {scene}", performers=["Ann"], site="", scene="S"), "Ann - S.mp4")

    def test_invisible_formatting_characters_are_removed(self):
        """A06: bidirectional controls, zero-width spaces and the like disguise a name."""
        for scene, shown in (("harmless\u202egpj.exe", "harmlessgpj.exe"), ("Ann\u200bBea", "AnnBea"),
                             ("\ufeffScene", "Scene"), ("Sce\u00adne", "Scene")):
            with self.subTest(scene=repr(scene)):
                self.assertEqual(build_new_path(self.original, "{scene}", {"scene": scene}).name, f"{shown}.mp4")

    def test_joiners_that_emoji_and_scripts_need_are_kept(self):
        for scene in ("Couple \U0001F469\u200d\u2764\ufe0f\u200d\U0001F468", "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645",
                      "Flag \U0001F3F4\U000E0067\U000E0062\U000E0073\U000E0063\U000E0074\U000E007F"):
            with self.subTest(scene=repr(scene)):
                self.assertEqual(build_new_path(self.original, "{scene}", {"scene": scene}).name, f"{scene}.mp4")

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


class PreviewNamesLimitTest(Library):
    """The endpoint decides how many rows it names and which paths it will name at all;
    the page asks again for what is left, it does not get to raise the limit."""

    def names(self, operations):
        return self.client.post("/api/preview-names", json={
            "operations": operations, "template": "{scene}", "flat": True}).json()

    def test_one_request_names_five_hundred_rows_and_no_more(self):
        answer = self.names([self.operation("{scene}")] * 2000)
        self.assertEqual((len(answer["names"]), len(answer["same"])), (500, 500))
        self.assertEqual(len(self.names([self.operation("{scene}")] * 500)["names"]), 500)
        self.assertEqual(len(self.names([self.operation("{scene}")] * 3)["names"]), 3)

    def test_a_row_it_will_not_name_is_empty_and_the_others_are_named(self):
        allowed = self.operation("{scene}")
        outside = {**allowed, "old_path": str(self.media.parent / "elsewhere" / "secret.mp4")}
        relative = {**allowed, "old_path": "relative.mp4"}
        answer = self.names([allowed, outside, relative, allowed])
        self.assertEqual(answer["names"], ["Scene Title.mp4", None, None, "Scene Title.mp4"])
        self.assertEqual(answer["same"][1:3], [None, None])


if __name__ == "__main__":
    unittest.main()
