#!/usr/bin/env python3
"""
Regression guard for F1 — a RUNNING embed job must never be evicted by the TTL.

    DATA_DIR=$(mktemp -d) AMM_NATIVE=1 PYTHONPATH=bundled-packages:. \
        bundled-python/bin/python3 tools/embed-job-ttl-check.py

Exit 0 = pass, 1 = fail. In-process (no HTTP, no ffmpeg), so it runs anywhere
the app imports — identical on Docker, deb, rpm and AppImage.

Why this file exists
--------------------
`/api/embed-status` pruned `_embed_jobs` on `now - v["created"] > EMBED_JOB_TTL`
with no check for whether the job had finished. The poll therefore deleted the
live job of any batch whose embed phase outlived 10 minutes — routine for a
multi-GB remux over NAS. Everything downstream failed silently: per-file rows
vanished, `_job_progress` stopped counting (in memory AND in the durable
mirror), late warnings were dropped, the F6 stranded-row sweep was skipped, and
the batch ended `complete` at a stale count with every later file rendered as
"Embed state unknown".

The TTL now starts at COMPLETION, matching the durable layer
(`JobStore.prune` deletes terminal rows only). This asserts both halves:
a running job survives well past the TTL, and a finished one is still reaped.
"""

import asyncio
import os
import sys

# Import the app the same way the launchers do.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.main as m  # noqa: E402

JOB = "f" * 32
TTL = 0.5           # compress the 10-minute window
GRACE = 0.35        # comfortably inside TTL
BEYOND = TTL + 0.4  # comfortably past it
MIRROR_POLLS = 100
MIRROR_POLL_SECONDS = 0.05

failures: list[str] = []


def check(ok: bool, label: str, detail: str = "") -> None:
    print(f"  {'PASS' if ok else 'FAIL'}  {label}{'  — ' + detail if detail else ''}")
    if not ok:
        failures.append(label)


async def main() -> None:
    m.EMBED_JOB_TTL = TTL

    # ── A running job outlives the TTL ────────────────────────────────────
    job = m._job_create(JOB, total=3, kind="embed")
    job["files"].append({"name": "a.mkv", "status": "embedding",
                         "detail": None, "size": 123, "progress": 42.0})
    m._job_progress(JOB)                       # file 1 of 3 lands

    await asyncio.sleep(BEYOND)                # ...still remuxing...
    r = await m.embed_status(JOB)              # the poll used to evict here
    check("files" in r and len(r["files"]) == 1,
          "running job keeps its per-file rows past the TTL",
          f"files={r.get('files')!r}")
    check(r.get("files", [{}])[0].get("progress") == 42.0,
          "per-file progress survives", f"progress={r.get('files', [{}])[0].get('progress')!r}")
    check(r["done"] == 1 and r["total"] == 3 and not r["complete"],
          "counter intact", f"done={r['done']}/{r['total']} complete={r['complete']}")
    check(isinstance(r.get("elapsed"), (int, float)) and r["elapsed"] >= BEYOND,
          "elapsed still ticking", f"elapsed={r.get('elapsed')!r}")

    # ── Progress keeps counting after the old eviction point ──────────────
    m._job_progress(JOB)
    m._job_progress(JOB)
    r = await m.embed_status(JOB)
    check(r["done"] == 3, "later completions still counted",
          f"done={r['done']} (pre-fix: froze at 1)")

    # The durable mirror is written by a fire-and-forget executor job; let it land.
    for _ in range(MIRROR_POLLS):
        stored = m._job_store.get(JOB)
        if stored is not None and stored["done"] == 3:
            break
        await asyncio.sleep(MIRROR_POLL_SECONDS)
    check(stored is not None and stored["done"] == 3,
          "durable mirror kept in step",
          f"stored={stored['done'] if stored else None}")

    # ── Finishing stamps the clock; the job is retained for late polls ────
    m._job_finish(JOB)
    await asyncio.sleep(GRACE)                 # inside the post-finish TTL
    r = await m.embed_status(JOB)
    check(r["complete"] and r["done"] == 3 and "files" in r,
          "completed job still served inside its TTL",
          f"done={r['done']}/{r['total']} complete={r['complete']}")
    check(m._embed_jobs.get(JOB) is not None,
          "completed job still in memory inside its TTL")

    # ── ...and only NOW is it reaped ──────────────────────────────────────
    await asyncio.sleep(BEYOND)
    r = await m.embed_status(JOB)              # this poll performs the sweep
    check(m._embed_jobs.get(JOB) is None,
          "completed job evicted from memory after its TTL")
    check("files" not in r and r["complete"],
          "served from the durable store after eviction",
          f"keys={sorted(r)}")

    # ── The trivially-complete job (total == 0) must carry a finish time ──
    trivial = "e" * 32
    tj = m._job_create(trivial, total=0, kind="embed")
    check(tj.get("finished") is not None,
          "total==0 job stamps 'finished' (never reaches _job_finish)")
    await asyncio.sleep(BEYOND)
    await m.embed_status(trivial)
    check(m._embed_jobs.get(trivial) is None,
          "trivially-complete job is still reaped on schedule")


if __name__ == "__main__":
    print("F1 — embed job TTL")
    asyncio.run(main())
    if failures:
        print(f"\nFAIL — {len(failures)} check(s): {', '.join(failures)}")
        sys.exit(1)
    print("\nOK — running jobs are immortal; completed jobs expire on schedule.")
