"""One request budget per metadata provider (R18).

Every lookup to a provider goes through its client's budget, whichever match
run, tab or manual fetch makes it:
  - at most ``limit`` requests are in flight at once;
  - a 429 pauses every request to that provider until its Retry-After has
    passed, and the request is then sent again; 5xx answers and dropped
    connections are retried after a short backoff. A wait longer than
    ``RETRY_AFTER_MAX_SECONDS``, or a third failure, is returned to the caller
    as it is, so the file shows the cause and can be retried later;
  - a 401 or 403 is never retried, and the budget then refuses further requests
    without sending them, until the key is changed (a new client and budget)
    or Settings is saved again;
  - identical requests in flight at the same time are sent once and share the
    answer, as when two files parse to the same search.
No quota is invented: the only pacing is the limit and what the provider asks for.
"""

import asyncio
import email.utils
import math
import time
from contextvars import ContextVar
from typing import Awaitable, Callable, Hashable, Optional

import httpx

from app.core.operations import AdjustableGate

ERROR_AUTH = "auth"
ERROR_RATE_LIMIT = "rate_limit"
ERROR_NETWORK = "network"
ERROR_REJECTED = "rejected"             # the provider answered, and refused the request

AUTH_STATUSES = frozenset({401, 403})
RATE_LIMIT_STATUS = 429
CLIENT_ERROR_STATUSES = range(400, 500)
TRANSIENT_STATUSES = frozenset({500, 502, 503, 504})
MAX_ATTEMPTS = 3
BACKOFF_SECONDS = (1.0, 4.0)            # before the second and the third attempt
RETRY_AFTER_MAX_SECONDS = 60.0
DEFAULT_LIMIT = 5                       # what one match run already allowed
LIMIT_MIN, LIMIT_MAX = 1, DEFAULT_LIMIT

STATE_READY = "ready"
STATE_WAITING = "waiting"
STATE_KEY_REJECTED = "key_rejected"
STATE_NOT_CONFIGURED = "not_configured"


class CredentialsRejected(httpx.HTTPError):
    """The provider already refused this key; nothing was sent."""


def error_kind(error: Exception) -> str:
    """auth | rate_limit | rejected | network — what the user is told about a failed lookup."""
    if isinstance(error, CredentialsRejected):
        return ERROR_AUTH
    response = getattr(error, "response", None)
    status = response.status_code if isinstance(response, httpx.Response) else None
    if status in AUTH_STATUSES:
        return ERROR_AUTH
    if status == RATE_LIMIT_STATUS:
        return ERROR_RATE_LIMIT
    if status in CLIENT_ERROR_STATUSES:
        return ERROR_REJECTED
    return ERROR_NETWORK


def describe(error: Exception) -> str:
    """A log line's worth about a failure: never the URL, query or headers."""
    response = getattr(error, "response", None)
    if isinstance(response, httpx.Response):
        return f"HTTP {response.status_code}"
    return type(error).__name__


def retry_after_seconds(response: httpx.Response, now: float) -> Optional[float]:
    """The response's Retry-After in seconds (a number or an HTTP date), if it has one."""
    value = response.headers.get("Retry-After", "").strip()
    if not value:
        return None
    if value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, when.timestamp() - now)


class LookupErrors:
    """The last lookup error, kept per asyncio task: concurrent files never see each other's."""

    def __init__(self, name: str):
        self._variable: ContextVar[Optional[str]] = ContextVar(f"{name}_last_error", default=None)

    def __get__(self, instance, owner):
        return self._variable.get()

    def __set__(self, instance, kind: Optional[str]) -> None:
        self._variable.set(kind)


class ProviderBudget:
    def __init__(self, limit: int = DEFAULT_LIMIT, clock: Callable[[], float] = time.monotonic,
                 wall_clock: Callable[[], float] = time.time, sleep=asyncio.sleep):
        self._gate = AdjustableGate(limit)
        self._clock = clock
        self._wall_clock = wall_clock
        self._sleep = sleep
        self._resume_at = 0.0
        self._credentials_rejected = False
        self._in_flight: dict[Hashable, asyncio.Future] = {}

    def set_limit(self, limit: int) -> None:
        self._gate.set_limit(limit)

    def reject_credentials(self) -> None:
        self._credentials_rejected = True

    def clear_rejected_credentials(self) -> None:
        """Try the key again (the user saved Settings); a pause the provider asked for stays."""
        self._credentials_rejected = False

    def status(self) -> dict:
        if self._credentials_rejected:
            return {"state": STATE_KEY_REJECTED, "wait_seconds": 0}
        wait = self._resume_at - self._clock()
        if wait > 0:
            return {"state": STATE_WAITING, "wait_seconds": math.ceil(wait)}
        return {"state": STATE_READY, "wait_seconds": 0}

    async def _wait_turn(self) -> None:
        while (wait := self._resume_at - self._clock()) > 0:
            await self._sleep(wait)

    def _delay_before_retry(self, response: httpx.Response, attempt: int) -> Optional[float]:
        """How long to wait before sending again, or None to give the answer back."""
        if attempt == MAX_ATTEMPTS:
            return None
        asked = retry_after_seconds(response, self._wall_clock())
        if asked is None:
            return BACKOFF_SECONDS[attempt - 1]
        return asked if asked <= RETRY_AFTER_MAX_SECONDS else None

    async def request(self, send: Callable[[], Awaitable[httpx.Response]],
                      key: Optional[Hashable] = None) -> httpx.Response:
        """Send through the budget; the final response is returned whatever its status.

        Requests with the same ``key`` in flight at once are sent once. The shared
        send runs on its own, so one caller cancelling does not cancel the others."""
        if key is None:
            return await self._send(send)
        shared = self._in_flight.get(key)
        if shared is None:
            shared = asyncio.ensure_future(self._send(send))
            self._in_flight[key] = shared
            shared.add_done_callback(lambda finished: self._finished(key, finished))
        return await asyncio.shield(shared)

    def _finished(self, key: Hashable, finished: asyncio.Future) -> None:
        self._in_flight.pop(key, None)
        if not finished.cancelled():
            finished.exception()    # retrieved, so a send every caller abandoned is not reported as lost

    async def _send(self, send: Callable[[], Awaitable[httpx.Response]]) -> httpx.Response:
        if self._credentials_rejected:
            raise CredentialsRejected("the provider refused this key")
        for attempt in range(1, MAX_ATTEMPTS + 1):
            await self._wait_turn()
            try:
                async with self._gate:
                    response = await send()
            except httpx.TransportError:
                if attempt == MAX_ATTEMPTS:
                    raise
                await self._sleep(BACKOFF_SECONDS[attempt - 1])
                continue
            status = response.status_code
            if status in AUTH_STATUSES:
                self.reject_credentials()
                return response
            retryable = status == RATE_LIMIT_STATUS or status in TRANSIENT_STATUSES
            delay = self._delay_before_retry(response, attempt) if retryable else None
            if delay is None:
                return response
            if status == RATE_LIMIT_STATUS:
                self._resume_at = max(self._resume_at, self._clock() + delay)
            else:
                await self._sleep(delay)
