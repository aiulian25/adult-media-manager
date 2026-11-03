"""
Fetching artwork from a URL a provider or a user supplied, without letting that
URL reach the machine's own network or exhaust its memory (F29).

The host is resolved once and every address checked; the request then goes to
those exact addresses, in the system's order, the next tried only when one can't
be connected to, with the hostname kept for the Host header and TLS, so a
second DNS answer can't swap in a private target. The body is read in chunks and
abandoned at the cap, and it must actually be an image.
"""

import asyncio
import ipaddress
import socket
from typing import Optional
from urllib.parse import urlsplit, urlunsplit

import httpx

_ALLOWED_SCHEMES = ("http", "https")
_DEFAULT_PORTS = {"http": 80, "https": 443}
_SUCCESS = 200
_IMAGE_TYPE_PREFIX = "image/"

# What a real image starts with. A server can call anything image/*.
_IMAGE_SIGNATURES = (
    (0, b"\xff\xd8\xff"),          # JPEG
    (0, b"\x89PNG\r\n\x1a\n"),     # PNG
    (0, b"GIF87a"), (0, b"GIF89a"),
    (8, b"WEBP"),                  # RIFF....WEBP
    (4, b"ftypavif"), (4, b"ftypheic"), (4, b"ftypmif1"),
    (0, b"BM"),                    # BMP
)


class ImageFetchRefused(Exception):
    """The image was not fetched, for the reason given."""


REASON_BAD_URL = "its address is not a plain http(s) URL"
REASON_LOCAL = "its address is on a local or private network"
REASON_UNRESOLVED = "its host could not be found"
REASON_UNREACHABLE = "the server could not be reached"
REASON_STATUS = "the server did not return it"
REASON_NOT_IMAGE = "what came back is not an image"
REASON_TOO_LARGE = "it is larger than {limit} MB"
_BYTES_PER_MEGABYTE = 1024 * 1024


def is_public_address(address: str) -> bool:
    """Whether an address is on the public internet, the only place artwork comes from."""
    # An IPv4 address written as IPv6 (::ffff:10.0.0.1) is judged by the IPv4
    # address; ipaddress does that itself on every supported Python.
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    return ip.is_global and not ip.is_multicast


def _looks_like_image(data: bytes) -> bool:
    return any(data[offset:offset + len(signature)] == signature
               for offset, signature in _IMAGE_SIGNATURES)


async def _resolve(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    try:
        answers = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError):
        raise ImageFetchRefused(REASON_UNRESOLVED) from None
    # The system's order, not sorted: it puts a family this machine can't reach
    # (IPv6 on a default Docker network) last.
    return list(dict.fromkeys(answer[4][0] for answer in answers))


def _pinned_url(parts, address: str) -> str:
    host = f"[{address}]" if ":" in address else address
    netloc = f"{host}:{parts.port}" if parts.port else host
    return urlunsplit((parts.scheme, netloc, parts.path or "/", parts.query, ""))


async def fetch_image(url: str, *, max_bytes: int, timeout_seconds: float,
                      allowed_hosts: frozenset = frozenset(),
                      transport: Optional[httpx.AsyncBaseTransport] = None) -> bytes:
    """Return the image at ``url``, or raise ImageFetchRefused with the reason.

    ``allowed_hosts`` names hosts the operator trusts on a local network; they
    skip the address check and nothing else.
    """
    parts = urlsplit(url or "")
    if parts.scheme not in _ALLOWED_SCHEMES or not parts.hostname or parts.username or parts.password:
        raise ImageFetchRefused(REASON_BAD_URL)
    host = parts.hostname.lower()
    try:
        port = parts.port or _DEFAULT_PORTS[parts.scheme]
    except ValueError:
        raise ImageFetchRefused(REASON_BAD_URL) from None

    addresses = await _resolve(host, port)
    if not addresses:
        raise ImageFetchRefused(REASON_UNRESOLVED)
    if host not in allowed_hosts and not all(map(is_public_address, addresses)):
        raise ImageFetchRefused(REASON_LOCAL)

    headers = {"User-Agent": "Adult-Media-Manager/1.0",
               "Host": host if not parts.port else f"{host}:{parts.port}"}
    for address in addresses:
        try:
            data = await _download(_pinned_url(parts, address), headers, host,
                                   max_bytes, timeout_seconds, transport)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            continue
        except httpx.HTTPError:
            raise ImageFetchRefused(REASON_UNREACHABLE) from None
        if not _looks_like_image(data):
            raise ImageFetchRefused(REASON_NOT_IMAGE)
        return data
    raise ImageFetchRefused(REASON_UNREACHABLE)


async def _download(url: str, headers: dict, host: str, max_bytes: int, timeout_seconds: float,
                    transport: Optional[httpx.AsyncBaseTransport]) -> bytes:
    too_large = REASON_TOO_LARGE.format(limit=max_bytes // _BYTES_PER_MEGABYTE)
    async with httpx.AsyncClient(timeout=timeout_seconds, follow_redirects=False,
                                 transport=transport) as client:
        async with client.stream("GET", url, headers=headers,
                                 extensions={"sni_hostname": host}) as response:
            if response.status_code != _SUCCESS:
                raise ImageFetchRefused(REASON_STATUS)
            if not response.headers.get("content-type", "").lower().startswith(_IMAGE_TYPE_PREFIX):
                raise ImageFetchRefused(REASON_NOT_IMAGE)
            declared = response.headers.get("content-length", "")
            if declared.isdigit() and int(declared) > max_bytes:
                raise ImageFetchRefused(too_large)
            received = bytearray()
            async for chunk in response.aiter_bytes():
                received.extend(chunk)
                if len(received) > max_bytes:
                    raise ImageFetchRefused(too_large)
    return bytes(received)
