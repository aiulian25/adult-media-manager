"""MKV tag merging (audit finding F28), with real mkvtoolnix where available.

    python -m unittest tests.test_tag_merge
"""

import asyncio
import os
import shutil
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-tags-test-"))
os.environ.setdefault("AMM_NATIVE", "1")
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

import app.main as main  # noqa: E402
from app.core.embedder import merge_mkv_tags_xml, plan_embed  # noqa: E402

METADATA = {"title": "New Title", "performers": ["Ada"], "site": "Site"}
REQUIRED_TOOLS = ("ffmpeg", "mkvpropedit", "mkvextract")
TOOLS_PRESENT = all(shutil.which(tool) for tool in REQUIRED_TOOLS)


def simple_tags(xml_text):
    """{(name, language): value} for every global Simple, ignoring nesting."""
    found = {}
    for tag in ET.fromstring(xml_text).findall("Tag"):
        for simple in tag.findall("Simple"):
            language = simple.findtext("TagLanguage") or simple.findtext("TagLanguageIETF") or "und"
            found[(simple.findtext("Name"), language)] = simple.findtext("String")
    return found


def tag_document(*simples, targets=""):
    body = "".join(
        f"<Simple><Name>{name}</Name><String>{value}</String>"
        + (f"<TagLanguage>{language}</TagLanguage>" if language else "") + "</Simple>"
        for name, value, language in simples)
    return f"<Tags><Tag><Targets>{targets}</Targets>{body}</Tag></Tags>"


class MergeTest(unittest.TestCase):
    def test_no_existing_tags_builds_fresh(self):
        tags = simple_tags(merge_mkv_tags_xml(None, METADATA))
        self.assertEqual(tags[("TITLE", "und")], "New Title")
        self.assertEqual(tags[("ARTIST", "und")], "Ada")

    def test_unknown_tags_are_preserved(self):
        existing = tag_document(("CUSTOM_RIP_NOTE", "keep me", None))
        tags = simple_tags(merge_mkv_tags_xml(existing, METADATA))
        self.assertEqual(tags[("CUSTOM_RIP_NOTE", "und")], "keep me")
        self.assertEqual(tags[("TITLE", "und")], "New Title")

    def test_known_tags_are_replaced_not_duplicated(self):
        existing = tag_document(("ARTIST", "Old", None), ("title", "Old lower", None))
        merged = merge_mkv_tags_xml(existing, METADATA)
        names = [simple.findtext("Name") for simple in ET.fromstring(merged).iter("Simple")]
        self.assertEqual(names.count("ARTIST"), 1)
        self.assertNotIn("title", names)
        self.assertEqual(simple_tags(merged)[("ARTIST", "und")], "Ada")

    def test_fields_without_a_new_value_keep_their_old_one(self):
        existing = tag_document(("COMMENT", "old comment", None))
        tags = simple_tags(merge_mkv_tags_xml(existing, METADATA))
        self.assertEqual(tags[("COMMENT", "und")], "old comment")

    def test_other_language_variants_are_preserved(self):
        existing = tag_document(("TITLE", "Titre", "fre"), ("TITLE", "Old", "eng"))
        tags = simple_tags(merge_mkv_tags_xml(existing, METADATA))
        self.assertEqual(tags[("TITLE", "fre")], "Titre")
        self.assertNotIn(("TITLE", "eng"), tags)
        self.assertEqual(tags[("TITLE", "und")], "New Title")

    def test_nested_values_stay_with_their_parent(self):
        existing = ("<Tags><Tag><Targets/><Simple><Name>PARENT</Name><String>p</String>"
                    "<Simple><Name>TITLE</Name><String>nested</String></Simple></Simple>"
                    "</Tag></Tags>")
        merged = merge_mkv_tags_xml(existing, METADATA)
        parent = next(simple for simple in ET.fromstring(merged).find("Tag").findall("Simple")
                      if simple.findtext("Name") == "PARENT")
        self.assertEqual(parent.find("Simple").findtext("String"), "nested")

    def test_tags_aimed_at_a_track_are_left_out_of_the_global_document(self):
        existing = tag_document(("BPS", "123", None),
                                targets="<TrackUID>42</TrackUID>")
        merged = merge_mkv_tags_xml(existing, METADATA)
        self.assertNotIn("TrackUID", merged)
        self.assertNotIn(("BPS", "und"), simple_tags(merged))

    def test_special_characters_are_escaped(self):
        merged = merge_mkv_tags_xml(None, {"title": 'A & B <"x">'})
        self.assertEqual(simple_tags(merged)[("TITLE", "und")], 'A & B <"x">')

    def test_malformed_existing_tags_raise_rather_than_overwrite(self):
        with self.assertRaises(ET.ParseError):
            merge_mkv_tags_xml("<Tags><Tag>", METADATA)


class PlanTest(unittest.TestCase):
    def test_smart_still_prefers_the_in_place_editor(self):
        self.assertEqual(plan_embed(".mkv", "smart", has_mkvpropedit=True),
                         ["mkvpropedit", "remux"])
        self.assertEqual(plan_embed(".mp4", "smart", has_atomicparsley=True),
                         ["atomicparsley", "remux"])

    def test_clear_still_forces_the_remux(self):
        self.assertEqual(plan_embed(".mkv", "smart", has_mkvpropedit=True,
                                    clear_metadata=True), ["remux"])


@unittest.skipUnless(TOOLS_PRESENT, "needs ffmpeg, mkvpropedit and mkvextract")
class RealMkvTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.video = self.root / "scene.mkv"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                        "-i", "color=c=black:s=64x64:d=1", "-c:v", "mpeg4", str(self.video)],
                       check=True)
        self.write_file_tags("global", tag_document(("CUSTOM_RIP_NOTE", "keep me", None),
                                                    ("ARTIST", "Old", None),
                                                    ("TITLE", "Titre", "fre")))
        self.write_file_tags("track:1", tag_document(("TRACK_NOTE", "track value", None)))
        chapters = self.root / "chapters.txt"
        chapters.write_text("CHAPTER01=00:00:00.000\nCHAPTER01NAME=Intro\n")
        subprocess.run(["mkvpropedit", str(self.video), "--chapters", str(chapters)],
                       check=True, capture_output=True)

    def write_file_tags(self, selector, document):
        path = self.root / f"tags-{selector.replace(':', '-')}.xml"
        path.write_text(document)
        subprocess.run(["mkvpropedit", str(self.video), "--tags", f"{selector}:{path}"],
                       check=True, capture_output=True)

    def file_tags(self):
        output = self.root / "out.xml"
        subprocess.run(["mkvextract", str(self.video), "tags", str(output)],
                       check=True, capture_output=True)
        return output.read_text(encoding="utf-8-sig")

    def file_chapters(self):
        return subprocess.run(["mkvextract", str(self.video), "chapters", "-"],
                              check=True, capture_output=True, text=True).stdout

    def embed(self, mode="smart"):
        return asyncio.run(main._embed_for_mode(self.video, METADATA, mode))

    def test_clear_off_keeps_unknown_tags_chapters_and_track_tags(self):
        self.assertEqual(self.embed(), (True, ""))
        document = self.file_tags()
        tags = simple_tags(document)
        self.assertEqual(tags[("CUSTOM_RIP_NOTE", "und")], "keep me")
        self.assertEqual(tags[("ARTIST", "und")], "Ada")
        self.assertEqual(tags[("TITLE", "fre")], "Titre")
        self.assertIn("TRACK_NOTE", document)
        self.assertIn("Intro", self.file_chapters())

    def test_repeat_embed_does_not_accumulate_tags(self):
        self.embed()
        self.embed()
        names = [simple.findtext("Name") for simple in ET.fromstring(self.file_tags()).iter("Simple")]
        self.assertEqual(names.count("ARTIST"), 1)

    def test_no_new_values_leaves_tags_alone(self):
        before = simple_tags(self.file_tags())
        self.assertEqual(asyncio.run(main._embed_for_mode(self.video, {}, "smart")), (True, ""))
        self.assertEqual(simple_tags(self.file_tags()), before)

    def test_file_without_tags_gets_fresh_ones(self):
        subprocess.run(["mkvpropedit", str(self.video), "--tags", "all:"],
                       check=True, capture_output=True)
        self.assertEqual(self.embed(), (True, ""))
        self.assertEqual(simple_tags(self.file_tags())[("ARTIST", "und")], "Ada")

    def test_clear_on_removes_the_documented_scope_only(self):
        with mock.patch.object(main, "_effective_clear_metadata", return_value=True):
            self.assertEqual(self.embed(), (True, ""))
        tags = simple_tags(self.file_tags())
        self.assertNotIn(("CUSTOM_RIP_NOTE", "und"), tags)
        self.assertEqual(tags[("ARTIST", "und")], "Ada")
        self.assertIn("Intro", self.file_chapters())

    def test_clear_on_keeps_stream_language(self):
        subprocess.run(["mkvpropedit", str(self.video), "--edit", "track:1", "--set", "language=fre"],
                       check=True, capture_output=True)
        with mock.patch.object(main, "_effective_clear_metadata", return_value=True):
            self.assertEqual(self.embed(), (True, ""))
        probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream_tags=language",
                                "-of", "csv=p=0", str(self.video)],
                               check=True, capture_output=True, text=True)
        self.assertIn("fre", probe.stdout)

    def test_clear_on_still_clears_when_the_names_cannot_be_read(self):
        with mock.patch.object(main, "_effective_clear_metadata", return_value=True), \
                mock.patch("subprocess.run", side_effect=OSError("no ffprobe")):
            self.assertEqual(main._clear_global_tags_args(self.video), ["-map_metadata", "-1"])

    def test_clear_on_works_for_mp4_too(self):
        video = self.root / "scene.mp4"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                        "-i", "color=c=black:s=64x64:d=1", "-c:v", "mpeg4",
                        "-metadata", "comment=stale comment", "-metadata", "title=Old",
                        str(video)], check=True)
        with mock.patch.object(main, "_effective_clear_metadata", return_value=True):
            self.assertEqual(asyncio.run(main._embed_for_mode(video, {"title": "New"}, "embed")),
                             (True, ""))
        probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format_tags",
                                "-of", "json", str(video)],
                               check=True, capture_output=True, text=True).stdout
        self.assertNotIn("stale comment", probe)
        self.assertIn("New", probe)

    def test_without_mkvextract_it_remuxes_instead_of_replacing_tags(self):
        with mock.patch.object(main, "_mkvextract_path", return_value=None):
            self.assertEqual(self.embed(), (True, ""))
        tags = {name.upper(): value for (name, _), value in simple_tags(self.file_tags()).items()}
        self.assertEqual(tags["CUSTOM_RIP_NOTE"], "keep me")
        self.assertEqual(tags["ARTIST"], "Ada")

    def test_unreadable_tags_fall_back_without_replacing_them(self):
        with mock.patch.object(main, "embed_metadata", wraps=main.embed_metadata) as remux, \
                mock.patch.object(main, "_read_mkv_tags", side_effect=OSError("cannot read")):
            self.assertEqual(self.embed(), (True, ""))
        remux.assert_called_once()
        tags = {name.upper(): value for (name, _), value in simple_tags(self.file_tags()).items()}
        self.assertEqual(tags["CUSTOM_RIP_NOTE"], "keep me")


if __name__ == "__main__":
    unittest.main()
