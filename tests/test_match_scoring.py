"""Match evidence counts only what both sides carry (A20).

    python -m unittest tests.test_match_scoring
"""

import unittest

from app.core.matcher import score_match

FILE = {"site": "Vixen", "scene_title": "In Vogue", "performers": ["Kelly Collins"]}
SCENE = {"title": "In Vogue", "performers": ["Kelly Collins"]}


class SiteEvidenceTest(unittest.TestCase):
    def test_a_provider_without_a_site_says_nothing_against_it(self):
        score = score_match(FILE, {**SCENE, "site": ""})
        self.assertNotIn("site", score.fields)
        self.assertEqual(score.agreement, score_match({**FILE, "site": ""}, SCENE).agreement)

    def test_a_different_site_still_counts_against_it(self):
        matching, different = score_match(FILE, {**SCENE, "site": "Vixen"}), score_match(FILE, {**SCENE, "site": "Blacked"})
        self.assertIn("site", different.fields)
        self.assertLess(different.agreement, matching.agreement)


if __name__ == "__main__":
    unittest.main()
