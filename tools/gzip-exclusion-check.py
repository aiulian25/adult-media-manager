#!/usr/bin/env python3
"""
Regression guard for response compression: text is gzipped, already-compressed
media is not, and SSE is never touched.

    DATA_DIR=$(mktemp -d) AMM_NATIVE=1 PYTHONPATH=. .venv/bin/python3 \
        tools/gzip-exclusion-check.py

Exit 0 = pass, 1 = fail. Drives the real ASGI app in-process through
httpx.ASGITransport — no server, no port, no network.

Why this file exists
--------------------
`_build_gzip_middleware` (app/main.py) widens starlette's exclusion set so woff2
fonts and PNG/JPEG images are not re-compressed. It does that by leaning on
starlette internals (GZipResponder, IdentityResponder,
`content_type_is_excluded`) because the library exposes no public hook — the
excluded list is a module constant read inside the responder.

Those names are private. A starlette upgrade could rename them, and the failure
would be SILENT in both directions:

  * the import guard falls back to the stock middleware, and every font and
    image quietly goes back to costing CPU for ~7 bytes; or
  * the responder subclass still loads but its flag is no longer read, with the
    same result and no error anywhere.

Neither shows up in any other test — the app keeps working, just wastefully. So
this asserts the OBSERVABLE contract instead of the implementation: ask the app
for one of each kind of response and check the Content-Encoding that comes back.

The SSE case matters most: gzip buffering `text/event-stream` would stall live
scan/match progress behind the compressor, which is the app's most
latency-sensitive path.
"""

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx  # noqa: E402
import app.main as m  # noqa: E402

failures: list[str] = []


def check(ok: bool, label: str, detail: str = "") -> None:
    print(f"  {'PASS' if ok else 'FAIL'}  {label}{'  — ' + detail if detail else ''}")
    if not ok:
        failures.append(label)


async def main() -> None:
    transport = httpx.ASGITransport(app=m.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://check") as client:
        async def enc(path: str) -> tuple:
            r = await client.get(path, headers={"Accept-Encoding": "gzip"})
            return r.status_code, r.headers.get("content-encoding"), r.headers.get("content-type", "")

        print("compressible text SHOULD be gzipped")
        for path in ("/", "/static/style.css", "/static/js/core.js",
                     "/static/fonts.css", "/static/locales/en.json"):
            status, encoding, _ = await enc(path)
            check(status == 200 and encoding == "gzip", f"{path} is gzipped",
                  f"HTTP {status}, content-encoding={encoding!r}")

        print("\nalready-compressed media should NOT be gzipped")
        media = ["/static/fonts/inter-latin.woff2",
                 "/static/fonts/jetbrains-mono-latin.woff2",
                 "/static/icon-64.png",
                 "/static/icon.png"]
        for path in media:
            status, encoding, ctype = await enc(path)
            check(status == 200 and encoding is None,
                  f"{path} is served raw",
                  f"HTTP {status}, content-encoding={encoding!r}, type={ctype}")

        print("\nthe served bytes are still intact")
        r = await client.get("/static/fonts/inter-latin.woff2",
                             headers={"Accept-Encoding": "gzip"})
        on_disk = (m.STATIC_DIR / "fonts" / "inter-latin.woff2").read_bytes()
        check(r.content[:4] == b"wOF2", "woff2 magic survives the middleware",
              f"first bytes {r.content[:4]!r}")
        check(r.content == on_disk, "response is byte-identical to the file on disk",
              f"{len(r.content)} B vs {len(on_disk)} B")

        print("\nsmall responses stay raw (below minimum_size)")
        status, encoding, _ = await enc("/api/health")
        check(status == 200 and encoding is None, "/api/health is not gzipped",
              f"content-encoding={encoding!r}")

        print("\nSSE must never be compressed (it would buffer live progress)")
        session = await client.post("/api/scan-session",
                                    json={"path": "/nonexistent-amm-check", "recursive": False})
        sid = session.json().get("session_id")
        async with client.stream("GET", f"/api/scan-stream?session_id={sid}",
                                 headers={"Accept-Encoding": "gzip"}) as r:
            ctype = r.headers.get("content-type", "")
            encoding = r.headers.get("content-encoding")
            await r.aread()
        check(encoding is None, "scan-stream is not gzipped",
              f"content-encoding={encoding!r}, type={ctype}")
        check(ctype.startswith("text/event-stream"), "scan-stream is still SSE", ctype)


if __name__ == "__main__":
    print("response compression — text in, media out")
    asyncio.run(main())
    if failures:
        print(f"\nFAIL — {len(failures)} check(s): {', '.join(failures)}")
        print("If only the media checks failed, starlette's gzip internals changed and\n"
              "_build_gzip_middleware fell back to the stock middleware — see its docstring.")
        sys.exit(1)
    print("\nOK — text compressed, media untouched, SSE live.")
