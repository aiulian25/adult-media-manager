"""Regression tests for the API access boundary (audit finding F05).

    python -m unittest tests.test_api_path_policy

Disposable directories only. The Docker allowlist is applied in-process by
patching the roots, so these run the same on a host or inside the image.
"""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-policy-test-"))
os.environ.setdefault("AMM_NATIVE", "1")
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

from tests.settled_client import SettledClient  # noqa: E402

import app.main as main  # noqa: E402
from app.core.api_guard import ApiGuard  # noqa: E402

CONTENT = b"media-bytes" * 512
TOKEN = "a-long-random-test-token"
TOKEN_HEADER = "X-AMM-Token"


class PathFixture(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.allowed = self.root / "media"
        self.allowed.mkdir()
        self.outside = self.root / "outside"
        self.outside.mkdir()
        self.video = self.allowed / "scene.mp4"
        self.video.write_bytes(CONTENT)
        self.secret = self.outside / "secret.mp4"
        self.secret.write_bytes(CONTENT)
        for patcher in (mock.patch.object(main, "_AMM_NATIVE", False),
                        mock.patch.object(main, "ALLOWED_ROOTS", frozenset({self.allowed}))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = SettledClient(main.app)

    def scan(self, path, **options):
        return self.client.post("/api/scan", json={"path": str(path), **options})

    def scanned_paths(self, path, **options):
        return [row["path"] for row in self.scan(path, **options).json().get("files", [])]

    def rename(self, source, *, action="move", template="{scene}", title="New", flat=True):
        response = self.client.post("/api/rename", json={
            "action": action, "embed_mode": "nfo_only", "on_conflict": "fail",
            "operations": [{"old_path": str(source), "scene_data": {"title": title},
                            "file_data": {"path": str(source)}, "template": template,
                            "flat": flat}],
        })
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["results"][0]


class ScanPolicyTest(PathFixture):
    def test_allowed_directory_scans(self):
        self.assertEqual(self.scanned_paths(self.allowed), [str(self.video)])

    def test_forbidden_directory_and_file_are_refused(self):
        for path in (self.outside, self.secret):
            with self.subTest(path=path.name):
                response = self.scan(path)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertNotIn("secret.mp4", json.dumps(response.json().get("files", [])))

    def test_traversal_out_of_a_root_is_refused(self):
        response = self.scan(self.allowed / ".." / "outside")
        self.assertEqual(response.status_code, 422)

    def test_refusal_does_not_reveal_whether_a_path_exists(self):
        real = self.scan(self.secret).json()
        missing = self.scan(self.outside / "nothing-here.mp4").json()
        self.assertEqual(real["detail"][0]["msg"], missing["detail"][0]["msg"])

    def test_comma_list_keeps_only_allowed_entries(self):
        paths = self.scanned_paths(f"{self.video},{self.secret}")
        self.assertEqual(paths, [str(self.video)])

    def test_comma_list_of_only_forbidden_entries_is_refused(self):
        self.assertEqual(self.scan(f"{self.secret},{self.secret}").status_code, 422)

    def test_symlink_inside_a_root_pointing_out_is_not_discovered(self):
        (self.allowed / "escape.mp4").symlink_to(self.secret)
        (self.allowed / "escape-dir").symlink_to(self.outside)
        paths = self.scanned_paths(self.allowed, recursive=True)
        self.assertEqual(paths, [str(self.video)])

    def test_symlink_staying_inside_a_root_is_still_discovered(self):
        (self.allowed / "alias.mp4").symlink_to(self.video)
        self.assertIn(str(self.allowed / "alias.mp4"), self.scanned_paths(self.allowed))

    def test_stream_scan_applies_the_same_rule(self):
        (self.allowed / "escape.mp4").symlink_to(self.secret)
        session = self.client.post("/api/scan-session", json={"path": str(self.allowed)})
        body = self.client.get(f"/api/scan-stream?session_id={session.json()['session_id']}").text
        self.assertIn("scene.mp4", body)
        self.assertNotIn("escape.mp4", body)
        self.assertEqual(self.client.post("/api/scan-session",
                                          json={"path": str(self.outside)}).status_code, 422)


class MatchPolicyTest(PathFixture):
    def test_forbidden_file_fails_before_any_provider_call(self):
        provider = mock.MagicMock()
        for route in ("/api/match", "/api/match-session"):
            with self.subTest(route=route), mock.patch.object(main, "tpdb", provider):
                response = self.client.post(route, json={
                    "files": [{"path": str(self.secret), "filename": "secret.mp4"}]})
                self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(provider.mock_calls, [])

    def test_allowed_and_pathless_files_are_accepted(self):
        response = self.client.post("/api/match-session", json={
            "files": [{"path": str(self.video)}, {"filename": "no-path.mp4"}]})
        self.assertEqual(response.status_code, 200, response.text)


class RenamePolicyTest(PathFixture):
    def test_allowed_rename_works(self):
        result = self.rename(self.video)
        self.assertTrue(result["success"], result)
        self.assertTrue((self.allowed / "New.mp4").exists())

    def test_forbidden_source_is_refused_and_untouched(self):
        for action in ("move", "copy", "hardlink", "symlink", "test"):
            with self.subTest(action=action):
                result = self.rename(self.secret, action=action)
                self.assertFalse(result["success"])
                self.assertIn("allowed", result["error"])
                self.assertEqual(self.secret.read_bytes(), CONTENT)
                self.assertEqual(sorted(p.name for p in self.outside.iterdir()), ["secret.mp4"])

    def test_relative_and_malformed_sources_are_refused(self):
        previous = os.getcwd()
        os.chdir(self.allowed)
        self.addCleanup(os.chdir, previous)
        for source in ("scene.mp4", "", "./scene.mp4"):
            with self.subTest(source=source):
                self.assertFalse(self.rename(source)["success"])
                self.assertTrue(self.video.exists())

    def test_symlink_source_pointing_out_is_refused(self):
        alias = self.allowed / "alias.mp4"
        alias.symlink_to(self.secret)
        result = self.rename(alias, action="copy")
        self.assertFalse(result["success"])
        self.assertFalse((self.allowed / "New.mp4").exists())

    def test_destination_escaping_through_a_symlinked_folder_is_refused(self):
        (self.allowed / "link").symlink_to(self.outside)
        result = self.rename(self.video, template="link/{scene}", flat=False)
        self.assertFalse(result["success"], result)
        self.assertTrue(self.video.exists())
        self.assertEqual(sorted(p.name for p in self.outside.iterdir()), ["secret.mp4"])

    def test_companion_symlink_pointing_out_is_not_copied(self):
        (self.allowed / "scene.srt").symlink_to(self.outside / "secret.mp4")
        result = self.rename(self.video, action="copy")
        self.assertTrue(result["success"], result)
        self.assertFalse((self.allowed / "New.srt").exists())

    def test_folder_swapped_to_a_symlink_at_commit_is_refused(self):
        from app.core.renamer import RenameAction, execute_rename_with_companions
        target_folder = self.allowed / "target"
        target_folder.mkdir()
        target = target_folder / "New.mp4"
        real_check = main._is_allowed_path
        self.assertTrue(real_check(target))
        target_folder.rmdir()
        target_folder.symlink_to(self.outside)
        result = execute_rename_with_companions(
            self.video, target, RenameAction.MOVE, is_allowed=real_check)
        self.assertFalse(result.success)
        self.assertTrue(self.video.exists())
        self.assertFalse((self.outside / "New.mp4").exists())

    def test_application_state_cannot_be_renamed(self):
        state_file = main.DATA_DIR / "settings-test.json"
        state_file.write_text("{}")
        self.addCleanup(state_file.unlink, missing_ok=True)
        with mock.patch.object(main, "_AMM_NATIVE", True):
            self.assertFalse(self.rename(state_file)["success"])
            self.assertTrue(state_file.exists())

    def test_media_in_a_folder_under_the_data_directory_stays_usable(self):
        folder = main.DATA_DIR / "media-test"
        folder.mkdir(exist_ok=True)
        media = folder / "scene.mp4"
        media.write_bytes(CONTENT)
        self.addCleanup(media.unlink, missing_ok=True)
        with mock.patch.object(main, "_AMM_NATIVE", True):
            self.assertTrue(main._is_allowed_path(media))
            self.assertFalse(main._is_allowed_path(main.DATA_DIR))
            self.assertFalse(main._is_allowed_path(main._EMBED_STAGING_DIR / "x.mp4"))


class OtherRoutesPolicyTest(PathFixture):
    def test_existing_route_guards_still_refuse(self):
        secret = str(self.secret)
        cases = [
            ("/api/preview-paths", {"operations": [{"old_path": secret}]}, 403),
            ("/api/preview-paths", {"operations": [{"old_path": "relative.mp4"}]}, 403),
            ("/api/extract-thumbnails", {"file_path": secret}, 422),
            ("/api/write-nfo", {"file_path": secret, "scene_data": {}, "file_data": {}}, 422),
            ("/api/catalog/resolve-duplicates",
             {"keep": secret, "remove": [str(self.video)], "mode": "delete"}, 403),
        ]
        for route, body, expected in cases:
            with self.subTest(route=route, body=str(body)[:40]):
                self.assertEqual(self.client.post(route, json=body).status_code, expected)
        self.assertEqual(self.secret.read_bytes(), CONTENT)
        self.assertEqual(
            self.client.get("/api/browse", params={"path": str(self.outside)}).status_code, 403)

    def test_native_mode_keeps_any_absolute_path_but_not_relative(self):
        with mock.patch.object(main, "_AMM_NATIVE", True):
            self.assertTrue(main._is_allowed_path(self.secret))
            self.assertFalse(main._is_allowed_path(Path("relative.mp4")))
            self.assertEqual(self.scanned_paths(self.outside), [str(self.secret)])


class GuardFixture(unittest.TestCase):
    def setUp(self):
        self.client = SettledClient(main.app)
        self.guard_settings(token="", hosts=())
        # Wrong logins are counted per client; one test's must not count in another.
        main._failed_logins.clear()
        self.addCleanup(main._failed_logins.clear)

    def guard_settings(self, *, token, hosts=()):
        # These cover the token and the open server; tests/test_login.py covers the password.
        for name, value in (("token", token), ("allowed_hosts", frozenset(hosts)), ("password_login", False)):
            patcher = mock.patch.object(main._api_guard, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)


class TokenTest(GuardFixture):
    def setUp(self):
        super().setUp()
        self.guard_settings(token=TOKEN)

    def test_protected_routes_need_a_credential(self):
        requests = [("GET", "/api/settings"), ("POST", "/api/settings"),
                    ("POST", "/api/rename"), ("POST", "/api/scan"), ("GET", "/api/history"),
                    ("GET", "/api/browse"), ("GET", "/api/scan-stream?session_id=x"),
                    ("POST", "/api/catalog/resolve-duplicates")]
        for method, route in requests:
            with self.subTest(route=route):
                self.assertEqual(self.client.request(method, route).status_code, 401)

    def test_wrong_token_is_refused(self):
        response = self.client.get("/api/settings", headers={TOKEN_HEADER: "wrong"})
        self.assertEqual(response.status_code, 401)

    def test_header_and_bearer_are_accepted(self):
        for headers in ({TOKEN_HEADER: TOKEN}, {"Authorization": f"Bearer {TOKEN}"}):
            with self.subTest(headers=list(headers)):
                self.assertEqual(self.client.get("/api/settings", headers=headers).status_code, 200)

    def test_public_routes_stay_open(self):
        for route in ("/api/health", "/", "/static/style.css"):
            with self.subTest(route=route):
                self.assertEqual(self.client.get(route).status_code, 200)

    def test_token_in_a_query_string_is_not_accepted(self):
        self.assertEqual(self.client.get(f"/api/settings?token={TOKEN}").status_code, 401)

    def test_browser_login_sets_a_protected_cookie_that_is_not_the_token(self):
        wrong = self.client.post("/api/session", json={"token": "wrong"})
        self.assertEqual(wrong.status_code, 401)
        self.assertNotIn("set-cookie", wrong.headers)

        response = self.client.post("/api/session", json={"token": TOKEN})
        self.assertEqual(response.status_code, 204)
        cookie = response.headers["set-cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=strict", cookie)
        self.assertNotIn(TOKEN, cookie)
        self.assertEqual(self.client.get("/api/settings").status_code, 200)

    def test_forged_cookie_is_refused(self):
        self.client.cookies.set("amm_session", "forged")
        self.assertEqual(self.client.get("/api/settings").status_code, 401)

    def test_a_session_ends_on_the_server_when_it_expires(self):
        """A16: the server keeps each session's expiry and checks it on every request."""
        lifetime = main.SESSION_LIFETIME_SECONDS
        self.client.cookies.set("amm_session", main._api_guard.issue_session(now=time.time() - lifetime - 1))
        self.assertEqual(self.client.get("/api/settings").status_code, 401)
        self.client.cookies.set("amm_session", main._api_guard.issue_session())
        self.assertEqual(self.client.get("/api/settings").status_code, 200)

    def test_a_session_the_server_never_issued_or_from_an_old_token_is_refused(self):
        self.client.cookies.set("amm_session", "a-made-up-session-id")
        self.assertEqual(self.client.get("/api/settings").status_code, 401)
        self.client.cookies.set("amm_session", main._api_guard.issue_session())
        self.guard_settings(token="a-new-token")
        self.assertEqual(self.client.get("/api/settings").status_code, 401)

    def test_signing_out_ends_only_that_session(self):
        mine, other = main._api_guard.issue_session(), main._api_guard.issue_session()
        self.client.cookies.set("amm_session", mine)
        self.assertEqual(self.client.delete("/api/session").status_code, 204)
        self.assertFalse(main._api_guard.session_is_valid(mine))
        self.assertTrue(main._api_guard.session_is_valid(other))

    def test_sessions_outlive_a_restart_and_are_kept_only_as_hashes(self):
        session = main._api_guard.issue_session()
        restarted = ApiGuard(token=TOKEN, sessions=main._JsonStore(main.DATA_DIR / "sessions.json", dict))
        self.assertTrue(restarted.session_is_valid(session))
        self.assertNotIn(session, (main.DATA_DIR / "sessions.json").read_text())

    def test_repeated_wrong_tokens_make_a_client_wait(self):
        """A16: the delay alone didn't limit guesses sent in parallel."""
        with mock.patch.object(main, "_FAILED_LOGIN_DELAY_S", 0):
            statuses = [self.client.post("/api/session", json={"token": "wrong"}).status_code
                        for _ in range(main._FAILED_LOGIN_LIMIT)]
            blocked = self.client.post("/api/session", json={"token": TOKEN})
        self.assertEqual(statuses, [401] * main._FAILED_LOGIN_LIMIT)
        self.assertEqual(blocked.status_code, 429, "even the right token waits once the limit is reached")

    def test_https_login_marks_the_cookie_secure(self):
        response = self.client.post("/api/session", json={"token": TOKEN},
                                    headers={"X-Forwarded-Proto": "https"})
        self.assertIn("Secure", response.headers["set-cookie"])


class OriginAndHostTest(GuardFixture):
    def test_no_token_configured_keeps_the_api_open_for_same_origin_clients(self):
        self.assertEqual(self.client.get("/api/settings").status_code, 200)
        same_origin = self.client.get("/api/settings", headers={
            "Host": "192.0.2.10:8887", "Origin": "http://192.0.2.10:8887"})
        self.assertEqual(same_origin.status_code, 200)

    def test_cross_origin_writes_are_refused(self):
        response = self.client.post("/api/settings", json={}, headers={
            "Host": "192.0.2.10:8887", "Origin": "https://evil.example"})
        self.assertEqual(response.status_code, 403)

    def test_cross_site_fetch_metadata_is_refused_even_for_reads(self):
        response = self.client.get("/api/history", headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(response.status_code, 403)

    def test_rebinding_domain_is_refused_without_a_token(self):
        response = self.client.get("/", headers={"Host": "attacker.example:8887"})
        self.assertEqual(response.status_code, 403)
        self.assertIn("AMM_ALLOWED_HOSTS", response.text)

    def test_local_style_hosts_are_accepted(self):
        for host in ("localhost:8887", "127.0.0.1:8887", "[::1]:8887", "192.0.2.10",
                     "nas", "nas.local", "amm.localhost"):
            with self.subTest(host=host):
                self.assertEqual(self.client.get("/api/health", headers={"Host": host}).status_code, 200)

    def test_listed_proxy_domain_is_accepted(self):
        self.guard_settings(token="", hosts={"amm.example.com"})
        headers = {"Host": "amm.example.com", "Origin": "https://amm.example.com"}
        self.assertEqual(self.client.post("/api/settings", json={}, headers=headers).status_code, 200)

    def test_any_domain_is_accepted_once_a_token_protects_the_api(self):
        self.guard_settings(token=TOKEN)
        response = self.client.get("/api/health", headers={"Host": "amm.example.com"})
        self.assertEqual(response.status_code, 200)

    def test_cross_origin_login_is_refused(self):
        self.guard_settings(token=TOKEN)
        response = self.client.post("/api/session", json={"token": TOKEN}, headers={
            "Host": "192.0.2.10:8887", "Origin": "https://evil.example"})
        self.assertEqual(response.status_code, 403)


if __name__ == "__main__":
    unittest.main()
