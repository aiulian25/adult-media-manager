#!/usr/bin/env python3
"""
Regression guard: a returning client can always find work that is still running.

    DATA_DIR=$(mktemp -d) AMM_NATIVE=1 PYTHONPATH=. ./.venv/bin/python3 \
        tools/jobs-listing-check.py

Exit 0 = pass, 1 = fail. In-process via TestClient — no ffmpeg, no NAS, no network.

Why this file exists
--------------------
For a long time the ONLY job route was /api/embed-status/{job_id}, and the id
lived in one browser's localStorage. Every other way of arriving at the app —
a second device, a private window, cleared storage, or the same browser during a
chunked batch before the id was ever persisted — showed an idle app sitting on
top of a live embed. No amount of client-side state fixes that; the server has
to be able to answer "is anything running?".

/api/jobs/active answers it, and the rules it must keep are asserted below:

  • a running job is listed, and keeps its identity and counts;
  • a job that finished RECENTLY is still listed — that is how someone who
    stepped away learns the batch ended, and whether it ended cleanly;
  • a job past its TTL is gone, so the list cannot grow without bound;
  • a long-running job is NEVER pruned, however long it runs (the TTL clock
    starts at completion — the exact bug F1 fixed for embed_status, and the
    reason both endpoints share one prune helper);
  • the response carries no filesystem paths;
  • /api/jobs/active is not swallowed by the /api/embed-status/{job_id} style
    of path-parameter route, and returns real JSON rather than a 404/422.
"""

import os
import sys
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.main as m  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

failures: list[str] = []
client = TestClient(m.app)


def check(ok: bool, label: str, detail: str = "") -> None:
    print(f"  {'PASS' if ok else 'FAIL'}  {label}{'  — ' + detail if detail else ''}")
    if not ok:
        failures.append(label)


def active() -> dict:
    r = client.get("/api/jobs/active")
    assert r.status_code == 200, f"/api/jobs/active returned {r.status_code}"
    return r.json()


def reset() -> None:
    m._embed_jobs.clear()
    # Settle the store too. _job_create writes a 'running' row, so clearing only
    # memory would leave every job this test made looking like an orphan — and
    # the orphan assertion below has to be able to point at exactly one.
    for r in m._job_store.list_running():
        m._job_store.finish(r["job_id"], "complete")


def main() -> int:
    print("a running job is findable without knowing its id")
    reset()
    running = uuid.uuid4().hex
    job = m._job_create(running, 47)
    job["done"] = 31
    body = active()
    ids = [j["job_id"] for j in body["jobs"]]
    check(running in ids, "the running job is listed", f"ids={ids}")
    row = next((j for j in body["jobs"] if j["job_id"] == running), {})
    check(row.get("total") == 47 and row.get("done") == 31,
          "its counts survive the trip", f"{row.get('done')}/{row.get('total')}")
    check(row.get("status") == "running", "it is reported as running",
          f"status={row.get('status')!r}")
    check(isinstance(row.get("elapsed"), (int, float)),
          "it carries an elapsed time", f"elapsed={row.get('elapsed')!r}")

    print("\na job that finished while the user was away is still reported")
    reset()
    done_id = uuid.uuid4().hex
    m._job_create(done_id, 5)
    m._embed_jobs[done_id].update(
        {"done": 5, "complete": True, "finished": m._time.monotonic(),
         "warnings": [{"path": "/mnt/nas/secret-folder/a.mp4", "warning": "x"}]})
    body = active()
    row = next((j for j in body["jobs"] if j["job_id"] == done_id), {})
    check(bool(row), "the just-finished job is listed")
    check(row.get("complete") is True, "it is reported complete")
    check(row.get("warnings") == 1,
          "warnings are reported as a COUNT, not a list", f"got {row.get('warnings')!r}")

    print("\nno filesystem paths leave through this route")
    blob = client.get("/api/jobs/active").text
    check("secret-folder" not in blob and "/mnt/nas" not in blob,
          "the response body contains no paths from the job's warnings")

    print("\nthe list cannot grow without bound")
    reset()
    old_id = uuid.uuid4().hex
    m._job_create(old_id, 1)
    m._embed_jobs[old_id].update(
        {"done": 1, "complete": True,
         "finished": m._time.monotonic() - (m.EMBED_JOB_TTL + 60)})
    body = active()
    check(old_id not in [j["job_id"] for j in body["jobs"]],
          "a job past its TTL is pruned from the listing")

    print("\nbut a long-running job is never pruned, however long it runs")
    reset()
    marathon = uuid.uuid4().hex
    job = m._job_create(marathon, 200)
    # Created far longer ago than the TTL and still going — the F1 case.
    job["created"] = m._time.monotonic() - (m.EMBED_JOB_TTL * 10)
    job["done"] = 3
    body = active()
    check(marathon in [j["job_id"] for j in body["jobs"]],
          "a job older than 10x the TTL is still listed while running",
          "pruning on creation time would delete exactly the job this "
          "endpoint exists to report")

    print("\nrouting")
    reset()
    r = client.get("/api/jobs/active")
    check(r.status_code == 200 and isinstance(r.json().get("jobs"), list),
          "/api/jobs/active resolves to the listing, not a path-param route",
          f"HTTP {r.status_code}")
    r404 = client.get(f"/api/embed-status/{uuid.uuid4().hex}")
    check(r404.status_code == 404,
          "an unknown job id still 404s (the sibling route is unaffected)",
          f"HTTP {r404.status_code}")

    print("\nthe durable cross-check")
    reset()
    orphan = uuid.uuid4().hex
    m._job_store.create(orphan, "embed", 3)   # in the store, never in memory
    body = active()
    check(orphan in body.get("orphaned", []),
          "a store row with no live job is surfaced, not silently dropped",
          f"orphaned={body.get('orphaned')}")
    check(isinstance(body.get("interrupted"), list),
          "interrupted summaries are part of discovery")
    check(orphan not in [j["job_id"] for j in body["jobs"]],
          "and it is not served as if it were live")
    m._job_store.finish(orphan, "complete")   # tidy up for reruns

    print("\nJobStore.list_running")
    live_id = uuid.uuid4().hex
    m._job_store.create(live_id, "embed", 9)
    rows = m._job_store.list_running()
    check(any(r["job_id"] == live_id for r in rows),
          "a running row is returned", f"{len(rows)} row(s)")
    m._job_store.finish(live_id, "complete")
    rows_after = m._job_store.list_running()
    check(not any(r["job_id"] == live_id for r in rows_after),
          "a finished row is not")
    m._job_store.interrupt_running()
    check(not any(r["status"] != "running" for r in m._job_store.list_running()),
          "nothing non-running is ever returned")

    return 1 if failures else 0


if __name__ == "__main__":
    print("job listing — running work is findable without the id\n")
    code = main()
    if failures:
        print(f"\nFAILED ({len(failures)}): a returning client could miss work that "
              f"is still running, keep a stale job forever, or receive filesystem "
              f"paths it did not ask for.")
    else:
        print("\nOK — running and just-finished work is listed; stale work is not.")
    sys.exit(code)
