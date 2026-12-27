"""TPDB can be told the release year and the file's OSHash, only when asked to.

    python -m unittest tests.test_tpdb_hints

Both ride along with the file name TPDB already receives. They are off unless
switched on, the hash because it is one more thing leaving the machine. A hint
that finds nothing never costs the match: the name is asked about again alone.
"""

import asyncio
import os
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-tpdb-hints-test-"))
os.environ.setdefault("AMM_NATIVE", "1")
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

import httpx  # noqa: E402

from app import main  # noqa: E402
from app.api.tpdb import TPDBClient, TPDBScene  # noqa: E402
from app.core.provider_budget import ERROR_NETWORK  # noqa: E402

OSHASH = "00112233aabbccdd"
PRIVATE_FOLDER = "/home/someone/Private Collection"
FILE = {"path": f"{PRIVATE_FOLDER}/Aurora - Avery Hart - Morning Light (2024-01-12).mp4",
        "filename": "Aurora - Avery Hart - Morning Light (2024-01-12).mp4", "oshash": OSHASH,
        "site": "Aurora", "performers": ["Avery Hart"], "scene_title": "Morning Light",
        "release_date": "2024-01-12", "year": 2024}
SCENE = TPDBScene(id="1", title="Morning Light", site="Aurora", performers=["Avery Hart"], release_date="2024-01-12")


class Parser:
    """A TPDB stand-in that records each parse request and answers them in turn."""

    def __init__(self, answers=(), error=None):
        self.answers, self.error, self.asked, self.last_error = list(answers), error, [], None

    async def parse_filename(self, filename, **hints):
        self.asked.append({"parse": filename, **hints})
        self.last_error = self.error
        return self.answers.pop(0) if self.answers else []

    async def search_scene(self, query, site=None):
        return []


class HintCase(unittest.TestCase):
    def match(self, file_data=FILE, answers=([SCENE],), error=None, **switches):
        provider = Parser(answers, error)
        patches = [mock.patch.object(main, "tpdb", provider), mock.patch.object(main, "_add_known_site", lambda *n: None),
                   *[mock.patch.object(main, name, value) for name, value in switches.items()]]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        result = asyncio.run(main._match_one_tpdb(dict(file_data), asyncio.Semaphore(1), True))
        return result, provider.asked


class DefaultTest(HintCase):
    def test_only_the_file_name_is_sent_unless_switched_on(self):
        self.assertFalse(main._TPDB_SEND_YEAR)
        self.assertFalse(main._TPDB_SEND_HASH)
        _result, asked = self.match()
        self.assertEqual(asked, [{"parse": FILE["filename"]}])


class YearTest(HintCase):
    def test_the_year_of_a_whole_release_date_is_sent(self):
        _result, asked = self.match(_TPDB_SEND_YEAR=True)
        self.assertEqual(asked, [{"parse": FILE["filename"], "year": 2024}])

    def test_a_year_that_is_not_from_a_release_date_is_not(self):
        for label, change in (("a number in the title", {"release_date": None, "year": 2024}),
                              ("an empty date", {"release_date": ""}),
                              ("something that is not a date", {"release_date": "20240112"}),
                              ("a date not on the calendar", {"release_date": "2024-02-31"})):
            with self.subTest(case=label):
                _result, asked = self.match({**FILE, **change}, _TPDB_SEND_YEAR=True)
                self.assertEqual(asked, [{"parse": FILE["filename"]}])


class HashTest(HintCase):
    def test_the_oshash_is_sent_only_when_switched_on(self):
        _result, asked = self.match(_TPDB_SEND_HASH=True)
        self.assertEqual(asked, [{"parse": FILE["filename"], "oshash": OSHASH}])
        _result, both = self.match(_TPDB_SEND_HASH=True, _TPDB_SEND_YEAR=True)
        self.assertEqual(both, [{"parse": FILE["filename"], "year": 2024, "oshash": OSHASH}])

    def test_something_that_is_not_an_oshash_is_never_sent(self):
        for not_a_hash in (None, "", "ZZ112233aabbccdd", OSHASH + "0", OSHASH.upper(), 12345):
            with self.subTest(value=str(not_a_hash)):
                _result, asked = self.match({**FILE, "oshash": not_a_hash}, _TPDB_SEND_HASH=True)
                self.assertEqual(asked, [{"parse": FILE["filename"]}])

    def test_no_folder_of_the_file_leaves_the_machine(self):
        _result, asked = self.match(_TPDB_SEND_HASH=True, _TPDB_SEND_YEAR=True)
        self.assertNotIn("Private Collection", repr(asked))
        self.assertNotIn("/home", repr(asked))


class FallbackTest(HintCase):
    def test_a_hint_that_finds_nothing_is_dropped_and_the_name_asked_alone(self):
        result, asked = self.match(answers=([], [SCENE]), _TPDB_SEND_YEAR=True, _TPDB_SEND_HASH=True)
        self.assertEqual(asked, [{"parse": FILE["filename"], "year": 2024, "oshash": OSHASH},
                                 {"parse": FILE["filename"]}])
        self.assertEqual(result["match"]["id"], "1")

    def test_a_hint_that_finds_the_scene_costs_one_request(self):
        result, asked = self.match(_TPDB_SEND_YEAR=True)
        self.assertEqual(len(asked), 1)
        self.assertEqual(result["match"]["id"], "1")

    def test_without_hints_nothing_is_asked_twice(self):
        _result, asked = self.match(answers=([],))
        self.assertEqual(len(asked), 1)

    def test_a_provider_that_cannot_be_reached_is_not_asked_again(self):
        result, asked = self.match(answers=([],), error=ERROR_NETWORK, _TPDB_SEND_YEAR=True)
        self.assertEqual(len(asked), 1)
        self.assertEqual(result["lookup_error"], ERROR_NETWORK)


class RequestTest(unittest.TestCase):
    """What the client really puts on the wire, as ThePornDB's own Jellyfin plugin does."""

    def sent(self, **hints):
        client = TPDBClient(api_key="test-key")
        requests = []

        async def get(path, params=None):
            requests.append((path, params))
            return httpx.Response(200, json={"data": []}, request=httpx.Request("GET", "https://example.invalid"))

        async def run():
            with mock.patch.object(client, "_get", get):
                await client.parse_filename("name.mp4", **hints)
            await client.close()

        asyncio.run(run())
        return requests

    def test_the_name_alone(self):
        self.assertEqual(self.sent(), [("/scenes", {"parse": "name.mp4"})])

    def test_the_year_and_the_hash_under_the_names_tpdb_reads(self):
        self.assertEqual(self.sent(year=2024, oshash=OSHASH),
                         [("/scenes", {"parse": "name.mp4", "year": 2024, "hash": OSHASH})])

    def test_an_empty_hint_is_left_out(self):
        self.assertEqual(self.sent(year=None, oshash=None), [("/scenes", {"parse": "name.mp4"})])


if __name__ == "__main__":
    unittest.main()
