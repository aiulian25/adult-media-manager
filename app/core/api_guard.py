"""Who may call the API at all (F05).

Five independent checks, as plain ASGI middleware so streaming responses pass
through untouched:

  Token   With AMM_API_TOKEN set, /api/* needs it, as a header for scripts or as
          the HttpOnly cookie a browser gets from POST /api/session. Desktop builds
          generate one per launch and Electron adds the header itself, so the
          secret never reaches page code, URLs or localStorage. The cookie holds a
          random session id; the server keeps its hash, expiry and the token it was
          issued under, so a session ends on the server, alone (DELETE /api/session)
          or with every other one when the token changes (A16).
  Password
          A server asks every browser for the app's own password
          (app/core/login.py) and answers with the same cookie. A connection from
          this machine itself is asked too: it may be a reverse proxy passing on
          someone else's request, and nothing in the request tells the two apart
          (nginx's bare proxy_pass names its upstream as Host and adds no
          forwarding header). A token, when set, still works as a header.
  Origin  A browser on another site must not be able to drive the API, with or
          without a token.
  Host    Without a token, a request naming an unknown domain may be DNS rebinding:
          a hostile site that re-points its own name at this server and so counts
          as same-origin. Addresses and local names pass; real domains must be
          listed in AMM_ALLOWED_HOSTS. A token makes this unnecessary, since a
          rebinding site has neither the token nor the cookie.

  Size    A request body is refused past a limit, by its declared length or, when
          it declares none, as soon as that much has arrived. A JSON body is read
          whole before any field is checked, so without this anyone who can reach
          the port could fill the server's memory through the sign-in route.

CORS is not used here: it controls what a page may read, not what the server does.
"""

import hashlib
import hmac
import ipaddress
import secrets
import time
from dataclasses import dataclass, field
from typing import Callable, Optional
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.requests import cookie_parser
from starlette.responses import JSONResponse

TOKEN_HEADER = "x-amm-token"
SESSION_COOKIE = "amm_session"
SESSION_PATH = "/api/session"
PROTECTED_PREFIX = "/api/"
PUBLIC_API_PATHS = frozenset({"/api/health", SESSION_PATH})
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_TOKEN_FINGERPRINT_LABEL = b"amm-session-token-v1"
SESSION_LIFETIME_SECONDS = 30 * 24 * 3600
_SESSION_ID_BYTES = 32
# Old sessions go first once this many are kept, so repeated logins can't grow the store.
_MAX_SESSIONS = 200
_BEARER_PREFIX = "bearer "
_LOCAL_SUFFIXES = (".local", ".localhost")
_HTTP_FORBIDDEN = 403
_HTTP_TOO_LARGE = 413
_TOO_LARGE_MESSAGE = "The request is too large."
# Routes anyone can call take a sign-in and nothing else.
PUBLIC_BODY_LIMIT_BYTES = 16 * 1024
# The largest thing the app accepts as one JSON body is a saved review, capped at
# 64 MB by its own route; this leaves room for what wraps it.
BODY_LIMIT_BYTES = 96 * 1024 * 1024
_REQUEST_BODY = "http.request"
_RESPONSE_START = "http.response.start"
_HTTP_UNAUTHORIZED = 401
# Which credential a 401 asks the page for.
SIGN_IN_WITH_PASSWORD = "password"
SIGN_IN_WITH_TOKEN = "token"


def _host_name(host_header: str) -> str:
    """The name from a Host value: no port, no IPv6 brackets, lower case."""
    return (urlsplit(f"//{host_header}").hostname or "").lower()


def _is_local_style_host(name: str) -> bool:
    if not name or name == "localhost" or "." not in name or name.endswith(_LOCAL_SUFFIXES):
        return True
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


def _session_key(session_id: str) -> str:
    """What the store keeps for a session: its hash, so the stored file can't be used as cookies."""
    return hashlib.sha256(session_id.encode()).hexdigest()


def _without_old_sessions(sessions: dict, now: float) -> dict:
    current = {key: record for key, record in sessions.items() if record.get("expires", 0) >= now}
    newest = sorted(current, key=lambda key: current[key]["expires"], reverse=True)[:_MAX_SESSIONS - 1]
    return {key: current[key] for key in newest}


class InMemorySessions:
    """Where sessions live when the app gives the guard no store: until the process ends.
    The app passes a store saved in its data folder, with the same two methods."""

    def __init__(self):
        self._sessions: dict = {}

    def get_key(self, key: str):
        return self._sessions.get(key)

    def mutate(self, change) -> bool:
        return bool(change(self._sessions))


@dataclass
class ApiGuard:
    token: str = ""
    allowed_hosts: frozenset = field(default_factory=frozenset)
    # Browser sessions: a store with get_key() and mutate(), like the app's JSON stores.
    sessions: object = field(default_factory=InMemorySessions)
    # Whether a browser from another machine signs in with the app's password.
    password_login: bool = False
    # Changes whenever the password does, which ends every session issued under it.
    password_stamp: Callable[[], str] = str
    # Routes that stream their body to disk under a limit of their own.
    self_limiting_paths: frozenset = field(default_factory=frozenset)

    def body_limit(self, path: str) -> Optional[int]:
        """The most bytes a request to ``path`` may carry, or None where the route limits itself."""
        if path in self.self_limiting_paths:
            return None
        signed_in_route = path.startswith(PROTECTED_PREFIX) and path not in PUBLIC_API_PATHS
        return BODY_LIMIT_BYTES if signed_in_route else PUBLIC_BODY_LIMIT_BYTES

    def sign_in_mode(self) -> Optional[str]:
        if self.password_login:
            return SIGN_IN_WITH_PASSWORD
        return SIGN_IN_WITH_TOKEN if self.token else None

    def _token_fingerprint(self) -> str:
        bound_to = _TOKEN_FINGERPRINT_LABEL + self.password_stamp().encode()
        return hmac.new(self.token.encode(), bound_to, hashlib.sha256).hexdigest()

    def issue_session(self, now: Optional[float] = None) -> str:
        """A new random session id for the cookie: proves the token was presented,
        without being it, until it expires or is ended."""
        now = time.time() if now is None else now
        session_id = secrets.token_urlsafe(_SESSION_ID_BYTES)
        record = {"expires": now + SESSION_LIFETIME_SECONDS, "token": self._token_fingerprint()}

        def add(sessions: dict) -> bool:
            kept = _without_old_sessions(sessions, now)
            sessions.clear()
            sessions.update(kept)
            sessions[_session_key(session_id)] = record
            return True
        self.sessions.mutate(add)
        return session_id

    def session_is_valid(self, cookie: str, now: Optional[float] = None) -> bool:
        if not cookie:
            return False
        now = time.time() if now is None else now
        record = self.sessions.get_key(_session_key(cookie))
        if not record or record.get("expires", 0) < now:
            return False
        return hmac.compare_digest(str(record.get("token", "")), self._token_fingerprint())

    def end_session(self, cookie: str) -> None:
        if cookie:
            self.sessions.mutate(lambda sessions: sessions.pop(_session_key(cookie), None) is not None)

    def token_matches(self, candidate: str) -> bool:
        return hmac.compare_digest(candidate.encode(), self.token.encode())

    def _has_credential(self, headers: Headers) -> bool:
        authorization = headers.get("authorization", "")
        presented = headers.get(TOKEN_HEADER, "")
        if authorization.lower().startswith(_BEARER_PREFIX):
            presented = authorization[len(_BEARER_PREFIX):]
        if self.token and presented and self.token_matches(presented):
            return True
        return self.session_is_valid(cookie_parser(headers.get("cookie", "")).get(SESSION_COOKIE, ""))

    def _origin_allowed(self, headers: Headers) -> bool:
        origin = headers.get("origin")
        if origin is None:
            return True   # not a cross-site browser write: browsers send Origin on those
        parts = urlsplit(origin)
        same_origin = parts.netloc.lower() == headers.get("host", "").lower()
        return same_origin or (parts.hostname or "").lower() in self.allowed_hosts

    def is_signed_in(self, headers: Headers) -> bool:
        """Whether this request may see what only the app's user may: it carries a
        credential, or the server asks for none."""
        return self.sign_in_mode() is None or self._has_credential(headers)

    def rejection(self, method: str, path: str, headers: Headers) -> Optional[tuple[int, str]]:
        """(status, reason) when this request must not reach the app, else None."""
        host = _host_name(headers.get("host", ""))
        # A rebinding site has no cookie, so a server that asks for one needs no host list.
        is_open = self.sign_in_mode() is None
        if is_open and host not in self.allowed_hosts and not _is_local_style_host(host):
            return _HTTP_FORBIDDEN, ("This host name is not allowed. Add it to AMM_ALLOWED_HOSTS "
                                     "or protect the API with AMM_API_TOKEN.")
        if not path.startswith(PROTECTED_PREFIX):
            return None
        if headers.get("sec-fetch-site") == "cross-site":
            return _HTTP_FORBIDDEN, "Cross-site requests are not allowed"
        if method not in SAFE_METHODS and not self._origin_allowed(headers):
            return _HTTP_FORBIDDEN, "Cross-origin requests are not allowed"
        if path not in PUBLIC_API_PATHS and not self.is_signed_in(headers):
            return _HTTP_UNAUTHORIZED, "Authentication required"
        return None


class ApiGuardMiddleware:
    def __init__(self, app, guard: ApiGuard):
        self.app = app
        self.guard = guard

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        rejected = self.guard.rejection(scope["method"], scope["path"], headers)
        if rejected is not None:
            status, reason = rejected
            await JSONResponse({"detail": reason}, status_code=status)(scope, receive, send)
            return
        limit = self.guard.body_limit(scope["path"])
        if limit is None:
            await self.app(scope, receive, send)
            return
        declared = headers.get("content-length", "")
        if declared.isdigit() and int(declared) > limit:
            await _too_large(scope, receive, send)
            return
        await _LimitedBody(self.app, limit)(scope, receive, send)


async def _too_large(scope, receive, send) -> None:
    await JSONResponse({"detail": _TOO_LARGE_MESSAGE}, status_code=_HTTP_TOO_LARGE)(scope, receive, send)


class _BodyOverLimit(Exception):
    pass


class _LimitedBody:
    """Runs the app on a request whose body is cut off once it passes ``limit``.

    The app is stopped by an error from its own read. Frameworks turn such an
    error into an answer of their own, so whatever the app sends after the cut
    is dropped and the request is answered here.
    """

    def __init__(self, app, limit: int):
        self.app = app
        self.limit = limit
        self.received = 0
        self.over_limit = False
        self.answer_started = False

    async def __call__(self, scope, receive, send) -> None:
        async def counted_receive():
            message = await receive()
            if message["type"] != _REQUEST_BODY:
                return message
            self.received += len(message.get("body", b""))
            if self.received > self.limit:
                self.over_limit = True
                raise _BodyOverLimit()
            return message

        async def send_unless_cut_off(message) -> None:
            if self.over_limit:
                return
            self.answer_started = self.answer_started or message["type"] == _RESPONSE_START
            await send(message)

        try:
            await self.app(scope, counted_receive, send_unless_cut_off)
        except _BodyOverLimit:
            pass
        if self.over_limit and not self.answer_started:
            await _too_large(scope, receive, send)
