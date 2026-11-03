#!/usr/bin/env python3
"""
Regression guard: the queue bar must not claim 100% while nothing is measured.

    DATA_DIR=$(mktemp -d) AMM_NATIVE=1 PYTHONPATH=. ./.venv/bin/python3 \
        tools/embed-progress-clear-check.py

Exit 0 = pass, 1 = fail. In-process and fully stubbed — no ffmpeg, no NAS, no
media files, no network.

Why this file exists
--------------------
One status value, "embedding", covers five distinct pieces of work, and only the
FIRST of them reports a number:

    container write (ffmpeg -progress)  ← the only measured step
    fingerprint re-hash                 ← re-reads the WHOLE file
    poster download                     ← 10 s network timeout
    NFO write
    catalog write

entry["progress"] was written by the container write's callback and then never
cleared, so for the whole tail of that list the queue row showed a FULL bar next
to a live spinner. On a multi-GB file over a NAS that is not a blink: the
re-hash alone re-reads every byte. It reads as "stuck at 100%" at exactly the
moment nothing is being measured at all.

The fix is one line per call site — entry["progress"] = None once the container
write returns — and the client needs no change: _eqBuildRow only draws a bar
while Number.isFinite(progress), and the in-place fast path rebuilds the row
when that flips, so the bar disappears rather than freezing.

What is asserted
----------------
Both embed paths are driven for real (_run_embed_phase and _run_manual_embed_job)
with the container write stubbed to report progress and every post-container step
stubbed to OBSERVE the entry at the moment it runs:

  • progress genuinely reaches 100 during the container write — the negative
    control, so "clear it" can never be satisfied by breaking progress entirely;
  • progress is None at the re-hash, the poster fetch and the NFO write;
  • the row still ends in a terminal state carrying no stale bar.

A failure here means the bar is lying again.
"""

import asyncio
import os
import sys
import uuid
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.main as m  # noqa: E402

failures: list[str] = []


def check(ok: bool, label: str, detail: str = "") -> None:
    print(f"  {'PASS' if ok else 'FAIL'}  {label}{'  — ' + detail if detail else ''}")
    if not ok:
        failures.append(label)


class _Result:
    """Stand-in for the rename result object _embed_one reads new_path off."""

    def __init__(self, path: Path):
        self.new_path = path


def _install_stubs(job_id: str, seen: list, during: list):
    """Replace every step of an embed with an observer.

    `seen` collects (stage, progress) at each post-container step; `during`
    collects every value the container write's callback reported.
    """
    def _entry():
        files = m._embed_jobs.get(job_id, {}).get("files") or [{}]
        return files[0]

    async def fake_embed_for_mode(path, meta, embed_mode,
                                  progress_cb=None, stage_cb=None, known_linked=False):
        # Report like a real remux: some way through, then complete. stage_cb is
        # accepted (and exercised) so this stub keeps matching the real
        # signature — when it drifted, every assertion below failed at once
        # rather than passing quietly, which is the point of the two
        # "progress really reaches 100" controls.
        if stage_cb:
            stage_cb("muxing")
        if progress_cb:
            for pct in (0.25, 0.5, 1.0):
                progress_cb(pct)
                during.append(_entry().get("progress"))
        return True, ""

    async def fake_rehash(path, old_hash=None, delete_old=False):
        seen.append(("re-hash", _entry().get("progress")))
        return "0" * 16

    async def fake_poster(url, dest):
        seen.append(("poster", _entry().get("progress")))
        return False

    def fake_write_nfo(path, meta):
        seen.append(("nfo", _entry().get("progress")))

    m._embed_for_mode = fake_embed_for_mode
    m._refresh_fingerprint_after_embed = fake_rehash
    m._download_poster = fake_poster
    m.write_nfo = fake_write_nfo
    # Audit + cache writes touch sqlite; irrelevant here and swallow their own
    # errors in production anyway.
    m.catalog.log_embed = lambda *a, **k: None
    m._match_cache_rekey = lambda *a, **k: None
    m._match_cache_store.flush = lambda *a, **k: None


async def batch_path() -> tuple:
    """Drive _run_embed_phase for one file and observe every stage."""
    job_id = uuid.uuid4().hex
    m._job_create(job_id, 1)
    seen: list = []
    during: list = []
    _install_stubs(job_id, seen, during)

    target = Path("/nonexistent/Studio - Performer - Scene.mp4")
    meta = {"title": "Scene", "poster_url": "http://example.invalid/p.jpg"}
    tasks = [(_Result(target), target, meta, None)]

    await m._run_embed_phase(job_id, tasks, embed_mode="embed")
    return m._embed_jobs[job_id], seen, during


async def manual_path() -> tuple:
    """Drive _run_manual_embed_job for one file and observe every stage."""
    job_id = uuid.uuid4().hex
    m._job_create(job_id, 1)
    seen: list = []
    during: list = []
    _install_stubs(job_id, seen, during)

    target = Path("/nonexistent/Manual Edit.mp4")
    await m._run_manual_embed_job(job_id, target, {"title": "Manual"}, "embed")
    return m._embed_jobs[job_id], seen, during


async def main() -> int:
    print("the container write is the only measured step")
    job, seen, during = await batch_path()
    entry = job["files"][0]

    check(100.0 in during, "batch: progress really reaches 100 during the remux",
          f"reported {during}")

    post = dict(seen)
    check("re-hash" in post, "batch: the re-hash stage actually ran",
          f"stages seen: {[s for s, _ in seen]}")
    for stage in ("re-hash", "poster", "nfo"):
        if stage not in post:
            continue
        check(post[stage] is None,
              f"batch: no bar during {stage}",
              f"progress was {post[stage]!r}")

    check(entry["status"] in ("done", "warning", "error"),
          "batch: row ends in a terminal state", f"status={entry['status']!r}")
    check(entry.get("progress") is None,
          "batch: finished row carries no stale bar",
          f"progress={entry.get('progress')!r}")

    print()
    print("the manual save path has the same tail, and the same rule")
    mjob, mseen, mduring = await manual_path()
    mentry = mjob["files"][0]

    check(100.0 in mduring, "manual: progress really reaches 100 during the remux",
          f"reported {mduring}")
    mpost = dict(mseen)
    check("re-hash" in mpost, "manual: the re-hash stage actually ran",
          f"stages seen: {[s for s, _ in mseen]}")
    if "re-hash" in mpost:
        check(mpost["re-hash"] is None, "manual: no bar during re-hash",
              f"progress was {mpost['re-hash']!r}")
    check(mentry.get("progress") is None,
          "manual: finished row carries no stale bar",
          f"progress={mentry.get('progress')!r}")

    return 1 if failures else 0


if __name__ == "__main__":
    print("embed progress — the bar must never outlive the measurement\n")
    code = asyncio.run(main())
    if failures:
        print(f"\nFAILED ({len(failures)}): the queue bar can claim 100% while the "
              f"re-hash, poster fetch or NFO write is still running. Clear "
              f"entry['progress'] when the container write returns.")
    else:
        print("\nOK — the bar is drawn only while something is actually measured.")
    sys.exit(code)
