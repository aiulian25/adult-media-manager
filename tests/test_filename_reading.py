"""A file named by AMM reads back as what AMM wrote, and nothing more.

    python -m unittest tests.test_filename_reading

Each preset's output is detected again: a field the name or its folders carry is
recovered, and a field the preset leaves out stays unknown. Where one name fits
two layouts, the other reading is kept beside the first instead of being guessed.
"""

import re
import unittest
from itertools import combinations
from pathlib import Path

from app.core.detector import detect, normalize_filename
from app.core.formatter import TEMPLATES, build_new_path
from app.core.matcher import normalize

LIBRARY = Path("/library")
KNOWN_SITES = {normalize("Aurora")}
SCENE = {"site": "Aurora", "performers": ["Avery Hart"], "scene": "Morning Light",
         "date": "2024-01-12", "quality": "1080p"}
READING_FIELDS = ("site", "performers", "scene_title", "release_date")
# What each preset writes into the path; anything else must come back unknown.
WRITTEN = {
    "site_date":        {"site": "Aurora", "performers": ["Avery Hart"], "scene_title": "Morning Light",
                         "release_date": "2024-01-12"},
    "performer_focus":  {"site": "Aurora", "performers": ["Avery Hart"], "scene_title": "Morning Light"},
    "studio_organized": {"site": "Aurora", "scene_title": "Morning Light"},
    "simple":           {"site": "Aurora", "performers": ["Avery Hart"], "scene_title": "Morning Light"},
    "multi_performer":  {"site": "Aurora", "performers": ["Avery Hart", "Blair Reed"], "scene_title": "Morning Light"},
    "dated_folders":    {"site": "Aurora", "performers": ["Avery Hart"], "scene_title": "Morning Light"},
}
# With "No subfolders" only the file name survives, so only what it holds can come back.
WRITTEN_FLAT = {
    "site_date":        {"site": "Aurora", "scene_title": "Morning Light", "release_date": "2024-01-12"},
    "performer_focus":  WRITTEN["simple"],
    "studio_organized": {"scene_title": "Morning Light"},
    "simple":           WRITTEN["simple"],
    "multi_performer":  {"scene_title": "Morning Light"},
    "dated_folders":    {"performers": ["Avery Hart"], "scene_title": "Morning Light"},
}
UNKNOWN = {"site": None, "performers": [], "scene_title": None, "release_date": None}


def written_path(preset, flat=False, **changes):
    bindings = {**SCENE, **changes}
    if preset == "multi_performer":
        bindings.setdefault("performers", None)
        bindings["performers"] = changes.get("performers", ["Avery Hart", "Blair Reed"])
    path = build_new_path(LIBRARY / "in.mp4", TEMPLATES[preset], bindings, output_dir=LIBRARY)
    return LIBRARY / path.name if flat else path


def readings(detection):
    """Every way the name was read, the preferred one first."""
    first = {name: getattr(detection, name) for name in READING_FIELDS}
    return [first] + [{**UNKNOWN, **other} for other in detection.readings]


class PresetRoundTripTest(unittest.TestCase):
    def assert_read_back(self, path, written, known_sites=KNOWN_SITES):
        expected = {**UNKNOWN, **written}
        found = readings(detect(path, known_sites=known_sites))
        self.assertIn(expected, found, f"{path} was read as {found}")
        return found

    def test_every_preset_reads_back_what_it_wrote(self):
        for preset, written in WRITTEN.items():
            with self.subTest(preset=preset):
                self.assert_read_back(written_path(preset), written)

    def test_a_preset_whose_layout_is_unmistakable_is_the_first_reading(self):
        for preset in ("site_date", "performer_focus", "simple", "studio_organized", "dated_folders"):
            with self.subTest(preset=preset):
                found = self.assert_read_back(written_path(preset), WRITTEN[preset])
                self.assertEqual(found[0], {**UNKNOWN, **WRITTEN[preset]})

    def test_flat_output_reads_back_what_the_file_name_holds(self):
        for preset, written in WRITTEN_FLAT.items():
            with self.subTest(preset=preset):
                self.assert_read_back(written_path(preset, flat=True), written)

    def test_the_default_name_is_read_without_knowing_the_studio(self):
        found = self.assert_read_back(written_path("simple"), WRITTEN["simple"], known_sites=set())
        self.assertEqual(found[0], {**UNKNOWN, **WRITTEN["simple"]}, "AMM's own default comes first")
        self.assertIn({**UNKNOWN, "site": "Avery Hart", "scene_title": "Morning Light (Aurora)"}, found,
                      "and the other way to read it is kept")

    def test_a_missing_field_stays_unknown(self):
        cases = {
            "simple without a performer": (written_path("simple", performers=[]),
                                           {"site": "Aurora", "scene_title": "Morning Light"}),
            "simple without a studio": (written_path("simple", site=""),
                                        {"performers": ["Avery Hart"], "scene_title": "Morning Light"}),
            "site_date without a date": (written_path("site_date", flat=True, date=""),
                                         {"site": "Aurora", "scene_title": "Morning Light"}),
            "site_date without a quality": (written_path("site_date", quality=""), WRITTEN["site_date"]),
            "dated_folders without a performer": (written_path("dated_folders", performers=[]),
                                                  {"site": "Aurora", "scene_title": "Morning Light"}),
        }
        for label, (path, written) in cases.items():
            with self.subTest(case=label):
                self.assert_read_back(path, written)

    def test_the_year_folders_give_the_year_and_no_invented_day(self):
        for preset in ("studio_organized", "dated_folders"):
            with self.subTest(preset=preset):
                detection = detect(written_path(preset), known_sites=KNOWN_SITES)
                self.assertEqual(detection.year, 2024)
                self.assertIsNone(detection.release_date)
                self.assertEqual(detection.context_source, "folder")


OPTIONAL_FIELDS = ("site", "performers", "date", "quality")
EMPTY = {"site": "", "performers": [], "date": "", "quality": ""}


def written_by(template, bindings):
    """The fields a template puts into a path, as a reading."""
    used = set(re.findall(r"\{(\w+)\}", template))
    performers = bindings["performers"] if "performers" in used else bindings["performers"][:1]
    return {
        "site": (bindings["site"] or None) if "site" in used else None,
        "performers": performers if used & {"performer", "performers"} else [],
        "scene_title": bindings["scene"],
        "release_date": (bindings["date"] or None) if "date" in used else None,
    }


class EveryCombinationTest(unittest.TestCase):
    """All six presets, nested and flat, with every combination of fields left out,
    whether or not AMM knows the studio: 384 names, each read back as written."""

    def test_whatever_is_left_out_the_rest_reads_back(self):
        misread = []
        for known_sites in (KNOWN_SITES, set()):
            for preset, template in TEMPLATES.items():
                for flat in (False, True):
                    for count in range(len(OPTIONAL_FIELDS) + 1):
                        for omitted in combinations(OPTIONAL_FIELDS, count):
                            bindings = {**SCENE, **{name: EMPTY[name] for name in omitted}}
                            if preset == "multi_performer" and bindings["performers"]:
                                bindings["performers"] = ["Avery Hart", "Blair Reed"]
                            path = build_new_path(LIBRARY / "in.mp4", template, bindings, output_dir=LIBRARY)
                            path = LIBRARY / path.name if flat else path
                            expected = written_by(template.rsplit("/", 1)[-1] if flat else template, bindings)
                            if expected not in readings(detect(path, known_sites=known_sites)):
                                misread.append(f"{preset}{' flat' if flat else ''} without {omitted}: {path}")
        self.assertEqual(misread, [])

    def test_the_folder_a_library_starts_in_is_not_taken_for_a_studio(self):
        for path in ("/library/2024/Morning Light.mp4", "/library/2024/01/Avery Hart.Morning Light.mp4"):
            with self.subTest(path=path):
                detection = detect(Path(path), known_sites=KNOWN_SITES)
                self.assertIsNone(detection.site)
                self.assertEqual(detection.year, 2024)

    def test_a_name_that_starts_with_its_date_keeps_the_date_out_of_the_title(self):
        detection = detect(Path("/library/Avery Hart/2024-01-12.Morning Light.1080p.mp4"))
        self.assertEqual((detection.site, detection.scene_title, detection.release_date),
                         (None, "Morning Light", "2024-01-12"))
        self.assertEqual(detection.performers, [], "nothing vouches for the folder")
        self.assertIn(["Avery Hart"], [reading["performers"] for reading in detection.readings])

    def test_a_dated_dotted_release_is_still_read_as_a_release(self):
        detection = detect(Path("/in/2024-01-12.Aurora.Avery.Hart.Morning.Light.1080p.mp4"))
        self.assertEqual((detection.site, detection.performers, detection.scene_title, detection.release_date),
                         ("Aurora", ["Avery Hart"], "Morning Light", "2024-01-12"))

    def test_a_folder_named_like_the_lead_of_the_name_is_the_studio(self):
        detection = detect(Path("/library/Aurora/Avery Hart/Aurora.Morning Light.mp4"))
        self.assertEqual((detection.site, detection.performers, detection.scene_title),
                         ("Aurora", ["Avery Hart"], "Morning Light"))

    def test_a_studio_settled_by_a_folder_holds_for_the_other_readings(self):
        detection = detect(Path("/library/Aurora/Avery Hart.Morning Light.mp4"), known_sites=KNOWN_SITES)
        self.assertEqual(detection.site, "Aurora")
        self.assertIn({"site": "Aurora", "performers": ["Avery Hart"], "scene_title": "Morning Light",
                       "release_date": None}, detection.readings)

    def test_no_name_gets_more_readings_than_the_ranking_will_try(self):
        for path in ("/a/b/c/Avery Hart.Morning Light.mp4", "/a/b/Aurora.24.01.12.A.B.C.D.E.F.XXX.1080p.mp4"):
            self.assertLessEqual(len(detect(Path(path)).readings), 5)


class ReleaseNameTest(unittest.TestCase):
    def test_an_uncertain_name_boundary_keeps_more_than_one_split(self):
        detection = detect(Path("/in/Aurora.24.01.12.Avery.Hart.Morning.Light.XXX.1080p.mp4"))
        found = readings(detection)
        self.assertEqual(found[0], {"site": "Aurora", "performers": ["Avery Hart"],
                                    "scene_title": "Morning Light", "release_date": "2024-01-12"})
        self.assertIn({"site": "Aurora", "performers": ["Avery"], "scene_title": "Hart Morning Light",
                       "release_date": "2024-01-12"}, found)
        self.assertEqual(detection.search_text, "Avery Hart Morning Light", "the search does not depend on the split")

    def test_two_performers_joined_by_and_stay_together(self):
        detection = detect(Path("/in/Aurora.24.01.12.Avery.Hart.And.Blair.Reed.Morning.Light.XXX.1080p.mp4"))
        self.assertEqual(detection.performers, ["Avery Hart", "Blair Reed"])
        self.assertEqual(detection.scene_title, "Morning Light")

    def test_a_studio_of_several_words_before_the_date_is_kept_whole(self):
        detection = detect(Path("/in/Aurora.Films.24.01.12.Avery.Hart.Morning.Light.XXX.1080p.mp4"))
        self.assertEqual(detection.site, "Aurora Films")

    def test_a_title_followed_only_by_release_tags_is_a_title(self):
        detection = detect(Path("/in/Morning.Light.1080p.WEB-DL.x264.mp4"))
        self.assertEqual(readings(detection)[0], {**UNKNOWN, "scene_title": "Morning Light"})
        self.assertEqual(detection.normalized_name, "morning light")
        self.assertEqual(detection.quality, "1080p")

    def test_a_known_studio_leads_a_dotted_name(self):
        detection = detect(Path("/in/Aurora.Avery.Hart.Morning.Light.1080p.mp4"), known_sites=KNOWN_SITES)
        self.assertEqual(readings(detection)[0], {"site": "Aurora", "performers": ["Avery Hart"],
                                                  "scene_title": "Morning Light", "release_date": None})

    def test_names_in_other_scripts_and_with_numbers_are_read(self):
        detection = detect(Path("/in/Aurora.24.01.12.Юлия.Ким.Утро.2.XXX.1080p.mp4"))
        self.assertEqual(detection.performers, ["Юлия Ким"])
        self.assertEqual(detection.scene_title, "Утро 2")

    def test_the_folders_of_a_dated_release_are_checked_against_its_name(self):
        ours = detect(Path("/library/Aurora/Avery Hart/Aurora.2024-01-12.Morning Light.1080p.mp4"))
        self.assertEqual(ours.performers, ["Avery Hart"])
        someone_elses = detect(Path("/downloads/new/Aurora.2024-01-12.Morning Light.1080p.mp4"))
        self.assertEqual(someone_elses.performers, [], "a folder that is not the studio's vouches for nothing")


    def test_a_date_first_release(self):
        detection = detect(Path("/in/2024.01.12.Aurora.Avery.Hart.Morning.Light.1080p.mp4"))
        self.assertEqual((detection.site, detection.performers, detection.scene_title, detection.release_date),
                         ("Aurora", ["Avery Hart"], "Morning Light", "2024-01-12"))

    def test_an_underscored_release(self):
        detection = detect(Path("/in/Aurora_Avery_Hart_Morning_Light_XXX_1080p_WEB-DL.mp4"))
        self.assertEqual((detection.site, detection.performers, detection.scene_title, detection.source),
                         ("Aurora", ["Avery Hart"], "Morning Light", "WEB-DL"))


class SearchTextTest(unittest.TestCase):
    def test_meaningful_numbers_words_and_hyphens_survive(self):
        self.assertEqual(normalize_filename("Top 20 Proper Ladies"), "top 20 proper ladies")
        self.assertEqual(normalize_filename("Spider-Woman"), "spider woman")
        self.assertEqual(normalize_filename("Scene 51 HD Remaster"), "scene 51 hd remaster")

    def test_release_tags_and_the_group_after_them_are_dropped(self):
        self.assertEqual(normalize_filename("Morning.Light.XXX.1080p.HEVC.x265.AAC.5.1.PROPER-GROUP"), "morning light")
        self.assertEqual(normalize_filename("Morning.Light.720p.WEB-DL.H.264.MP4-GRP"), "morning light")


class DateTest(unittest.TestCase):
    def test_an_impossible_date_in_brackets_is_not_kept(self):
        detection = detect(Path("/in/Aurora - Morning Light (2024-02-31).mp4"))
        self.assertIsNone(detection.release_date)
        self.assertIsNone(detection.year)
        self.assertEqual((detection.site, detection.scene_title), ("Aurora", "Morning Light"))

    def test_a_real_date_in_brackets_is(self):
        detection = detect(Path("/in/Aurora - Morning Light (2024-02-29).mp4"))
        self.assertEqual(detection.release_date, "2024-02-29")


class EarlierLayoutsTest(unittest.TestCase):
    """Layouts the detector already read; they keep reading the same."""

    def test_bracketed_and_dashed_names(self):
        bracketed = detect(Path("/in/[Aurora] Avery Hart - Morning Light (2024-01-12).mp4"))
        dashed = detect(Path("/in/Aurora - Avery Hart - Morning Light (2024-01-12).mp4"))
        for detection in (bracketed, dashed):
            self.assertEqual((detection.site, detection.performers, detection.scene_title, detection.release_date),
                             ("Aurora", ["Avery Hart"], "Morning Light", "2024-01-12"))

    def test_studio_and_title(self):
        detection = detect(Path("/in/Aurora - Morning Light.mp4"))
        self.assertEqual((detection.site, detection.performers, detection.scene_title), ("Aurora", [], "Morning Light"))

    def test_a_studio_shaped_folder_fills_in_for_a_bare_title(self):
        detection = detect(Path("/in/Aurora - Morning Light (2024-01-12)/video.mp4"))
        self.assertEqual((detection.site, detection.scene_title, detection.release_date, detection.context_source),
                         ("Aurora", "Morning Light", "2024-01-12", "folder"))

    def test_a_plain_name_is_a_title_and_its_folder_only_a_hint(self):
        found = readings(detect(Path("/in/Morning Light.mp4")))
        self.assertEqual(found[0], {**UNKNOWN, "scene_title": "Morning Light"})
        self.assertEqual(found[1:], [{**UNKNOWN, "site": "in", "scene_title": "Morning Light"}])
        self.assertEqual(readings(detect(Path("/Morning Light.mp4"))), [{**UNKNOWN, "scene_title": "Morning Light"}])


if __name__ == "__main__":
    unittest.main()
