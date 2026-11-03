"""Who may call the API at all (F05).

Three independent checks, as plain ASGI middleware so streaming responses pass
through untouched:

  Token   With AMM_API_TOKEN set, /api/* needs it, as a header for scripts or as
          the HttpOnly cookie a browser gets from POST /api/session. Desktop builds
          generate one per launch and Electron adds the header itself, so the
          secret never reaches page code, URLs or localStorage.
  Origin  A browser on another site must not be able to drive the API, with or
          without a token.
  Host    Without a token, a request naming an unknown domain may be DNS rebinding:
          a hostile site that re-points its own name at this server and so counts
          as same-origin. Addresses and local names pass; real domains must be
          listed in AMM_ALLOWED_HOSTS. A token makes this unnecessary, since a
          rebinding site has neither the token nor the cookie.

CORS is not used here: it controls what a page may read, not what the server does.
"""

import hashlib
import hmac
import ipaddress
from dataclasses import dataclass, field
from typing import Optional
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
_SESSION_KEY_LABEL = b"amm-session-v1"
_BEARER_PREFIX = "bearer "
_LOCAL_SUFFIXES = (".local", ".localhost")
_HTTP_FORBIDDEN = 403
_HTTP_UNAUTHORIZED = 401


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


@dataclass
class ApiGuard:
    token: str = ""
    allowed_hosts: frozenset = field(default_factory=frozenset)

    def session_value(self) -> str:
        """What the cookie holds: proves the token was presented without being it."""
        return hmac.new(self.token.encode(), _SESSION_KEY_LABEL, hashlib.sha256).hexdigest()

    def token_matches(self, candidate: str) -> bool:
        return hmac.compare_digest(candidate.encode(), self.token.encode())

    def _has_credential(self, headers: Headers) -> bool:
        authorization = headers.get("authorization", "")
        presented = headers.get(TOKEN_HEADER, "")
        if authorization.lower().startswith(_BEARER_PREFIX):
            presented = authorization[len(_BEARER_PREFIX):]
        if presented and self.token_matches(presented):
            return True
        cookie = cookie_parser(headers.get("cookie", "")).get(SESSION_COOKIE, "")
        return hmac.compare_digest(cookie.encode(), self.session_value().encode())

    def _origin_allowed(self, headers: Headers) -> bool:
        origin = headers.get("origin")
        if origin is None:
            return True   # not a cross-site browser write: browsers send Origin on those
        parts = urlsplit(origin)
        same_origin = parts.netloc.lower() == headers.get("host", "").lower()
        return same_origin or (parts.hostname or "").lower() in self.allowed_hosts

    def rejection(self, method: str, path: str, headers: Headers) -> Optional[tuple[int, str]]:
        """(status, reason) when this request must not reach the app, else None."""
        host = _host_name(headers.get("host", ""))
        if not self.token and host not in self.allowed_hosts and not _is_local_style_host(host):
            return _HTTP_FORBIDDEN, ("This host name is not allowed. Add it to AMM_ALLOWED_HOSTS "
                                     "or protect the API with AMM_API_TOKEN.")
        if not path.startswith(PROTECTED_PREFIX):
            return None
        if headers.get("sec-fetch-site") == "cross-site":
            return _HTTP_FORBIDDEN, "Cross-site requests are not allowed"
        if method not in SAFE_METHODS and not self._origin_allowed(headers):
            return _HTTP_FORBIDDEN, "Cross-origin requests are not allowed"
        if self.token and path not in PUBLIC_API_PATHS and not self._has_credential(headers):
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
        rejected = self.guard.rejection(scope["method"], scope["path"], Headers(scope=scope))
        if rejected is None:
            await self.app(scope, receive, send)
            return
        status, reason = rejected
        await JSONResponse({"detail": reason}, status_code=status)(scope, receive, send)
