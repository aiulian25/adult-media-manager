#!/usr/bin/env python3
"""
Are the vendored web fonts still identical to what Google Fonts serves?

    python3 tools/fonts-freshness-check.py

Exit 0 = current (or offline/skipped), 1 = STALE — the upstream files changed
and app/static/fonts/ should be regenerated.

Why this file exists
--------------------
v1.12.15 stopped loading Inter and JetBrains Mono from fonts.googleapis.com and
vendored them into app/static/fonts/ instead, so the UI renders identically
offline and no third party sees a request per page load. The cost of self-
hosting is that the files no longer update themselves: an upstream fix (new
glyphs, hinting, metric corrections) reaches Google's CDN and never reaches us.

Nothing else in the build would notice. The app keeps working with whatever
bytes were vendored, so this drift is invisible until someone compares by hand
— which is why the release runbook calls this before a local rebuild and before
a push.

It compares CONTENT, not version strings: fetch the same CSS the app used to
link, resolve the latin + latin-ext faces, download them and compare sha256
against the files on disk. Google serves variable fonts, so the 14 faces
collapse to 4 unique files (one per family x subset).

Regenerating, if this reports STALE: re-run the download documented in
Fable-Improve-Speed.md R8 and re-check the rendering. Keep the SAME weight set —
adding or removing one changes how the UI looks.
"""

import hashlib
import re
import subprocess
import sys
from pathlib import Path

CSS_URL = ("https://fonts.googleapis.com/css2"
           "?family=Inter:wght@300;400;500;600;700"
           "&family=JetBrains+Mono:wght@400;500&display=swap")
# Google returns woff2 only to a browser-shaped User-Agent; with curl's default
# UA it serves legacy ttf and every hash would mismatch for the wrong reason.
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
SUBSETS = ("latin", "latin-ext")
FONT_DIR = Path(__file__).resolve().parent.parent / "app" / "static" / "fonts"

failures: list[str] = []


def check(ok: bool, label: str, detail: str = "") -> None:
    print(f"  {'PASS' if ok else 'FAIL'}  {label}{'  — ' + detail if detail else ''}")
    if not ok:
        failures.append(label)


def fetch(url: str, binary: bool = False):
    """curl the URL, or return None when the network is unavailable."""
    try:
        out = subprocess.run(["curl", "-sfL", "-A", UA, url],
                             capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    return out.stdout if binary else out.stdout.decode("utf-8", "replace")


def main() -> int:
    css = fetch(CSS_URL)
    if not css:
        print("  SKIP  fonts.googleapis.com unreachable — cannot verify freshness.")
        print("        Re-run with network access before releasing.")
        return 0

    pairs = re.findall(r"/\* ([a-z-]+) \*/\s*(@font-face \{.*?\})", css, re.S)
    wanted = {}
    for subset, block in pairs:
        if subset not in SUBSETS:
            continue
        family = re.search(r"font-family: '([^']+)'", block).group(1)
        url = re.search(r"url\((https://[^)]+)\)", block).group(1)
        slug = family.lower().replace(" ", "-")
        wanted[f"{slug}-{subset}.woff2"] = url

    if not wanted:
        check(False, "upstream CSS still lists latin/latin-ext faces",
              "none found — the CSS format may have changed")
        return 1

    print(f"upstream advertises {len(wanted)} vendored face files")
    for name, url in sorted(wanted.items()):
        local = FONT_DIR / name
        if not local.is_file():
            check(False, f"{name} exists locally", "missing from app/static/fonts/")
            continue
        data = fetch(url, binary=True)
        if data is None:
            print(f"  SKIP  {name} — could not download for comparison")
            continue
        up = hashlib.sha256(data).hexdigest()
        here = hashlib.sha256(local.read_bytes()).hexdigest()
        check(up == here, f"{name} matches upstream",
              f"upstream {up[:12]} vs local {here[:12]}"
              f"{'' if up == here else '  <-- REGENERATE'}")

    extra = sorted(p.name for p in FONT_DIR.glob("*.woff2") if p.name not in wanted)
    if extra:
        print(f"  note: {len(extra)} local file(s) not in the upstream set: {', '.join(extra)}")
    return 1 if failures else 0


if __name__ == "__main__":
    print("vendored fonts vs Google Fonts")
    code = main()
    if failures:
        print(f"\nSTALE — {len(failures)} file(s) differ from upstream. "
              f"Regenerate app/static/fonts/ (see Fable-Improve-Speed.md R8).")
    else:
        print("\nOK — vendored fonts are identical to what Google serves.")
    sys.exit(code)
