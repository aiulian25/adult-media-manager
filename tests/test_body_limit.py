"""A request body is refused past a size limit, before it is held in memory.

    python -m unittest tests.test_body_limit

Field lengths were capped, but a body was read whole before any field was looked
at, so anyone who could reach the port could fill the server's memory through the
sign-in route.
"""

import os
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-body-limit-test-"))
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

from app import main  # noqa: E402
from app.core import api_guard  # noqa: E402
from app.core.api_guard import PUBLIC_BODY_LIMIT_BYTES, SESSION_PATH  # noqa: E402
from tests.settled_client import SettledClient  # noqa: E402

TOO_LARGE = 413
SMALL_LIMIT = 2048
SIGNED_IN_ROUTE = "/api/tags"
UPLOAD_ROUTE = "/api/backups/upload"
JSON_HEADERS = {"content-type": "application/json"}


def padded_json(size: int) -> bytes:
    """A JSON object of exactly `size` bytes."""
    frame = b'{"padding": ""}'
    return frame[:-2] + b"x" * (size - len(frame)) + frame[-2:]


def in_pieces(body: bytes, piece: int = 512):
    """The same body with no declared length."""
    for start in range(0, len(body), piece):
        yield body[start:start + piece]


class BodyLimitTest(unittest.TestCase):
    def setUp(self):
        self.browser = SettledClient(main.app)
        patcher = mock.patch.object(api_guard, "BODY_LIMIT_BYTES", SMALL_LIMIT)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_an_oversized_sign_in_is_refused_by_its_declared_length(self):
        body = padded_json(PUBLIC_BODY_LIMIT_BYTES + 1)
        with mock.patch.object(api_guard, "_LimitedBody") as reading:
            answer = self.browser.post(SESSION_PATH, content=body, headers=JSON_HEADERS)
        self.assertEqual(answer.status_code, TOO_LARGE)
        reading.assert_not_called()   # refused before any of it is read

    def test_an_oversized_sign_in_with_no_declared_length_is_cut_off(self):
        body = padded_json(PUBLIC_BODY_LIMIT_BYTES * 4)
        answer = self.browser.post(SESSION_PATH, content=in_pieces(body), headers=JSON_HEADERS)
        self.assertEqual(answer.status_code, TOO_LARGE)
        self.assertIn("detail", answer.json())

    def test_a_sign_in_of_ordinary_size_is_read(self):
        with_length = self.browser.post(SESSION_PATH, json={"password": "x" * 100})
        in_chunks = self.browser.post(SESSION_PATH, content=in_pieces(b'{"password": "' + b"x" * 100 + b'"}'),
                                      headers=JSON_HEADERS)
        self.assertEqual({with_length.status_code, in_chunks.status_code}, {204})

    def test_the_limit_is_the_last_byte_allowed(self):
        at_the_limit = self.browser.post(SIGNED_IN_ROUTE, content=padded_json(SMALL_LIMIT), headers=JSON_HEADERS)
        one_over = self.browser.post(SIGNED_IN_ROUTE, content=padded_json(SMALL_LIMIT + 1), headers=JSON_HEADERS)
        self.assertNotEqual(at_the_limit.status_code, TOO_LARGE)
        self.assertEqual(one_over.status_code, TOO_LARGE)

    def test_a_signed_in_route_takes_more_than_the_sign_in_route(self):
        self.assertGreater(SMALL_LIMIT, 0)
        with mock.patch.object(api_guard, "BODY_LIMIT_BYTES", PUBLIC_BODY_LIMIT_BYTES * 4):
            body = padded_json(PUBLIC_BODY_LIMIT_BYTES * 2)
            self.assertNotEqual(self.browser.post(SIGNED_IN_ROUTE, content=body, headers=JSON_HEADERS).status_code, TOO_LARGE)
            self.assertEqual(self.browser.post(SESSION_PATH, content=body, headers=JSON_HEADERS).status_code, TOO_LARGE)

    def test_a_route_with_its_own_limit_is_left_to_it(self):
        """A backup upload is streamed to disk under its own, much larger cap."""
        answer = self.browser.post(UPLOAD_ROUTE, content=in_pieces(b"not a zip" * SMALL_LIMIT))
        self.assertEqual(answer.status_code, 422, "it was read in full and refused for what it is")

    def test_requests_without_a_body_are_untouched(self):
        self.assertEqual(self.browser.get("/api/health").status_code, 200)
        self.assertEqual(self.browser.get("/").status_code, 200)


if __name__ == "__main__":
    unittest.main()
