#!/usr/bin/env python3
"""
Is the pinned ffmpeg still downloadable — and is there a newer build of it?

    python3 tools/ffmpeg-freshness-check.py

Exit 0 = the build can still get its pinned ffmpeg (a newer build is reported as
a NOTICE, not a failure — bumping is your decision).
Exit 1 = the pinned release no longer lists the pinned files with the pinned
sha256, so the Docker build AND prepare-build.sh will fail. Fix before building.

Why this file exists
--------------------
Every build target ships the same ffmpeg, a BtbN GPL build pinned by release,
build and sha256 per architecture, fetched from GitHub by both the Dockerfile and
`prepare-build.sh`. Two things can go wrong, and neither announces itself:

  1. **The pin stops being downloadable.** BtbN publishes a build every day and
     prunes them, keeping each month's last build for about two years. A pin on
     a month-end build is safe for that long; any other pin can vanish within
     days, and with it every build, on every target.
  2. **Security drift.** No package manager tracks this binary, so trivy cannot
     see its bundled codec libraries and apt never updates them. The only way
     this app gets an ffmpeg fix is someone bumping the pin — which means someone
     has to notice a newer build exists.

Cheap by design: reads release metadata from the GitHub API (GitHub records each
file's sha256), rather than downloading ~280 MB of tarballs.

Bumping: pick the newest month-end `autobuild-*` release, then update BOTH
`Dockerfile` (FFMPEG_RELEASE, FFMPEG_BUILD, FFMPEG_BRANCH and the two SHA values)
and `prepare-build.sh` (the FFSTATIC_* values), then run
`tools/ffmpeg-pin-check.py` to confirm they agree.
"""

import calendar
import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
API = "https://api.github.com/repos/BtbN/FFmpeg-Builds/releases"
ARCH_NAMES = {"linux64": "x86_64", "linuxarm64": "aarch64"}
TIMEOUT_SECONDS = 30
RELEASES_PER_PAGE = 100
MONTH_END_TAG = re.compile(r"^autobuild-(\d{4})-(\d{2})-(\d{2})-")

failures: list[str] = []
notices: list[str] = []


def check(ok: bool, label: str, detail: str = "") -> None:
    print(f"  {'PASS' if ok else 'FAIL'}  {label}{'  — ' + detail if detail else ''}")
    if not ok:
        failures.append(label)


def pins() -> dict:
    prepare = (ROOT / "prepare-build.sh").read_text(encoding="utf-8")
    found = {name: re.search(rf'^FFSTATIC_{name}="([^"]+)"$', prepare, re.M).group(1)
             for name in ("RELEASE", "BUILD", "BRANCH")}
    found["SHA256"] = {
        "linuxarm64": re.search(r'aarch64\)\s*FFSTATIC_ARCHNAME="linuxarm64"\s*\n\s*FFSTATIC_SHA256="([0-9a-f]{64})"',
                                prepare).group(1),
        "linux64": re.search(r'\*\)\s*FFSTATIC_ARCHNAME="linux64"\s*\n\s*FFSTATIC_SHA256="([0-9a-f]{64})"',
                             prepare).group(1),
    }
    return found


def get_json(url: str):
    request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        return json.load(response)


def is_month_end(tag: str) -> bool:
    match = MONTH_END_TAG.match(tag)
    if not match:
        return False
    year, month, day = map(int, match.groups())
    return day == calendar.monthrange(year, month)[1]


def asset_name(build: str, arch: str, branch: str) -> str:
    return f"{build}-{arch}-gpl-{branch}.tar.xz"


def main() -> int:
    pinned = pins()
    print(f"  pinned: {pinned['BUILD']} (branch {pinned['BRANCH']}) from {pinned['RELEASE']}")
    try:
        release = get_json(f"{API}/tags/{pinned['RELEASE']}")
    except urllib.error.HTTPError as error:
        if error.code != 404:
            print(f"  SKIP  GitHub answered HTTP {error.code} — freshness not verified.")
            return 0
        release = None
    except (urllib.error.URLError, TimeoutError, OSError):
        print("  SKIP  GitHub unreachable — freshness not verified.")
        print("        Re-run with network access before building or pushing.")
        return 0

    assets = {asset["name"]: asset for asset in (release or {}).get("assets", [])}
    for arch, machine in ARCH_NAMES.items():
        name = asset_name(pinned["BUILD"], arch, pinned["BRANCH"])
        listed = assets.get(name)
        digest = (listed or {}).get("digest") or ""
        check(listed is not None and digest == f"sha256:{pinned['SHA256'][arch]}",
              f"{machine}: the pinned file is still published with the pinned sha256",
              "listed, digest matches" if listed and digest.endswith(pinned["SHA256"][arch])
              else "listed, DIGEST DIFFERS" if listed else "NOT LISTED")

    if not is_month_end(pinned["RELEASE"]):
        notices.append(f"{pinned['RELEASE']} is not a month-end build, and BtbN prunes those within "
                       f"days. Pin the month's last autobuild instead.")

    try:
        releases = get_json(f"{API}?per_page={RELEASES_PER_PAGE}")
    except (urllib.error.URLError, TimeoutError, OSError):
        return 1 if failures else 0
    month_ends = [entry for entry in releases if is_month_end(entry["tag_name"])]
    newest = max(month_ends, key=lambda entry: entry["tag_name"], default=None)
    if newest is None:
        return 1 if failures else 0
    same_branch = [asset["name"] for asset in newest["assets"]
                   if asset["name"].endswith(f"-linux64-gpl-{pinned['BRANCH']}.tar.xz")]
    if same_branch and not same_branch[0].startswith(pinned["BUILD"] + "-"):
        notices.append(f"{newest['tag_name']} has a newer {pinned['BRANCH']} build: {same_branch[0]}. "
                       f"No package manager updates this binary, so a bump is the ONLY way this app "
                       f"picks up an ffmpeg fix — review the changes before deciding.")
    branches = {match.group(1) for asset in newest["assets"]
                if (match := re.search(r"-linux64-gpl-(\d+\.\d+)\.tar\.xz$", asset["name"]))}
    newer_branches = sorted(branch for branch in branches
                            if tuple(map(int, branch.split("."))) > tuple(map(int, pinned["BRANCH"].split("."))))
    if newer_branches:
        notices.append(f"{newest['tag_name']} also builds the newer branch {', '.join(newer_branches)} "
                       f"(pinned {pinned['BRANCH']}).")
    return 1 if failures else 0


if __name__ == "__main__":
    print("pinned ffmpeg — fetchability and freshness")
    code = main()
    for notice in notices:
        print(f"\n  NOTICE: {notice}")
    if failures:
        print("\nBUILD AT RISK — the pinned ffmpeg cannot be downloaded as pinned. Both the Docker\n"
              "build and prepare-build.sh will fail. Bump the pin (Dockerfile + prepare-build.sh)\n"
              "to a month-end release that IS published, then run tools/ffmpeg-pin-check.py.")
    else:
        print("\nOK — the pinned ffmpeg is still downloadable for every architecture.")
    sys.exit(code)
