#!/usr/bin/env python3
"""
Regression guard for the two ways a big-file embed batch used to fail.

    DATA_DIR=$(mktemp -d) AMM_NATIVE=1 PYTHONPATH=bundled-packages:. \
        bundled-python/bin/python3 tools/embed-staging-check.py

Exit 0 = pass, 1 = fail. In-process, and the fake "ffmpeg" is /bin/sh, so this
runs anywhere the app imports — no ffmpeg, no NAS, no media files.

Why this file exists
--------------------
A batch of 5–9 GB files on a CIFS NAS, run with AMM_EMBED_CONCURRENCY=4 against
a 24 GB tmpfs staging dir, failed four files two different ways:

  • "FFmpeg timed out after 1930s" — the old cap was 300 s + 180 s/GB, which
    implies a sustained ~5.7 MB/s per job. The NAS did ~110 MB/s to ONE reader
    but collapsed to ~7 MB/s each under four, so remuxes that were streaming
    the whole time were killed minutes from the end. The cap is now a STALL
    limit: only silence kills, progress resets the clock.

  • "Error submitting a packet to the muxer: No space left on device" — four
    concurrent jobs need 4 × filesize of staging (27.1 GB of files into 24 GB
    of tmpfs). Jobs now claim their bytes before starting and wait for a slot.

Both halves are asserted below, including the case that must NOT wait: a file
too big for an idle staging dir is a config error, reported immediately.
"""

import asyncio
import os
import sys

# Import the app the same way the launchers do.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.main as m  # noqa: E402

GB = m._BYTES_PER_GB
STALL = 1.0          # compress the 5-minute stall window
POLL = 0.2           # watchdog tick during the test
TICKS = 8            # progress lines the "healthy but slow" fake ffmpeg emits
TICK_GAP = 0.3       # seconds between them — total run outlives STALL 2.4×
# The wedged fake goes silent by handing off to a FORKED sleep, which keeps the
# pipes open after its parent is killed — the case that proves the kill path
# cancels its readers instead of waiting for an EOF that never comes. Kept
# short so the orphan is gone before the test's loop closes.
WEDGE_SLEEP = 2

failures: list[str] = []


def check(ok: bool, label: str, detail: str = "") -> None:
    print(f"  {'PASS' if ok else 'FAIL'}  {label}{'  — ' + detail if detail else ''}")
    if not ok:
        failures.append(label)


def fake_ffmpeg(script: str) -> list:
    return ["/bin/sh", "-c", script]


async def check_stall_watchdog() -> None:
    m._FFMPEG_STALL_LIMIT = STALL
    m._FFMPEG_STALL_POLL = POLL

    # A slow-but-alive remux: keeps reporting past what the old wall clock
    # would have allowed. This is the file that used to be killed at 1930s.
    seen: list[float] = []
    slow = fake_ffmpeg(
        f'i=0; while [ $i -lt {TICKS} ]; do '
        f'  echo "out_time_us=$((i * 1000000))"; sleep {TICK_GAP}; i=$((i + 1)); '
        f'done')
    rc, reason = await m._run_ffmpeg_with_progress(
        slow, on_pct=seen.append, duration=float(TICKS))
    check(rc == 0, "a slow but progressing remux is NOT killed",
          f"rc={rc!r} reason={reason!r} after {TICKS * TICK_GAP:.1f}s "
          f"with a {STALL:.1f}s stall limit")
    check(len(seen) >= TICKS - 1, "its progress reached the bar",
          f"{len(seen)} samples, last={seen[-1] if seen else None!r}")

    # A wedged remux: one line, then silence. This one must die.
    wedged = fake_ffmpeg(f'echo "out_time_us=0"; sleep {WEDGE_SLEEP}; :')
    started = m._time.monotonic()
    rc, reason = await m._run_ffmpeg_with_progress(wedged, duration=10.0)
    took = m._time.monotonic() - started
    check(rc is None, "a stalled remux IS killed", f"rc={rc!r}")
    check("no progress" in reason, "the reason names the stall", f"reason={reason!r}")
    check(took < STALL + 1.0, "killed promptly after the stall limit",
          f"took {took:.1f}s (limit {STALL:.1f}s)")

    # Non-zero exits still surface stderr for the caller's fallback matching.
    failing = fake_ffmpeg('echo "not currently supported in container" >&2; exit 1')
    rc, stderr_text = await m._run_ffmpeg_with_progress(failing)
    check(rc == 1 and "not currently supported" in stderr_text,
          "a failing remux still returns its stderr",
          f"rc={rc!r} stderr={stderr_text!r}")


async def check_staging_admission() -> None:
    m._STAGING_WAIT_POLL = 0.2
    m._STAGING_WAIT_MAX = 1.0
    free_gb = 24.0                       # the tmpfs from the failing batch
    m._staging_free_bytes = lambda: int(free_gb * GB)

    # Four files, 27.1 GB total, into 24 GB of staging: the first three fit,
    # the fourth must wait rather than blow up mid-remux.
    batch = [6.6, 6.4, 9.1, 5.0]
    admitted = []
    for size_gb in batch[:3]:
        err = await m._claim_staging_space(int(size_gb * GB))
        admitted.append(err)
    check(all(e is None for e in admitted), "the files that fit are admitted",
          f"errors={admitted!r}")

    fourth = asyncio.create_task(m._claim_staging_space(int(batch[3] * GB)))
    await asyncio.sleep(m._STAGING_WAIT_POLL * 2)
    check(not fourth.done(), "the file that does not fit waits instead of failing")

    # A job finishes → its claim comes back → the waiter gets in.
    m._release_staging_space(int(batch[2] * GB))
    check((await fourth) is None, "the waiter is admitted once a slot frees")

    for size_gb in (batch[0], batch[1], batch[3]):
        m._release_staging_space(int(size_gb * GB))
    check(m._staging_claimed_bytes == 0, "claims balance out to zero",
          f"claimed={m._staging_claimed_bytes}")

    # Too big for an EMPTY staging dir = configuration, not congestion. Report
    # it now; waiting 10 minutes for space that can never appear helps nobody.
    started = m._time.monotonic()
    err = await m._claim_staging_space(int(30 * GB))
    check(err is not None and "staging too small" in err,
          "an oversized file fails immediately with the numbers", f"err={err!r}")
    check(m._time.monotonic() - started < m._STAGING_WAIT_MAX,
          "...without serving out the wait window")
    check(m._staging_claimed_bytes == 0, "a rejected job claims nothing",
          f"claimed={m._staging_claimed_bytes}")

    # Congestion that never clears reports the wait, not a muxer error.
    m._staging_claimed_bytes = int(20 * GB)
    err = await m._claim_staging_space(int(9 * GB))
    check(err is not None and "still full" in err,
          "a job that waits out the window reports why", f"err={err!r}")
    m._staging_claimed_bytes = 0

    # Unknown size / unreadable staging must never block an embed.
    check((await m._claim_staging_space(None)) is None, "unknown source size is admitted")
    m._staging_free_bytes = lambda: None
    check((await m._claim_staging_space(int(9 * GB))) is None,
          "unreadable staging is admitted (old behaviour preserved)")
    m._release_staging_space(int(9 * GB))
    check(m._staging_claimed_bytes == 0, "unclaimed release cannot go negative",
          f"claimed={m._staging_claimed_bytes}")


async def main() -> None:
    print("stall watchdog")
    await check_stall_watchdog()
    print("staging admission")
    await check_staging_admission()
    # Outlive the wedged fake's orphaned sleep so its transport closes before
    # asyncio.run() tears the loop down — a transport GC'd against a dead loop
    # prints an alarming (harmless) traceback. The server's loop never closes.
    await asyncio.sleep(WEDGE_SLEEP)


if __name__ == "__main__":
    print("embed — stall watchdog + staging admission")
    asyncio.run(main())
    if failures:
        print(f"\nFAIL — {len(failures)} check(s): {', '.join(failures)}")
        sys.exit(1)
    print("\nOK — slow remuxes survive, wedged ones die, staging never overcommits.")
