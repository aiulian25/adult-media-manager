"""F29: artwork comes only from public addresses, within a size cap, as an image.

The resolver and transport are stand-ins, so no private endpoint is ever touched.
Two real local servers (HTTP, and HTTPS with a throwaway certificate) show that
connecting to the checked address keeps the hostname for Host and TLS.
"""

import asyncio
import http.server
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import httpx

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-image-test-"))
os.environ.setdefault("AMM_NATIVE", "1")
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

from app import main  # noqa: E402
from app.core import image_fetcher  # noqa: E402
from app.core.image_fetcher import ImageFetchRefused, fetch_image, is_public_address  # noqa: E402
from tests.settled_client import SettledClient  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
PUBLIC = "93.184.216.34"
LIMIT = 1024
CHUNK = 256


def fetch(url, handler=None, addresses=(PUBLIC,), allowed=frozenset(), max_bytes=LIMIT, transport=None):
    async def resolve(_host, _port):
        return list(addresses)
    transport = transport or httpx.MockTransport(handler or (lambda request: httpx.Response(200)))
    with mock.patch.object(image_fetcher, "_resolve", resolve):
        return asyncio.run(fetch_image(url, max_bytes=max_bytes, timeout_seconds=5,
                                       allowed_hosts=allowed, transport=transport))


def image(request):
    return httpx.Response(200, headers={"content-type": "image/png"}, content=PNG)


class AddressTest(unittest.TestCase):
    def test_non_public_addresses(self):
        for address in ("127.0.0.1", "10.1.2.3", "172.16.0.5", "192.168.1.10", "169.254.169.254",
                        "100.64.0.1", "0.0.0.0", "224.0.0.1", "::1", "fe80::1", "fc00::1",
                        "::ffff:127.0.0.1", "::ffff:192.168.1.1", "fe80::1%eth0"):
            with self.subTest(address=address):
                self.assertFalse(is_public_address(address))

    def test_public_addresses(self):
        # A public IPv4 address written as IPv6 is judged by the IPv4 address.
        for address in (PUBLIC, "8.8.8.8", "2606:2800:220:1:248:1893:25c8:1946", "::ffff:8.8.8.8"):
            with self.subTest(address=address):
                self.assertTrue(is_public_address(address))


class DestinationTest(unittest.TestCase):
    def setUp(self):
        self.requests = []

    def handler(self, request):
        self.requests.append(request)
        return image(request)

    def assert_refused(self, reason, url="https://cdn.example/p.png", **options):
        with self.assertRaises(ImageFetchRefused) as refused:
            fetch(url, self.handler, **options)
        self.assertEqual(str(refused.exception), reason)
        self.assertEqual(self.requests, [], "refused before any connection")

    def test_private_answers_are_refused_before_connecting(self):
        for addresses in (["127.0.0.1"], ["10.0.0.7"], ["::1"], ["::ffff:10.0.0.7"], ["169.254.169.254"]):
            with self.subTest(addresses=addresses):
                self.assert_refused(image_fetcher.REASON_LOCAL, addresses=addresses)

    def test_one_private_answer_among_public_ones_is_enough_to_refuse(self):
        self.assert_refused(image_fetcher.REASON_LOCAL, addresses=[PUBLIC, "192.168.0.2"])

    def test_a_literal_private_address_is_refused_with_the_real_resolver(self):
        with self.assertRaises(ImageFetchRefused):
            asyncio.run(fetch_image("http://127.0.0.1:9/p.png", max_bytes=LIMIT, timeout_seconds=1,
                                    transport=httpx.MockTransport(self.handler)))
        self.assertEqual(self.requests, [])

    def test_an_operator_allowed_host_may_be_local(self):
        data = fetch("http://images.lan/p.png", self.handler, addresses=["192.168.1.5"],
                     allowed=frozenset({"images.lan"}))
        self.assertEqual(data, PNG)

    def test_the_checked_address_is_the_one_connected_to(self):
        fetch("https://cdn.example:8443/art/p.png?size=big", self.handler, addresses=[PUBLIC])
        request = self.requests[0]
        self.assertEqual(request.url.host, PUBLIC)
        self.assertEqual(request.url.port, 8443)
        self.assertEqual(request.url.raw_path, b"/art/p.png?size=big")
        self.assertEqual(request.headers["host"], "cdn.example:8443")
        self.assertEqual(request.extensions["sni_hostname"], "cdn.example")

    def test_an_ipv6_address_is_bracketed(self):
        fetch("https://cdn.example/p.png", self.handler, addresses=["2606:2800:220:1::1"])
        self.assertEqual(self.requests[0].url.host, "2606:2800:220:1::1")

    def test_an_unconnectable_address_falls_through_to_the_next(self):
        # A host that answers IPv6 first, on a network without IPv6 (Docker's default).
        unreachable = "2606:2800:220:1::1"

        def handler(request):
            self.requests.append(request)
            if request.url.host == unreachable:
                raise httpx.ConnectError("Network is unreachable", request=request)
            return image(request)
        self.assertEqual(fetch("https://cdn.example/p.png", handler, addresses=[unreachable, PUBLIC]), PNG)
        self.assertEqual([request.url.host for request in self.requests], [unreachable, PUBLIC])

    def test_no_reachable_address_is_unreachable(self):
        def handler(request):
            raise httpx.ConnectError("Network is unreachable", request=request)
        with self.assertRaises(ImageFetchRefused) as refused:
            fetch("https://cdn.example/p.png", handler, addresses=["2606:2800:220:1::1", PUBLIC])
        self.assertEqual(str(refused.exception), image_fetcher.REASON_UNREACHABLE)

    def test_the_resolver_keeps_the_system_order(self):
        answers = [(socket.AF_INET, None, None, "", (PUBLIC, 443)),
                   (socket.AF_INET6, None, None, "", ("2606:2800:220:1::1", 443, 0, 0)),
                   (socket.AF_INET, None, None, "", (PUBLIC, 443))]

        async def getaddrinfo(*_arguments, **_options):
            return answers

        async def resolve():
            with mock.patch.object(asyncio.get_running_loop(), "getaddrinfo", getaddrinfo):
                return await image_fetcher._resolve("cdn.example", 443)
        self.assertEqual(asyncio.run(resolve()), [PUBLIC, "2606:2800:220:1::1"])

    def test_malformed_urls(self):
        for url in ("ftp://cdn.example/p.png", "https://user:secret@cdn.example/p.png", "https:///p.png",
                    "https://cdn.example:99999/p.png", "", "javascript:alert(1)"):
            with self.subTest(url=url):
                self.assert_refused(image_fetcher.REASON_BAD_URL, url=url)

    def test_an_unknown_host(self):
        async def fail(_host, _port):
            raise ImageFetchRefused(image_fetcher.REASON_UNRESOLVED)
        with mock.patch.object(image_fetcher, "_resolve", fail), self.assertRaises(ImageFetchRefused):
            asyncio.run(fetch_image("https://nowhere.invalid/p.png", max_bytes=LIMIT, timeout_seconds=1))


class ResponseTest(unittest.TestCase):
    def refused(self, handler):
        with self.assertRaises(ImageFetchRefused) as refused:
            fetch("https://cdn.example/p.png", handler)
        return str(refused.exception)

    def test_a_valid_image(self):
        self.assertEqual(fetch("https://cdn.example/p.png", image), PNG)

    def test_a_redirect_is_not_followed(self):
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(302, headers={"location": "http://127.0.0.1/"})
        self.assertEqual(self.refused(handler), image_fetcher.REASON_STATUS)
        self.assertEqual(len(seen), 1)

    def test_a_declared_oversize_body_is_refused_unread(self):
        pulled = []

        async def body():
            for _ in range(100):
                pulled.append(1)
                yield b"x" * CHUNK

        def handler(request):
            return httpx.Response(200, headers={"content-type": "image/png",
                                                "content-length": str(100 * CHUNK)}, content=body())
        self.assertIn("larger than", self.refused(handler))
        self.assertEqual(pulled, [])

    def test_an_undeclared_oversize_body_stops_at_the_cap(self):
        pulled = []

        async def body():
            yield PNG
            for _ in range(1000):
                pulled.append(1)
                yield b"x" * CHUNK

        def handler(request):
            return httpx.Response(200, headers={"content-type": "image/png"}, content=body())
        self.assertIn("larger than", self.refused(handler))
        self.assertLess(len(pulled), 10, "reading stopped at the cap, not at the end")

    def test_something_that_is_not_an_image(self):
        for headers, content in (({"content-type": "text/html"}, PNG),
                                 ({"content-type": "image/jpeg"}, b"<html>not an image</html>"),
                                 ({"content-type": "image/png"}, b"")):
            with self.subTest(headers=headers, content=content[:10]):
                handler = lambda request, h=headers, c=content: httpx.Response(200, headers=h, content=c)
                self.assertEqual(self.refused(handler), image_fetcher.REASON_NOT_IMAGE)

    def test_a_slow_or_broken_server(self):
        def handler(request):
            raise httpx.ReadTimeout("slow", request=request)
        self.assertEqual(self.refused(handler), image_fetcher.REASON_UNREACHABLE)

    def test_cancellation_is_not_swallowed(self):
        async def body():
            yield PNG
            await asyncio.sleep(30)
            yield b"never"

        async def run():
            async def resolve(_host, _port):
                return [PUBLIC]
            transport = httpx.MockTransport(
                lambda request: httpx.Response(200, headers={"content-type": "image/png"}, content=body()))
            with mock.patch.object(image_fetcher, "_resolve", resolve):
                task = asyncio.create_task(fetch_image("https://cdn.example/p.png", max_bytes=LIMIT,
                                                       timeout_seconds=60, transport=transport))
                await asyncio.sleep(0.1)
                task.cancel()
                await task
        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(run())


class Handler(http.server.BaseHTTPRequestHandler):
    seen_hosts: list = []

    def do_GET(self):
        Handler.seen_hosts.append(self.headers["Host"])
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(PNG)))
        self.end_headers()
        self.wfile.write(PNG)

    def log_message(self, *arguments):
        pass


class RealSocketTest(unittest.TestCase):
    def serve(self, wrap=None):
        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        if wrap:
            server.socket = wrap(server.socket)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def test_plain_http_keeps_the_host_header(self):
        port = self.serve()
        Handler.seen_hosts.clear()
        data = asyncio.run(fetch_image(f"http://localhost:{port}/p.png", max_bytes=LIMIT, timeout_seconds=5,
                                       allowed_hosts=frozenset({"localhost"})))
        self.assertEqual(data, PNG)
        self.assertEqual(Handler.seen_hosts, [f"localhost:{port}"])

    def test_https_verifies_the_hostname_while_connecting_to_the_address(self):
        if not shutil.which("openssl"):
            self.skipTest("needs openssl")
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        certificate, key = directory / "cert.pem", directory / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
                        "-keyout", str(key), "-out", str(certificate)], check=True, capture_output=True)
        server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_context.load_cert_chain(certificate, key)
        port = self.serve(lambda sock: server_context.wrap_socket(sock, server_side=True))
        trusting = ssl.create_default_context(cafile=str(certificate))

        data = asyncio.run(fetch_image(f"https://localhost:{port}/p.png", max_bytes=LIMIT, timeout_seconds=5,
                                       allowed_hosts=frozenset({"localhost"}),
                                       transport=httpx.AsyncHTTPTransport(verify=trusting)))
        self.assertEqual(data, PNG, "the certificate for localhost verified on a connection to 127.0.0.1")

        async def wrong_name(_host, _port):
            return ["127.0.0.1"]
        with mock.patch.object(image_fetcher, "_resolve", wrong_name), self.assertRaises(ImageFetchRefused):
            asyncio.run(fetch_image(f"https://elsewhere.test:{port}/p.png", max_bytes=LIMIT, timeout_seconds=5,
                                    allowed_hosts=frozenset({"elsewhere.test"}),
                                    transport=httpx.AsyncHTTPTransport(verify=trusting)))


class PosterTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_existing_artwork_is_untouched_when_a_fetch_is_refused(self):
        poster = self.root / "scene-poster.jpg"
        poster.write_bytes(b"the user's own art")
        self.assertIn("local or private network",
                      asyncio.run(main._download_poster("http://127.0.0.1:9/p.png", poster)))
        self.assertEqual(poster.read_bytes(), b"the user's own art")

    def test_a_manual_save_says_why_the_poster_was_skipped(self):
        video = self.root / "scene.mp4"
        video.write_bytes(b"video")
        poster = self.root / "scene-poster.jpg"
        poster.write_bytes(b"the user's own art")
        response = SettledClient(main.app).post("/api/save-manual-metadata", json={
            "file_path": str(video), "title": "T", "embed_mode": "nfo_only",
            "poster_url": "http://169.254.169.254/latest/meta-data/"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("local or private network", response.json()["poster_note"])
        self.assertTrue((self.root / "scene.nfo").exists(), "the save itself went ahead")
        self.assertEqual(poster.read_bytes(), b"the user's own art")


if __name__ == "__main__":
    unittest.main()
