#!/usr/bin/env python3
"""
Do the Dockerfile and prepare-build.sh pin the SAME static ffmpeg?

    python3 tools/ffmpeg-pin-check.py

Exit 0 = in step, 1 = drifted.

Why this file exists
--------------------
Since v1.12.15 all four build targets run the same static ffmpeg: the
deb/rpm/AppImage get it from `prepare-build.sh`, and the Docker image builds it
in a first stage from the same upstream tarball. That is the point — Docker used
to run Debian's ffmpeg while everyone else ran johnvansickle's, so a codec or
muxer difference could produce a bug reproducible on one target and not another.

The cost is that the version and both sha256 pins are now written in TWO files.
Bump one and forget the other and the targets silently diverge again — the build
still succeeds, the app still works, and the difference only shows up as a weird
platform-specific media bug much later.

This asserts the two files agree. It reads the pins out of both rather than
hard-coding them, so bumping ffmpeg in both places keeps it green with no edit
here. Pure text comparison: no network, no Docker, no build.
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = ROOT / "Dockerfile"
PREPARE = ROOT / "prepare-build.sh"

failures: list[str] = []


def check(ok: bool, label: str, detail: str = "") -> None:
    print(f"  {'PASS' if ok else 'FAIL'}  {label}{'  — ' + detail if detail else ''}")
    if not ok:
        failures.append(label)


def main() -> int:
    docker = DOCKERFILE.read_text(encoding="utf-8")
    prepare = PREPARE.read_text(encoding="utf-8")

    d_version = re.search(r"ARG FFMPEG_VERSION=([0-9][0-9.]*)", docker)
    p_version = re.search(r'FFSTATIC_VERSION="([0-9][0-9.]*)"', prepare)
    if not d_version or not p_version:
        check(False, "both files declare an ffmpeg version",
              f"Dockerfile={bool(d_version)} prepare-build.sh={bool(p_version)}")
        return 1
    check(d_version.group(1) == p_version.group(1), "ffmpeg version matches",
          f"Dockerfile {d_version.group(1)} vs prepare-build.sh {p_version.group(1)}")

    # prepare-build.sh keys its hashes by uname arch, the Dockerfile by TARGETARCH.
    arch_alias = {"amd64": "x86_64", "arm64": "aarch64"}
    d_hashes = dict(re.findall(r"(amd64|arm64)\)\s*SHA=([0-9a-f]{64})", docker))
    p_hashes = dict(re.findall(r'FFSTATIC_SHA256="([0-9a-f]{64})"', prepare)
                    and re.findall(r"(aarch64|x86_64)\)[^;]*?FFSTATIC_SHA256=\"([0-9a-f]{64})\"",
                                   prepare, re.S))
    if not p_hashes:  # layout differs — fall back to order-independent set compare
        p_hashes = {"?": h for h in re.findall(r'FFSTATIC_SHA256="([0-9a-f]{64})"', prepare)}

    check(len(d_hashes) == 2, "Dockerfile pins both architectures",
          f"found {sorted(d_hashes)}")

    prepare_all = set(re.findall(r'FFSTATIC_SHA256="([0-9a-f]{64})"', prepare))
    for arch, sha in sorted(d_hashes.items()):
        check(sha in prepare_all,
              f"{arch} sha256 is also pinned in prepare-build.sh ({arch_alias.get(arch, arch)})",
              f"{sha[:16]}…")

    extra = prepare_all - set(d_hashes.values())
    if extra:
        check(False, "prepare-build.sh pins a hash the Dockerfile does not",
              ", ".join(h[:16] + "…" for h in sorted(extra)))
    return 1 if failures else 0


if __name__ == "__main__":
    print("static ffmpeg pins — Dockerfile vs prepare-build.sh")
    code = main()
    if failures:
        print(f"\nDRIFT — {len(failures)} mismatch(es). Docker and the native packages would "
              f"ship DIFFERENT ffmpeg builds; update both files to the same version + hashes.")
    else:
        print("\nOK — every build target ships the same static ffmpeg.")
    sys.exit(code)
