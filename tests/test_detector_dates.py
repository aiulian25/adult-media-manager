"""Dates read from file names are real dates in the right century (A19).

    python -m unittest tests.test_detector_dates
"""

import unittest
from pathlib import Path

from app.core.detector import detect, parse_date


class ParseDateTest(unittest.TestCase):
    def test_impossible_dates_are_not_dates(self):
        for text in ("2023-02-30", "2023.13.01", "23.02.30", "23.13.01", "2023-00-10"):
            with self.subTest(text=text):
                self.assertEqual(parse_date(text), (None, None))

    def test_two_digit_years_get_the_right_century(self):
        self.assertEqual(parse_date("99.12.31"), ("1999-12-31", 1999))
        self.assertEqual(parse_date("23.07.28"), ("2023-07-28", 2023))

    def test_full_dates_are_unchanged(self):
        self.assertEqual(parse_date("2023.07.28"), ("2023-07-28", 2023))
        self.assertEqual(parse_date("2023-07-28"), ("2023-07-28", 2023))

    def test_a_bracketed_date_in_a_file_name_is_checked_too(self):
        self.assertIsNone(detect(Path("/media/[Vixen] Ann - Scene (2023-02-30).mp4")).release_date)
        self.assertEqual(detect(Path("/media/[Vixen] Ann - Scene (2023-07-28).mp4")).release_date, "2023-07-28")


if __name__ == "__main__":
    unittest.main()
