"""A TestClient that behaves like the real server for background work.

A plain TestClient opens a new event loop for each request and closes it after,
which kills the tasks a request leaves running. This one keeps a single loop, and
each call returns once that work has finished, so tests see its final state.
"""

import asyncio
import atexit

from anyio.from_thread import start_blocking_portal
from fastapi.testclient import TestClient

from app import main

_portal_context = start_blocking_portal()
_portal = _portal_context.__enter__()
atexit.register(_portal_context.__exit__, None, None, None)


async def _background_work_finished() -> None:
    while main._tracked_tasks:
        await asyncio.gather(*main._tracked_tasks, return_exceptions=True)
        # Finished tasks leave the set in a callback, which needs the loop to run.
        await asyncio.sleep(0)


# Tests reach the API without signing in, whichever module imported the app first
# and with whatever environment. The sign-in tests turn the password back on.
main._api_guard.password_login = False

LOCAL_BASE_URL = "http://127.0.0.1"
LOCAL_CLIENT = ("127.0.0.1", 50000)


class SettledClient(TestClient):
    def __init__(self, *arguments, **options):
        options.setdefault("base_url", LOCAL_BASE_URL)
        options.setdefault("client", LOCAL_CLIENT)
        super().__init__(*arguments, **options)
        self.portal = _portal

    def request(self, *arguments, **options):
        response = super().request(*arguments, **options)
        _portal.call(_background_work_finished)
        return response
