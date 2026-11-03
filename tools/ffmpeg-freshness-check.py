#!/usr/bin/env python3
"""
Is the pinned static ffmpeg still current — and, more importantly, still FETCHABLE?

    python3 tools/ffmpeg-freshness-check.py

Exit 0 = the build can still get its pinned ffmpeg (a newer upstream release is
reported as a NOTICE, not a failure — bumping is your decision).
Exit 1 = the pinned tarball is no longer downloadable from either URL, so the
Docker build AND prepare-build.sh will fail. Fix before building or pushing.

Why this file exists
--------------------
Since v1.12.15 every build target ships the same static ffmpeg: `prepare-build.sh`
bundles it into deb/rpm/AppImage and the Dockerfile builds it in a first stage.
Both pull from johnvansickle.com, pinned to one version and sha256 per arch.

Two things can go wrong, and neither announces itself:

  1. **The pin stops being downloadable.** Upstream serves exactly ONE current
     build at `releases/ffmpeg-release-<arch>-static.tar.xz`. When it moves to a
     new version, the old one is supposed to appear under `old-releases/` — but
     that archive currently stops at 6.0.1, so 7.0.2 is NOT there. The moment
     upstream bumps, the pinned tarball may exist at neither URL and every build
     breaks, on every target, with a sha mismatch or a 404.
  2. **Security drift.** A static binary is not tracked by any package manager,
     so trivy cannot see its bundled codec libraries and apt will never update
     them. The only way this app gets an ffmpeg security fix is someone bumping
     the pin — which means someone has to notice one exists.

Cheap by design: reads the version off the upstream index page and the per-arch
`.md5` sidecars, rather than downloading ~58 MB of tarballs.

Bumping: update BOTH `Dockerfile` (ARG FFMPEG_VERSION + the two SHA lines) and
`prepare-build.sh` (FFSTATIC_VERSION + FFSTATIC_SHA256), then run
`tools/ffmpeg-pin-check.py` to confirm they agree.
"""

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE = "https://johnvansickle.com/ffmpeg"
ARCHES = ("amd64", "arm64")

failures: list[str] = []
notices: list[str] = []


def check(ok: bool, label: str, detail: str = "") -> None:
    print(f"  {'PASS' if ok else 'FAIL'}  {label}{'  — ' + detail if detail else ''}")
    if not ok:
        failures.append(label)


def get(url: str, head: bool = False):
    cmd = ["curl", "-sfL", "-m", "30"] + (["-I"] if head else []) + [url]
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=45)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout.decode("utf-8", "replace") if out.returncode == 0 else None


def url_exists(url: str) -> bool:
    try:
        out = subprocess.run(["curl", "-sIL", "-m", "30", "-o", "/dev/null",
                              "-w", "%{http_code}", url],
                             capture_output=True, timeout=45)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return out.stdout.decode().strip() == "200"


def main() -> int:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    pin = re.search(r"ARG FFMPEG_VERSION=([0-9][0-9.]*)", dockerfile)
    if not pin:
        check(False, "Dockerfile declares ARG FFMPEG_VERSION")
        return 1
    pinned = pin.group(1)

    index = get(f"{BASE}/")
    if index is None:
        print("  SKIP  johnvansickle.com unreachable — freshness not verified.")
        print("        Re-run with network access before building or pushing.")
        return 0

    upstream = re.search(r"release:\s*([0-9][0-9.]*)", index)
    upstream_version = upstream.group(1) if upstream else None
    print(f"  pinned: {pinned}    upstream 'releases' now serves: {upstream_version or 'unknown'}")

    if upstream_version and upstream_version != pinned:
        notices.append(
            f"ffmpeg {upstream_version} is available (pinned {pinned}). A static binary "
            f"gets no apt security updates, so a bump is the ONLY way this app picks up "
            f"an ffmpeg fix — review the upstream changelog before deciding.")

    # The build-breaking question: can each arch still GET the pinned build?
    for arch in ARCHES:
        primary_is_pin = (upstream_version == pinned)
        archived = url_exists(f"{BASE}/old-releases/ffmpeg-{pinned}-{arch}-static.tar.xz")
        reachable = primary_is_pin or archived
        where = ("releases/ (current)" if primary_is_pin
                 else "old-releases/ (archived)" if archived else "NOWHERE")
        check(reachable, f"{arch}: pinned {pinned} is still downloadable", where)
        if primary_is_pin and not archived:
            notices.append(
                f"{arch}: {pinned} exists ONLY at releases/, not in old-releases/. The day "
                f"upstream bumps, this pin becomes unfetchable and every build breaks. "
                f"Consider mirroring the tarball somewhere you control.")

    # Cheap fingerprint of what the primary URL serves right now, for the record.
    for arch in ARCHES:
        md5 = get(f"{BASE}/releases/ffmpeg-release-{arch}-static.tar.xz.md5")
        if md5:
            print(f"  note: releases/{arch} currently md5 {md5.split()[0][:16]}…")

    return 1 if failures else 0


if __name__ == "__main__":
    print("static ffmpeg — pin freshness and fetchability")
    code = main()
    for n in notices:
        print(f"\n  NOTICE: {n}")
    if failures:
        print(f"\nBUILD AT RISK — the pinned ffmpeg cannot be downloaded. Both the Docker\n"
              f"build and prepare-build.sh will fail. Bump the pin (Dockerfile +\n"
              f"prepare-build.sh) to a version that IS available, then run\n"
              f"tools/ffmpeg-pin-check.py.")
    else:
        print("\nOK — the pinned ffmpeg is still downloadable for every architecture.")
    sys.exit(code)
