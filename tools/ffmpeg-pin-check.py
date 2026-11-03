#!/usr/bin/env python3
"""
Do the Dockerfile and prepare-build.sh pin the SAME ffmpeg?

    python3 tools/ffmpeg-pin-check.py

Exit 0 = in step, 1 = drifted.

Why this file exists
--------------------
All four build targets run the same pinned ffmpeg: the deb/rpm/AppImage get it
from `prepare-build.sh`, and the Docker image fetches it in a first stage from the
same BtbN release. That is the point — Docker used to run Debian's ffmpeg while
everyone else ran another build, so a codec or muxer difference could produce a
bug reproducible on one target and not another.

The cost is that the pins — release, build, branch and one sha256 per
architecture — are written in TWO files. Bump one and forget the other and the
targets silently diverge again: the build still succeeds, the app still works,
and the difference only shows up as a platform-specific media bug much later.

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
PINS = ("RELEASE", "BUILD", "BRANCH")
# The Dockerfile names architectures as TARGETARCH does, prepare-build.sh as uname does.
DOCKER_TO_PREPARE_ARCH = {"amd64": "x86_64", "arm64": "aarch64"}
PREPARE_CASE_LABEL = {"x86_64": r"\*", "aarch64": "aarch64"}

failures: list[str] = []


def check(ok: bool, label: str, detail: str = "") -> None:
    print(f"  {'PASS' if ok else 'FAIL'}  {label}{'  — ' + detail if detail else ''}")
    if not ok:
        failures.append(label)


def main() -> int:
    docker = DOCKERFILE.read_text(encoding="utf-8")
    prepare = PREPARE.read_text(encoding="utf-8")

    for pin in PINS:
        in_docker = re.search(rf"^ARG FFMPEG_{pin}=(\S+)$", docker, re.M)
        in_prepare = re.search(rf'^FFSTATIC_{pin}="([^"]+)"$', prepare, re.M)
        if not in_docker or not in_prepare:
            check(False, f"both files declare the ffmpeg {pin.lower()}",
                  f"Dockerfile={bool(in_docker)} prepare-build.sh={bool(in_prepare)}")
            continue
        check(in_docker.group(1) == in_prepare.group(1), f"ffmpeg {pin.lower()} matches",
              f"Dockerfile {in_docker.group(1)} vs prepare-build.sh {in_prepare.group(1)}")

    docker_hashes = dict(re.findall(r"(amd64|arm64)\)\s*NAME=\w+;\s*SHA=([0-9a-f]{64})", docker))
    check(sorted(docker_hashes) == sorted(DOCKER_TO_PREPARE_ARCH), "Dockerfile pins both architectures",
          f"found {sorted(docker_hashes)}")
    for docker_arch, prepare_arch in DOCKER_TO_PREPARE_ARCH.items():
        label = PREPARE_CASE_LABEL[prepare_arch]
        in_prepare = re.search(rf'^\s*{label}\)\s*FFSTATIC_ARCHNAME="\w+"\s*\n\s*FFSTATIC_SHA256="([0-9a-f]{{64}})"',
                               prepare, re.M)
        prepared = in_prepare.group(1) if in_prepare else None
        check(prepared is not None and prepared == docker_hashes.get(docker_arch),
              f"{docker_arch} sha256 is the same in prepare-build.sh ({prepare_arch})",
              f"{(docker_hashes.get(docker_arch) or '?')[:16]}… vs {(prepared or '?')[:16]}…")
    return 1 if failures else 0


if __name__ == "__main__":
    print("pinned ffmpeg — Dockerfile vs prepare-build.sh")
    code = main()
    if failures:
        print(f"\nDRIFT — {len(failures)} mismatch(es). Docker and the native packages would "
              f"ship DIFFERENT ffmpeg builds; update both files to the same pins.")
    else:
        print("\nOK — every build target ships the same ffmpeg.")
    sys.exit(code)
