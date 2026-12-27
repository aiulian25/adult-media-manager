"""What every answer carries, what the public health route says, and how large an NFO is read.

    python -m unittest tests.test_response_headers
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-headers-test-"))
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

from app import main  # noqa: E402
from app.core.api_guard import SESSION_PATH  # noqa: E402
from tests.settled_client import SettledClient  # noqa: E402

TOKEN = "t" * 64
NFO = "<movie><title>{title}</title><!-- {padding} --></movie>"


class EveryAnswerTest(unittest.TestCase):
    def setUp(self):
        self.browser = SettledClient(main.app)

    def assert_protected(self, answer, what: str):
        self.assertEqual(answer.headers.get("x-content-type-options"), "nosniff", what)
        self.assertEqual(answer.headers.get("referrer-policy"), "same-origin", what)

    def test_pages_files_and_api_answers_all_carry_the_headers(self):
        for route in ("/", "/static/style.css", "/static/js/core.js", "/api/health", "/api/settings"):
            with self.subTest(route=route):
                answer = self.browser.get(route)
                self.assertEqual(answer.status_code, 200)
                self.assert_protected(answer, route)

    def test_so_do_refusals(self):
        with mock.patch.object(main._api_guard, "token", TOKEN):
            self.assert_protected(self.browser.get("/api/settings"), "not signed in")
        self.assert_protected(self.browser.get("/api/no-such-route"), "not found")
        self.assert_protected(self.browser.post("/api/tags", json={"tag": "x"}, headers={"Origin": "https://elsewhere.example"}),
                              "another site")
        self.assert_protected(self.browser.post(SESSION_PATH, content=b"x" * 100_000,
                                                headers={"content-type": "application/json"}), "too large")

    def test_the_page_keeps_its_content_policy_and_caching(self):
        page = self.browser.get("/")
        self.assertIn("script-src 'self'", page.headers["content-security-policy"])
        self.assertEqual(page.headers["cache-control"], "no-cache")


class HealthTest(unittest.TestCase):
    FULL = {"status", "version", "tpdb_configured", "stashdb_configured", "tools"}

    def setUp(self):
        self.browser = SettledClient(main.app)

    def test_a_caller_who_is_not_signed_in_learns_only_that_the_server_is_up(self):
        with mock.patch.object(main._api_guard, "token", TOKEN):
            answer = self.browser.get("/api/health")
            self.assertEqual(answer.status_code, 200)
            self.assertEqual(answer.json(), {"status": "healthy"})

    def test_a_signed_in_caller_gets_the_whole_report(self):
        with mock.patch.object(main._api_guard, "token", TOKEN):
            answer = self.browser.get("/api/health", headers={"X-AMM-Token": TOKEN})
            self.assertEqual(set(answer.json()), self.FULL)
            wrong = self.browser.get("/api/health", headers={"X-AMM-Token": "wrong"})
            self.assertEqual(wrong.json(), {"status": "healthy"})

    def test_a_server_that_asks_for_no_sign_in_gives_the_whole_report(self):
        self.assertEqual(set(self.browser.get("/api/health").json()), self.FULL)


class NfoSizeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.nfo = Path(directory.name) / "scene.nfo"

    def write(self, size: int) -> None:
        frame = NFO.format(title="Morning Light", padding="")
        self.nfo.write_text(NFO.format(title="Morning Light", padding="x" * (size - len(frame))), encoding="utf-8")
        self.assertEqual(self.nfo.stat().st_size, size)

    def test_an_nfo_of_ordinary_size_is_read(self):
        self.write(4096)
        self.assertEqual(main._parse_nfo(self.nfo)["title"], "Morning Light")

    def test_the_limit_is_the_last_byte_read(self):
        self.write(main._NFO_MAX_BYTES)
        self.assertEqual(main._parse_nfo(self.nfo)["title"], "Morning Light")
        self.write(main._NFO_MAX_BYTES + 1)
        self.assertIsNone(main._parse_nfo(self.nfo))

    def test_an_oversized_nfo_is_never_opened(self):
        self.write(main._NFO_MAX_BYTES + 1)
        with mock.patch.object(main.ET, "parse") as parse:
            self.assertIsNone(main._parse_nfo(self.nfo))
        parse.assert_not_called()

    def test_a_missing_nfo_is_still_no_metadata(self):
        self.assertIsNone(main._parse_nfo(self.nfo))


if __name__ == "__main__":
    unittest.main()
