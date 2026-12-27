"""F19: one list of backend settings, and every launcher and document follows it."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

REPOSITORY = Path(__file__).resolve().parent.parent
OPTIONS = json.loads((REPOSITORY / "app" / "backend-options.json").read_text())["options"]
BY_NAME = {option["name"]: option for option in OPTIONS}
# Set by the launchers themselves, or diagnostic acknowledgements; not user settings.
LAUNCHER_INTERNAL = {"AMM_NATIVE", "AMM_HOME", "AMM_VERSION", "AMM_FFMPEG", "AMM_FFPROBE",
                     "AMM_MKVPROPEDIT", "AMM_MKVEXTRACT", "AMM_ATOMICPARSLEY", "DATA_DIR",
                     "AMM_ALLOW_MULTIWORKER"}
READ_PATTERN = re.compile(r"os\.(?:getenv|environ\.get)\(\s*\"([A-Z_]+)\"")
COMPOSE_DEFAULT = re.compile(r"^\$\{([A-Z_]+):-(.*)\}$")


def names_read_by_the_backend() -> set[str]:
    return {name for path in (REPOSITORY / "app").rglob("*.py")
            for name in READ_PATTERN.findall(path.read_text(encoding="utf-8"))}


def compose_environment() -> dict[str, str]:
    service = yaml.safe_load((REPOSITORY / "docker-compose.yml").read_text())["services"]
    entries = next(iter(service.values()))["environment"]
    return dict(entry.split("=", 1) for entry in entries)


def compose_service() -> dict:
    return next(iter(yaml.safe_load((REPOSITORY / "docker-compose.yml").read_text())["services"].values()))


# What the container's root start needs and nothing more (tests/docker/test_identity.sh
# starts the image with exactly these).
STARTUP_CAPABILITIES = ["CHOWN", "DAC_READ_SEARCH", "SETGID", "SETUID"]


class HardeningTest(unittest.TestCase):
    def test_the_shipped_compose_file_drops_every_capability_it_does_not_need(self):
        service = compose_service()
        self.assertEqual(service.get("cap_drop"), ["ALL"])
        self.assertEqual(service.get("cap_add"), STARTUP_CAPABILITIES)
        self.assertEqual(service.get("security_opt"), ["no-new-privileges:true"])
        self.assertNotIn("privileged", service)

    def test_the_guide_and_the_container_test_name_the_same_capabilities(self):
        guide = (REPOSITORY / "DEPLOYMENT.md").read_text(encoding="utf-8")
        listed = "cap_add:\n" + "".join(f"  - {name}\n" for name in STARTUP_CAPABILITIES)
        self.assertIn(listed, guide)
        container_test = (REPOSITORY / "tests" / "docker" / "test_identity.sh").read_text(encoding="utf-8")
        self.assertIn(" ".join(f"--cap-add {name}" for name in STARTUP_CAPABILITIES), container_test)


class ContractTest(unittest.TestCase):
    def test_every_setting_the_backend_reads_is_listed(self):
        unlisted = names_read_by_the_backend() - set(BY_NAME) - LAUNCHER_INTERNAL
        self.assertEqual(unlisted, set())

    def test_every_listed_setting_is_actually_read(self):
        self.assertEqual(set(BY_NAME) - names_read_by_the_backend(), set())

    def test_compose_passes_every_compose_option(self):
        environment = compose_environment()
        for option in OPTIONS:
            if not option["compose"]:
                continue
            with self.subTest(option=option["name"]):
                self.assertIn(option["name"], environment)
                match = COMPOSE_DEFAULT.match(environment[option["name"]])
                self.assertIsNotNone(match, "passed from .env by interpolation")
                self.assertEqual(match.group(1), option["name"])
                self.assertIn(match.group(2), ("", option["default"]), "no second, different default")

    def test_env_example_mentions_every_compose_option(self):
        text = (REPOSITORY / ".env.example").read_text()
        for option in OPTIONS:
            if option["compose"]:
                with self.subTest(option=option["name"]):
                    self.assertRegex(text, rf"(?m)^#?\s*{option['name']}=")

    def test_the_readme_documents_every_option_with_its_default(self):
        text = (REPOSITORY / "README.md").read_text()
        for option in OPTIONS:
            with self.subTest(option=option["name"]):
                row = re.search(rf"(?m)^\| `{option['name']}`[^|]*\| ([^|]*) \|", text)
                self.assertIsNotNone(row, "documented")
                if option["default"] and option["name"] != "AMM_EMBED_STAGING":
                    self.assertIn(f"`{option['default']}`", row.group(1))


EFFECTIVE = """
import json, app.main as m, app.core.matcher as matcher, app.api.stashdb as stashdb
print(json.dumps({
    "update": m._AMM_UPDATE_CHECK, "posters": m._FETCH_POSTERS, "probe": m._SCAN_PROBE_DURATION,
    "workers": m._SCAN_WORKERS, "phash_scan": m._SCAN_PHASH, "algorithm": stashdb._PHASH_ALGO,
    "phash_timeout": stashdb.PHASH_MATCH_TIMEOUT, "cache": m._MATCH_CACHE_MAX,
    "history": m.history._max_entries, "days": matcher.DATE_TOLERANCE_DAYS,
    "concurrency": m._effective_embed_concurrency(), "artwork": sorted(m._ARTWORK_ALLOWED_HOSTS),
}))
"""
DEFAULTS = {"update": True, "posters": True, "probe": True, "workers": 8, "phash_scan": False,
            "algorithm": "sprite", "phash_timeout": 90, "cache": 50000, "history": 10000, "days": 7,
            "concurrency": 3, "artwork": []}


class EffectiveValueTest(unittest.TestCase):
    def start(self, settings):
        environment = {key: value for key, value in os.environ.items() if key not in BY_NAME}
        environment.update(settings, DATA_DIR=tempfile.mkdtemp(prefix="amm-config-"), AMM_NATIVE="1",
                           AMM_UPDATE_CHECK=settings.get("AMM_UPDATE_CHECK", "0"),
                           PYTHONPATH=str(REPOSITORY), PYTHONDONTWRITEBYTECODE="1")
        if "AMM_UPDATE_CHECK" not in settings:
            environment.pop("AMM_UPDATE_CHECK")
        done = subprocess.run([sys.executable, "-c", EFFECTIVE], env=environment, cwd=REPOSITORY,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout.strip().splitlines()[-1]), done.stdout

    def test_an_option_compose_leaves_empty_means_its_default(self):
        values, _ = self.start({option["name"]: "" for option in OPTIONS})
        self.assertEqual(values, DEFAULTS)

    def test_set_values_take_effect(self):
        values, _ = self.start({
            "AMM_UPDATE_CHECK": "0", "AMM_FETCH_POSTERS": "0", "AMM_SCAN_PROBE_DURATION": "0",
            "AMM_SCAN_WORKERS": "3", "AMM_SCAN_PHASH": "1", "AMM_PHASH_ALGO": "frame",
            "AMM_MATCH_CACHE_MAX": "10", "AMM_HISTORY_MAX": "20", "AMM_DATE_TOLERANCE_DAYS": "2",
            "AMM_EMBED_CONCURRENCY": "5", "AMM_ARTWORK_ALLOWED_HOSTS": "images.lan"})
        self.assertEqual(values, {"update": False, "posters": False, "probe": False, "workers": 3,
                                  "phash_scan": True, "algorithm": "frame", "phash_timeout": 20,
                                  "cache": 10, "history": 20, "days": 2, "concurrency": 5,
                                  "artwork": ["images.lan"]})

    def test_the_startup_report_names_settings_but_never_shows_a_secret(self):
        script = "import app.main as m; m._report_environment_settings()"
        environment = {key: value for key, value in os.environ.items() if key not in BY_NAME}
        environment.update(DATA_DIR=tempfile.mkdtemp(prefix="amm-config-"), AMM_NATIVE="1",
                           PYTHONPATH=str(REPOSITORY), TPDB_API_KEY="tpdb-secret-value",
                           STASHDB_API_KEY="stash-secret-value", AMM_API_TOKEN="token-secret-value",
                           AMM_FETCH_POSTERS="0", AMM_UPDATE_CHECK="0")
        output = subprocess.run([sys.executable, "-c", script], env=environment, cwd=REPOSITORY,
                                capture_output=True, text=True, timeout=60).stdout
        line = next(row for row in output.splitlines() if "settings from the environment" in row)
        self.assertIn("AMM_FETCH_POSTERS=0", line)
        self.assertIn("TPDB_API_KEY=set", line)
        for secret in ("tpdb-secret-value", "stash-secret-value", "token-secret-value"):
            self.assertNotIn(secret, output)


@unittest.skipUnless(shutil.which("docker"), "needs docker compose")
class ComposeFixtureTest(unittest.TestCase):
    def test_values_set_in_dot_env_reach_the_container_and_unset_ones_stay_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env"
            env_file.write_text("AMM_FETCH_POSTERS=0\nAMM_SCAN_WORKERS=4\nAMM_PHASH_ALGO=frame\n")
            done = subprocess.run(["docker", "compose", "-f", str(REPOSITORY / "docker-compose.yml"),
                                   "--env-file", str(env_file), "config", "--format", "json"],
                                  capture_output=True, text=True, timeout=60,
                                  # Compose prefers the shell's values to .env, so clear them.
                                  env={key: value for key, value in os.environ.items()
                                       if key not in BY_NAME})
            if done.returncode != 0:
                self.skipTest(f"docker compose unavailable: {done.stderr[:80]}")
            service = next(iter(json.loads(done.stdout)["services"].values()))
            environment = service["environment"]
        self.assertEqual(environment["AMM_FETCH_POSTERS"], "0")
        self.assertEqual(environment["AMM_SCAN_WORKERS"], "4")
        self.assertEqual(environment["AMM_PHASH_ALGO"], "frame")
        self.assertEqual(environment["AMM_HISTORY_MAX"], "", "unset: the app's default applies")
        self.assertEqual(environment["AMM_UPDATE_CHECK"], "1")


if __name__ == "__main__":
    unittest.main()
