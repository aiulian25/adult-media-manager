#!/usr/bin/env python3
"""
Regression guard: every per-file stage is REPORTED, and none of them is guessed.

    DATA_DIR=$(mktemp -d) AMM_NATIVE=1 PYTHONPATH=. ./.venv/bin/python3 \
        tools/embed-stage-check.py

Exit 0 = pass, 1 = fail. In-process, no ffmpeg, no NAS, no network.

Why this file exists
--------------------
"embedding" is one status covering five structurally different pieces of work.
Three of them can dominate a file's wall time and none of them was visible:

    waiting     staging admission — polls for up to 10 minutes
    muxing      the FFmpeg remux (the only step that reports a number)
    copying     verified copy-back across the network
    rehashing   post-embed fingerprint — re-reads the WHOLE file
    poster      poster download, 10 s network timeout
    nfo         sidecar + catalog write

The rule this guard defends is that a stage is written at the code point that
STARTS that work, by the layer doing it — never inferred. So this test drives
the REAL chain (_embed_for_mode → embed_metadata → _claim_staging_space →
_embed_metadata_staged) with only the leaf I/O stubbed, rather than stubbing
_embed_for_mode wholesale the way embed-progress-clear-check.py does. If the
plumbing that carries stage_cb down to the staging claim is broken, this fails;
a test that stubbed higher up would not notice.

The staging wait is forced by reporting a full volume for the first few polls,
which is the only way to observe _STAGE_WAITING — in normal operation the claim
succeeds on the first pass and the stage is correctly never set.
"""

import asyncio
import os
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.main as m  # noqa: E402

failures: list[str] = []

FULL_POLLS = 2          # how many polls report a full staging volume
WORK_PAUSE = 0.05       # stand-in duration for remux / copy-back
SAMPLE_EVERY = 0.005    # stage sampling interval
BIG = 8 * m._BYTES_PER_GB


def check(ok: bool, label: str, detail: str = "") -> None:
    print(f"  {'PASS' if ok else 'FAIL'}  {label}{'  — ' + detail if detail else ''}")
    if not ok:
        failures.append(label)


class _Result:
    def __init__(self, path):
        self.new_path = path


async def run_batch() -> tuple:
    """Drive the real embed chain for one file, recording every stage in order."""
    job_id = uuid.uuid4().hex
    m._job_create(job_id, 1)
    seen: list = []

    def _entry():
        return m._embed_jobs[job_id]["files"][0]

    # --- leaf I/O, stubbed ------------------------------------------------
    polls = {"n": 0}

    def fake_free():
        # Full for the first FULL_POLLS calls, then roomy — forces a real wait
        # through _claim_staging_space's poll loop.
        polls["n"] += 1
        return 0 if polls["n"] <= FULL_POLLS else 500 * m._BYTES_PER_GB

    # The stubs yield briefly so the sampler below can observe the stage while
    # each step is "running" — real ffmpeg and a real network copy both take far
    # longer than this, so the pause stands in for work, it does not create it.
    async def fake_ffmpeg(cmd, *a, **k):
        await asyncio.sleep(WORK_PAUSE)
        # Write the output file. _embed_metadata_staged rejects a zero-byte
        # result as a silent FFmpeg failure, so a stub that produces nothing
        # fails admission and never reaches the stages under test.
        Path(cmd[-1]).write_bytes(b"remuxed")
        return 0, ""

    async def fake_copy(src, dst, on_pct=None):
        await asyncio.sleep(WORK_PAUSE)
        Path(dst).write_bytes(Path(src).read_bytes())
        if on_pct:
            on_pct(1.0)

    # These three pause for the same reason as the remux stub above: the
    # sampler can only observe a stage that is on screen for longer than its
    # interval, and in production all three take real time (a full re-read, a
    # CDN fetch, an XML write plus a catalog commit).
    async def fake_rehash(path, old=None, delete_old=False):
        seen.append(("<observed>", _entry().get("stage")))
        await asyncio.sleep(WORK_PAUSE)
        return "0" * 16

    async def fake_poster(url, dest):
        seen.append(("<observed>", _entry().get("stage")))
        await asyncio.sleep(WORK_PAUSE)
        return False

    def fake_write_nfo(path, meta):
        seen.append(("<observed>", _entry().get("stage")))
        time.sleep(WORK_PAUSE)   # runs in a worker thread; the loop keeps going

    m._staging_free_bytes = fake_free
    m._run_ffmpeg_with_progress = fake_ffmpeg
    m._read_stream_inventory = lambda path: {"streams": [], "chapters": []}
    m._container_write_problem = lambda path: None
    m._copy_with_progress = fake_copy
    m._refresh_fingerprint_after_embed = fake_rehash
    m._download_poster = fake_poster
    m.write_nfo = fake_write_nfo
    m.catalog.log_embed = lambda *a, **k: None
    m._match_cache_rekey = lambda *a, **k: None
    m._match_cache_store.flush = lambda *a, **k: None
    m._probe_duration_seconds = lambda p: 60.0
    # Shrink the poll so the forced wait costs a moment, not 30 s.
    m._STAGING_WAIT_POLL = 0.05
    # Pretend another remux is already holding staging. Without this the claim
    # is refused outright instead of waiting — by design: a file that cannot fit
    # in an IDLE staging dir is a config error, not congestion, and only the
    # congestion branch reports _STAGE_WAITING.
    m._staging_claimed_bytes = BIG
    # A real temp dir to stage into, and a real file so os.replace has something.
    m._EMBED_STAGING_DIR = Path(os.environ["DATA_DIR"])

    # In a media folder: a file directly in the data folder is app state, which the
    # embed refuses since it pins the video's folder against the path policy (S2).
    target = Path(os.environ["DATA_DIR"]) / "library" / "Studio - Performer - Scene.mp4"
    target.parent.mkdir()
    target.write_bytes(b"x" * 32)
    meta = {"title": "Scene", "poster_url": "http://example.invalid/p.jpg",
            "duration_seconds": 60.0}

    # Sample the stage field rather than intercepting writes to it. The entries
    # _embed_one mutates are the SAME dict objects the job holds, so wrapping
    # them in a subclass would have to replace them — which breaks that identity
    # and leaves the job watching a copy nothing writes to.
    order: list = []

    async def sampler(stop: asyncio.Event):
        last = None
        while not stop.is_set():
            files = m._embed_jobs[job_id].get("files") or []
            if files:
                stage = files[0].get("stage")
                if stage is not None and stage != last:
                    order.append(stage)
                    last = stage
            await asyncio.sleep(SAMPLE_EVERY)

    stop = asyncio.Event()
    watcher = asyncio.create_task(sampler(stop))
    tasks = [(_Result(target), target, meta, None)]
    try:
        await m._run_embed_phase(job_id, tasks, embed_mode="embed")
    finally:
        stop.set()
        await watcher
    return order, seen, m._embed_jobs[job_id]["files"][0]


async def main() -> int:
    order, seen, entry = await run_batch()
    observed = [v for _, v in seen]

    print(f"  stages reported, in order: {order}")
    print(f"  stage seen at each post-remux step: {observed}\n")

    check(m._STAGE_WAITING in order,
          "the staging wait is reported (10 minutes of silence otherwise)",
          f"order={order}")
    check(m._STAGE_MUXING in order, "the remux is reported", f"order={order}")
    check(m._STAGE_COPYING in order, "the copy-back is reported", f"order={order}")
    check(m._STAGE_REHASHING in order,
          "the whole-file re-hash is reported", f"order={order}")
    check(m._STAGE_NFO in order, "the NFO write is reported", f"order={order}")

    # Order matters: a stage reported at the wrong time is a guess.
    def before(a, b):
        return a in order and b in order and order.index(a) < order.index(b)

    check(before(m._STAGE_WAITING, m._STAGE_MUXING),
          "waiting is reported BEFORE muxing, not after")
    check(before(m._STAGE_MUXING, m._STAGE_COPYING),
          "muxing is reported before the copy-back")
    check(before(m._STAGE_COPYING, m._STAGE_REHASHING),
          "the copy-back finishes before the re-hash starts")
    check(before(m._STAGE_REHASHING, m._STAGE_NFO),
          "the re-hash finishes before the NFO write")

    # Each observed step must see ITS OWN stage, not a stale neighbour.
    check(observed[:1] == [m._STAGE_REHASHING],
          "the re-hash step sees 'rehashing'", f"saw {observed[:1]}")
    check(m._STAGE_POSTER in observed,
          "the poster step sees 'poster'", f"saw {observed}")
    check(observed[-1:] == [m._STAGE_NFO],
          "the NFO step sees 'nfo'", f"saw {observed[-1:]}")

    check(entry.get("stage") is None,
          "a finished row carries no stage", f"stage={entry.get('stage')!r}")
    check(entry.get("status") in ("done", "warning", "error"),
          "the row still reaches a terminal status", f"status={entry.get('status')!r}")

    unknown = [s for s in order if s not in m._EMBED_STAGES]
    check(not unknown,
          "every reported stage is in _EMBED_STAGES (the client has a label)",
          f"unknown: {unknown}")
    return 1 if failures else 0


if __name__ == "__main__":
    print("embed stages — reported at the point the work starts, never guessed\n")
    code = asyncio.run(main())
    if failures:
        print(f"\nFAILED ({len(failures)}): a stage is missing, out of order, or "
              f"not in the shared vocabulary. The queue panel would show a "
              f"spinner with no explanation, or name the wrong step.")
    else:
        print("\nOK — every stage is reported by the layer that runs it, in order.")
    sys.exit(code)
