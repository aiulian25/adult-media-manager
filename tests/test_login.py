"""A browser from another machine signs in with the app's own password.

    python -m unittest tests.test_login

The password is generated once and shown once, only its hash is stored, wrong
guesses earn a wait, and changing it signs every other device out. A browser on the
server's own machine is not asked; a script may send AMM_API_TOKEN instead.
"""

import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-login-test-"))
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

import app.main as main  # noqa: E402
from app.core import login  # noqa: E402
from app.core.api_guard import SESSION_COOKIE, SESSION_PATH, TOKEN_HEADER  # noqa: E402
from tests.settled_client import SettledClient  # noqa: E402

GOOD_PASSWORD = "Correct-Horse-7-battery"
OTHER_PASSWORD = "Another-Horse-8-staple"
TOKEN = "a-test-token"
OWNER_ONLY = 0o600
# RFC 5737 documentation addresses: another machine on the network.
REMOTE_ADDRESS = "192.0.2.10"
REMOTE_URL = "http://192.0.2.20:8887"
PROTECTED_ROUTE = "/api/settings"
FAST_SCRYPT_COST = 2 ** 4
WEAK_PASSWORDS = {
    "Short-1a": [login.NEEDS_LENGTH],
    "no-uppercase-here-1": [login.NEEDS_UPPERCASE],
    "NO-LOWERCASE-HERE-1": [login.NEEDS_LOWERCASE],
    "No-Digits-In-This-One": [login.NEEDS_DIGIT],
    "NoSymbolsInThisOne123": [login.NEEDS_SYMBOL],
    "Aa1-" + "x" * login.MAX_LENGTH: [login.NEEDS_SHORTER],
}


class PasswordCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.file = Path(directory.name) / "password.json"
        patcher = mock.patch.object(login, "SCRYPT_COST", FAST_SCRYPT_COST)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.login = login.PasswordLogin(self.file)
        self.generated = self.login.ensure_password()

    def set_password(self, password):
        self.login.change_password(self.generated, password)


class GeneratedPasswordTest(PasswordCase):
    def test_it_meets_the_policy_and_is_shown_only_once(self):
        self.assertEqual(login.weaknesses(self.generated), [])
        self.assertIsNone(self.login.ensure_password())
        self.assertIsNone(login.PasswordLogin(self.file).ensure_password(), "nor after a restart")

    def test_only_a_hash_is_stored_and_only_the_owner_can_read_it(self):
        self.assertNotIn(self.generated, self.file.read_text())
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), OWNER_ONLY)

    def test_an_unusable_file_gets_a_new_password(self):
        self.file.write_text("not json")
        replacement = login.PasswordLogin(self.file).ensure_password()
        self.assertEqual(login.weaknesses(replacement), [])


class VerifyTest(PasswordCase):
    def test_only_the_right_password_passes(self):
        self.login.verify(self.generated)
        for wrong in ("", self.generated + "x", "x" * (login.MAX_LENGTH + 1)):
            with self.subTest(wrong=wrong[:12]), self.assertRaises(login.WrongPassword):
                self.login.verify(wrong)

    def test_wrong_passwords_in_a_row_earn_a_wait_that_ends(self):
        with mock.patch.object(login.time, "monotonic", return_value=1000.0) as clock:
            for _ in range(login.MAX_FAILURES):
                with self.assertRaises(login.WrongPassword):
                    self.login.verify("wrong")
            with self.assertRaises(login.TooManyAttempts) as refused:
                self.login.verify(self.generated)
            self.assertEqual(refused.exception.seconds_left, login.LOCKOUT_SECONDS + 1)
            clock.return_value += login.LOCKOUT_SECONDS
            self.login.verify(self.generated)

    def test_wrong_passwords_count_against_the_client_they_came_from(self):
        for _ in range(login.MAX_FAILURES):
            with self.assertRaises(login.WrongPassword):
                self.login.verify("wrong", "192.0.2.1")
        with self.assertRaises(login.TooManyAttempts):
            self.login.verify(self.generated, "192.0.2.1")
        self.login.verify(self.generated, "192.0.2.2")
        self.login.verify(self.generated)

    def test_a_right_password_clears_only_that_clients_count(self):
        for client in ("192.0.2.1", "192.0.2.2"):
            for _ in range(login.MAX_FAILURES - 1):
                with self.assertRaises(login.WrongPassword):
                    self.login.verify("wrong", client)
        self.login.verify(self.generated, "192.0.2.1")
        with self.assertRaises(login.WrongPassword):
            self.login.verify("wrong", "192.0.2.1")
        with self.assertRaises(login.WrongPassword):
            self.login.verify("wrong", "192.0.2.2")
        with self.assertRaises(login.TooManyAttempts):
            self.login.verify(self.generated, "192.0.2.2")
        self.login.verify(self.generated, "192.0.2.1")

    def test_the_count_is_kept_for_a_limited_number_of_clients(self):
        with mock.patch.object(login, "MAX_COUNTED_CLIENTS", 3), mock.patch.object(login, "_matches", return_value=False):
            for _ in range(login.MAX_FAILURES):
                with self.assertRaises(login.WrongPassword):
                    self.login.verify("wrong", "first")
            for client in ("second", "third"):
                with self.assertRaises(login.WrongPassword):
                    self.login.verify("wrong", client)
            with self.assertRaises(login.TooManyAttempts):
                self.login.verify("wrong", "first")
            self.assertEqual(len(self.login._attempts), 3)
            with self.assertRaises(login.WrongPassword):
                self.login.verify("wrong", "fourth")
            self.assertEqual(list(self.login._attempts), ["second", "third", "fourth"], "the longest ago is forgotten")
            for client in ("second", "fifth"):
                with self.assertRaises(login.WrongPassword):
                    self.login.verify("wrong", client)
            self.assertEqual(list(self.login._attempts), ["fourth", "second", "fifth"],
                             "longest ago by its last wrong password, not its first")

    def test_a_right_password_clears_the_count(self):
        for _ in range(login.MAX_FAILURES - 1):
            with self.assertRaises(login.WrongPassword):
                self.login.verify("wrong")
        self.login.verify(self.generated)
        with self.assertRaises(login.WrongPassword):
            self.login.verify("wrong")


class ChangeTest(PasswordCase):
    def test_a_weak_password_is_refused_with_what_it_needs(self):
        for weak, missing in WEAK_PASSWORDS.items():
            with self.subTest(weak=weak[:24]), self.assertRaises(login.WeakPassword) as refused:
                self.set_password(weak)
            self.assertEqual(refused.exception.missing, missing)
        self.login.verify(self.generated)

    def test_the_new_password_must_differ_and_the_current_one_be_right(self):
        with self.assertRaises(login.WeakPassword) as refused:
            self.set_password(self.generated)
        self.assertEqual(refused.exception.missing, [login.NEEDS_DIFFERENT])
        with self.assertRaises(login.WrongPassword):
            self.login.change_password("not the current one", GOOD_PASSWORD)

    def test_a_change_replaces_the_password_and_the_stamp_sessions_hang_on(self):
        before = self.login.stamp()
        self.set_password(GOOD_PASSWORD)
        self.assertNotEqual(self.login.stamp(), before)
        self.login.verify(GOOD_PASSWORD)
        with self.assertRaises(login.WrongPassword):
            self.login.verify(self.generated)
        self.assertEqual(login.PasswordLogin(self.file).stamp(), self.login.stamp(), "it survives a restart")


class ServerCase(PasswordCase):
    """The app with password sign-in on, a browser on another machine and one on this one."""

    def setUp(self):
        super().setUp()
        self.set_password(GOOD_PASSWORD)
        self.guard_settings(password_login=True, password_stamp=self.login.stamp, token="",
                            allowed_hosts=frozenset())
        patcher = mock.patch.object(main, "_login", self.login)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.remote = self.remote_browser()
        self.local = SettledClient(main.app)

    def guard_settings(self, **settings):
        for name, value in settings.items():
            patcher = mock.patch.object(main._api_guard, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def remote_browser(self):
        return SettledClient(main.app, base_url=REMOTE_URL, client=(REMOTE_ADDRESS, 40000))

    def sign_in(self, browser, password=GOOD_PASSWORD, **fields):
        return browser.post(SESSION_PATH, json={"password": password, **fields})


class WhoIsAskedTest(ServerCase):
    def test_wrong_passwords_from_one_machine_do_not_lock_another_out(self):
        other = SettledClient(main.app, base_url=REMOTE_URL, client=("192.0.2.77", 40000))
        for _ in range(login.MAX_FAILURES):
            self.assertEqual(self.sign_in(other, "wrong").status_code, 401)
        self.assertEqual(self.sign_in(other).status_code, 429, "the machine that guessed waits")
        self.assertEqual(self.sign_in(self.remote).status_code, 204, "the owner, elsewhere, does not")

    def test_wrong_current_passwords_when_changing_it_count_for_that_machine_only(self):
        self.sign_in(self.remote)
        for _ in range(login.MAX_FAILURES):
            self.remote.post(main.PASSWORD_PATH, json={"current": "wrong", "new": "Another-Passw0rd!"})
        waiting = self.remote.post(main.PASSWORD_PATH, json={"current": GOOD_PASSWORD, "new": "Another-Passw0rd!"})
        self.assertEqual(waiting.status_code, 429)
        self.assertEqual(self.sign_in(self.remote_browser()).status_code, 429, "signing in from there waits too")
        self.assertEqual(self.sign_in(self.local).status_code, 204)

    def test_another_machine_must_sign_in_but_the_page_itself_loads(self):
        self.assertEqual(self.remote.get(PROTECTED_ROUTE).status_code, 401)
        self.assertEqual(self.remote.get("/").status_code, 200)
        self.assertEqual(self.remote.get(SESSION_PATH).json()["sign_in"], "password")

    def test_a_browser_on_this_machine_signs_in_too(self):
        """A connection from this machine may be a reverse proxy passing on someone else's request."""
        self.assertEqual(self.local.get(PROTECTED_ROUTE).status_code, 401)
        self.assertEqual(self.sign_in(self.local).status_code, 204)
        self.assertEqual(self.local.get(PROTECTED_ROUTE).status_code, 200)

    def test_a_local_proxy_that_rewrites_the_host_is_not_let_in(self):
        """nginx's bare proxy_pass names its upstream as Host and adds no forwarding header."""
        for host in ("127.0.0.1:8887", "localhost:8887"):
            with self.subTest(host=host):
                proxied = SettledClient(main.app, base_url=f"http://{host}", client=("127.0.0.1", 40000))
                self.assertEqual(proxied.get(PROTECTED_ROUTE).status_code, 401)
                self.assertEqual(proxied.get("/api/health").status_code, 200, "public routes stay open")

    def test_another_machine_cannot_claim_to_be_this_one(self):
        forged = SettledClient(main.app, client=(REMOTE_ADDRESS, 40000))
        self.assertEqual(forged.get(PROTECTED_ROUTE).status_code, 401)

    def test_a_site_re_pointed_at_this_machine_is_not_this_machine(self):
        """DNS rebinding: the connection is local, the name the browser asked for is not."""
        rebound = SettledClient(main.app, base_url="http://rebound.example.com")
        self.assertEqual(rebound.get(PROTECTED_ROUTE).status_code, 401)

    def test_a_domain_name_needs_no_host_list_because_it_needs_the_cookie(self):
        proxied = SettledClient(main.app, base_url="https://amm.example.com", client=(REMOTE_ADDRESS, 40000))
        self.assertEqual(proxied.get(PROTECTED_ROUTE).status_code, 401)

    def test_with_a_token_set_scripts_use_it_and_nothing_is_served_without_a_credential(self):
        self.guard_settings(token=TOKEN)
        self.assertEqual(self.remote.get(PROTECTED_ROUTE, headers={TOKEN_HEADER: TOKEN}).status_code, 200)
        self.assertEqual(self.local.get(PROTECTED_ROUTE).status_code, 401)
        self.assertEqual(self.sign_in(self.remote).status_code, 204, "a browser still uses the password")
        self.assertEqual(self.remote.get(PROTECTED_ROUTE).status_code, 200)

    def test_sign_in_can_be_turned_off_for_a_proxy_that_does_its_own(self):
        self.guard_settings(password_login=False)
        self.assertEqual(self.remote.get(PROTECTED_ROUTE).status_code, 200)
        self.assertIsNone(self.remote.get(SESSION_PATH).json()["sign_in"])
        changed = self.remote.post(main.PASSWORD_PATH, json={"current": GOOD_PASSWORD, "new": OTHER_PASSWORD})
        self.assertEqual(changed.status_code, 404)


class SignInTest(ServerCase):
    def test_the_right_password_lets_this_browser_in(self):
        self.assertEqual(self.sign_in(self.remote, "wrong").status_code, 401)
        self.assertEqual(self.remote.get(PROTECTED_ROUTE).status_code, 401)
        signed_in = self.sign_in(self.remote)
        self.assertEqual(signed_in.status_code, 204)
        cookie = signed_in.headers["set-cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("Max-Age", cookie)
        self.assertNotIn(GOOD_PASSWORD, cookie)
        self.assertEqual(self.remote.get(PROTECTED_ROUTE).status_code, 200)

    def test_a_device_not_kept_signed_in_gets_a_cookie_that_ends_with_the_browser(self):
        cookie = self.sign_in(self.remote, keep=False).headers["set-cookie"]
        self.assertNotIn("Max-Age", cookie)
        self.assertEqual(self.remote.get(PROTECTED_ROUTE).status_code, 200)

    def test_too_many_wrong_passwords_are_told_to_wait(self):
        for _ in range(login.MAX_FAILURES):
            self.assertEqual(self.sign_in(self.remote, "wrong").status_code, 401)
        self.assertEqual(self.sign_in(self.remote).status_code, 429)

    def test_signing_out_ends_the_session_on_the_server(self):
        self.sign_in(self.remote)
        session = self.remote.cookies.get(SESSION_COOKIE)
        self.assertEqual(self.remote.delete(SESSION_PATH).status_code, 204)
        replayed = self.remote_browser()
        self.assertEqual(replayed.get(PROTECTED_ROUTE, headers={"Cookie": f"{SESSION_COOKIE}={session}"}).status_code,
                         401)


class ChangePasswordRouteTest(ServerCase):
    def change(self, browser, current, new):
        return browser.post(main.PASSWORD_PATH, json={"current": current, "new": new})

    def test_it_needs_a_signed_in_browser(self):
        self.assertEqual(self.change(self.remote, GOOD_PASSWORD, OTHER_PASSWORD).status_code, 401)

    def test_a_weak_or_wrong_change_is_refused_and_says_why(self):
        self.sign_in(self.remote)
        weak = self.change(self.remote, GOOD_PASSWORD, "short")
        self.assertEqual(weak.status_code, 400)
        self.assertIn(login.NEEDS_LENGTH, weak.json()["detail"]["missing"])
        self.assertEqual(self.change(self.remote, "not it", OTHER_PASSWORD).status_code, 403)
        self.login.verify(GOOD_PASSWORD)

    def test_a_change_keeps_this_browser_in_and_signs_every_other_out(self):
        other = self.remote_browser()
        self.sign_in(self.remote)
        self.sign_in(other)
        self.assertEqual(self.change(self.remote, GOOD_PASSWORD, OTHER_PASSWORD).status_code, 204)
        self.assertEqual(self.remote.get(PROTECTED_ROUTE).status_code, 200)
        self.assertEqual(other.get(PROTECTED_ROUTE).status_code, 401)
        self.assertEqual(self.sign_in(other, GOOD_PASSWORD).status_code, 401)
        self.assertEqual(self.sign_in(other, OTHER_PASSWORD).status_code, 204)


class StartupTest(PasswordCase):
    def test_a_new_password_is_printed_once_and_never_again(self):
        fresh = login.PasswordLogin(self.file.with_name("fresh.json"))
        with mock.patch.object(main, "_login", fresh), mock.patch("builtins.print") as printed:
            main._announce_new_password()
            main._announce_new_password()
        self.assertEqual(printed.call_count, 1)
        shown = printed.call_args.args[0]
        fresh.verify(shown.split("once: ")[1].splitlines()[0])


if __name__ == "__main__":
    unittest.main()
