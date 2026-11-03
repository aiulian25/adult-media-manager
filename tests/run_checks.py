#!/usr/bin/env python3
"""
Regression gate: one command, one PASS/FAIL/SKIP line per check.

    npm run check            a missing browser or tool is reported as SKIP
    npm run check:ci         every SKIP is a failure

Needs the packages from requirements.lock (a local .venv is used when present),
and for the browser step `npm ci` and Chrome. No services, keys, real media or
settings: every server and guard gets its own empty data directory.

Container identity is separate because it needs an image:
    IMAGE=<image> USE_REPO_ENTRYPOINT=0 tests/docker/test_identity.sh
"""

import argparse
import ast
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parent.parent
PASS = "PASS"
FAIL = "FAIL"
SKIP = "SKIP"

# The exit code meaning "could not run", shared with the browser guards.
EXIT_SKIPPED = 77
CHECK_TIMEOUT_SECONDS = 600
SERVER_START_TIMEOUT_SECONDS = 60
SERVER_POLL_SECONDS = 0.5
FAILURE_OUTPUT_LINES = 40

# Each needs the network and has its own section in the release runbook.
NETWORK_GUARDS = {
    "fonts-freshness-check.py",
    "ffmpeg-freshness-check.py",
    "ffmpeg-pin-check.py",
}
BROWSER_GUARD_MARKER = "require('puppeteer"
CHROME_NAMES = ("google-chrome", "chromium", "chromium-browser")
UNIT_SKIP_PATTERN = re.compile(r"skipped=(\d+)")
# unittest -v: "test_name (module.Class.test_name) ... skipped 'reason'"
SKIPPED_TEST_PATTERN = re.compile(r"^(\w+) \(([\w.]+)\) \.\.\. skipped '(.*)'$", re.MULTILINE)


@dataclass
class Result:
    name: str
    status: str
    detail: str = ""


def python_interpreter() -> str:
    # bundled-packages/ may hold another architecture's wheels, so it is never used.
    virtual_environment = REPOSITORY / ".venv" / "bin" / "python3"
    return str(virtual_environment) if virtual_environment.exists() else sys.executable


# Each check gets its own throwaway data folder, all inside this one, which the
# run removes when it ends; one folder per check used to be left behind every run.
# It is the checks' TMPDIR too, so what they create there goes with it.
_CHECK_DATA = tempfile.TemporaryDirectory(prefix="amm-check-", ignore_cleanup_errors=True)


def isolated_environment(**extra: str) -> dict:
    environment = {
        **os.environ,
        "DATA_DIR": tempfile.mkdtemp(dir=_CHECK_DATA.name),
        "TMPDIR": _CHECK_DATA.name,
        "AMM_NATIVE": "1",
        "AMM_UPDATE_CHECK": "0",
        "AMM_API_TOKEN": "",
        "PYTHONPATH": str(REPOSITORY),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    return {**environment, **extra}


def run(command: list[str], **extra_environment: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        command,
        cwd=REPOSITORY,
        env=isolated_environment(**extra_environment),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=CHECK_TIMEOUT_SECONDS,
    )


def tail(output: str) -> str:
    return "\n".join(output.splitlines()[-FAILURE_OUTPUT_LINES:])


def result_of_command(name: str, command: list[str], **extra_environment: str) -> Result:
    try:
        completed = run(command, **extra_environment)
    except subprocess.TimeoutExpired:
        return Result(name, FAIL, f"no result after {CHECK_TIMEOUT_SECONDS} s")
    if completed.returncode == EXIT_SKIPPED:
        return Result(name, SKIP, completed.stdout.strip())
    if completed.returncode != 0:
        return Result(name, FAIL, tail(completed.stdout))
    return Result(name, PASS)


def tracked_style_files(*patterns: str) -> list[Path]:
    return sorted(path for pattern in patterns for path in REPOSITORY.glob(pattern))


def check_python_syntax() -> Result:
    errors = []
    for path in tracked_style_files("app/**/*.py", "tests/**/*.py", "tools/*.py"):
        try:
            ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError as error:
            errors.append(f"{path.relative_to(REPOSITORY)}:{error.lineno}: {error.msg}")
    return Result("syntax: python", FAIL if errors else PASS, "\n".join(errors))


def check_each_file(name: str, command: list[str], paths: list[Path]) -> Result:
    errors = []
    for path in paths:
        completed = run([*command, str(path)])
        if completed.returncode != 0:
            errors.append(completed.stdout.strip())
    return Result(name, FAIL if errors else PASS, "\n".join(errors))


def check_locale_files() -> Result:
    errors = []
    for path in tracked_style_files("app/static/locales/*.json"):
        try:
            json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as error:
            errors.append(f"{path.relative_to(REPOSITORY)}: {error}")
    return Result("syntax: locale json", FAIL if errors else PASS, "\n".join(errors))


def check_unit_tests() -> Result:
    name = "unit tests"
    completed = run([python_interpreter(), "-m", "unittest", "discover", "-v", "-s", "tests", "-p", "test_*.py"])
    if completed.returncode != 0:
        return Result(name, FAIL, tail(completed.stdout))
    skipped = UNIT_SKIP_PATTERN.search(completed.stdout)
    if skipped:
        which = [f"{location}: {reason}" for _, location, reason in SKIPPED_TEST_PATTERN.findall(completed.stdout)]
        return Result(name, SKIP, "\n".join([f"{skipped.group(1)} tests skipped:", *which]))
    return Result(name, PASS)


def guards() -> list[Path]:
    found = tracked_style_files("tools/*-check.py", "tools/*-check.js")
    return [path for path in found if path.name not in NETWORK_GUARDS]


def needs_browser(guard: Path) -> bool:
    return BROWSER_GUARD_MARKER in guard.read_text(encoding="utf-8")


def guard_command(guard: Path) -> list[str]:
    runner = python_interpreter() if guard.suffix == ".py" else "node"
    return [runner, str(guard)]


def check_offline_guards() -> list[Result]:
    return [
        result_of_command(f"guard: {guard.name}", guard_command(guard))
        for guard in guards()
        if not needs_browser(guard)
    ]


def find_chrome() -> str | None:
    configured = os.environ.get("CHROME_PATH")
    if configured:
        return configured if Path(configured).exists() else None
    return next(filter(None, map(shutil.which, CHROME_NAMES)), None)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def wait_until_healthy(url: str, server: subprocess.Popen) -> bool:
    deadline = time.monotonic() + SERVER_START_TIMEOUT_SECONDS
    while time.monotonic() < deadline and server.poll() is None:
        try:
            with urllib.request.urlopen(f"{url}/api/health", timeout=SERVER_POLL_SECONDS):
                return True
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            time.sleep(SERVER_POLL_SECONDS)
    return False


def check_browser_guards() -> list[Result]:
    browser_guards = [guard for guard in guards() if needs_browser(guard)]
    chrome = find_chrome()
    if not chrome:
        reason = "no Chrome found; install it or set CHROME_PATH"
        return [Result(f"browser: {guard.name}", SKIP, reason) for guard in browser_guards]

    port = free_port()
    url = f"http://127.0.0.1:{port}"
    server = subprocess.Popen(
        [python_interpreter(), "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=REPOSITORY,
        env=isolated_environment(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        if not wait_until_healthy(url, server):
            return [Result("browser: test server", FAIL, "the server did not become healthy")]
        return [
            result_of_command(f"browser: {guard.name}", guard_command(guard), AMM_URL=url, CHROME_PATH=chrome)
            for guard in browser_guards
        ]
    finally:
        server.terminate()
        server.wait()


def run_all_checks() -> list[Result]:
    javascript = tracked_style_files("app/static/js/*.js", "electron/*.js", "tools/*.js")
    shell = tracked_style_files("*.sh", "tests/docker/*.sh")
    return [
        check_python_syntax(),
        check_each_file("syntax: javascript", ["node", "--check"], javascript),
        check_each_file("syntax: shell", ["bash", "-n"], shell),
        check_locale_files(),
        check_unit_tests(),
        *check_offline_guards(),
        *check_browser_guards(),
    ]


def is_failure(result: Result, strict: bool) -> bool:
    return result.status == FAIL or (strict and result.status == SKIP)


def report(results: list[Result], strict: bool) -> int:
    for result in results:
        print(f"{result.status}  {result.name}")
        if result.detail:
            print("".join(f"      {line}\n" for line in result.detail.splitlines()), end="")

    counts = {status: sum(item.status == status for item in results) for status in (PASS, FAIL, SKIP)}
    print(f"\n{counts[PASS]} passed, {counts[FAIL]} failed, {counts[SKIP]} skipped")
    print(f"Not run (need the network): {', '.join(sorted(NETWORK_GUARDS))}")
    if any(is_failure(result, strict) for result in results):
        print("GATE FAILED: do not release" + (" (strict: a skip counts as a failure)" if strict else ""))
        return 1
    print("GATE PASSED" + (", with skips" if counts[SKIP] else ""))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Run every offline regression check.")
    parser.add_argument("--strict", action="store_true", help="treat a skipped check as a failure")
    strict = parser.parse_args().strict
    try:
        return report(run_all_checks(), strict)
    finally:
        _CHECK_DATA.cleanup()


if __name__ == "__main__":
    sys.exit(main())
