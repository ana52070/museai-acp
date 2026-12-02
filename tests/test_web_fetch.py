"""网页抓取的实际 HTTP、内容提取和地址边界测试。"""
from __future__ import annotations

import contextlib
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from museai_acp.web import MAX_DOWNLOAD_BYTES, inspect_url, web_fetch


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/html":
            data = b'<html><title>Title</title><style>hidden-style</style><h1>Heading</h1><p>Hello <a href="/dest">link</a></p><script>hidden-script</script></html>'
            kind = "text/html; charset=utf-8"
        elif self.path in {"/large", "/large-stream"}:
            data = b"x" * (MAX_DOWNLOAD_BYTES + 1)
            kind = "text/plain"
        elif self.path == "/binary":
            data, kind = b"\x00\x01\x02", "application/octet-stream"
        elif self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.2/private")
            self.end_headers()
            return
        else:
            data, kind = b"plain text\nsecond line", "text/plain"
        self.send_response(200)
        self.send_header("Content-Type", kind)
        if self.path != "/large-stream":
            self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(data)

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=httpd.serve_forever, daemon=True)
    worker.start()
    yield f"http://localhost:{httpd.server_port}"
    httpd.shutdown()
    httpd.server_close()
    worker.join()


@pytest.mark.parametrize("url", [
    "file:///etc/passwd", "ftp://example.com/a", "http://",
    "http://user:pass@example.com", "http://example.com:999999",
])
def test_invalid_url_is_rejected(url):
    result = web_fetch(url)
    assert not result.ok


def test_inspect_resolves_all_addresses(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 80)),
    ])
    info = inspect_url("https://example.com/a")
    assert info.host == "example.com" and info.private
    assert set(info.addresses) == {"93.184.216.34", "10.0.0.1"}


def test_private_address_requires_approval(server):
    result = web_fetch(server)
    assert not result.ok and "SSRF" in result.output


def test_html_preserves_structure_links_and_proxy_environment(server, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1,[::1]")
    result = web_fetch(server + "/html", allow_private=True)
    assert result.ok, result.output
    assert "Title" in result.output and "Heading" in result.output
    assert f"link ({server}/dest)" in result.output
    assert "hidden-style" not in result.output and "hidden-script" not in result.output
    assert "[::1]" in __import__("os").environ["NO_PROXY"]


def test_text_binary_and_character_limit(server):
    plain = web_fetch(server, allow_private=True)
    assert plain.ok and plain.output == "plain text\nsecond line"
    binary = web_fetch(server + "/binary", allow_private=True)
    assert binary.ok and "application/octet-stream" in binary.output and "3 bytes" in binary.output
    limited = web_fetch(server, max_chars=10, allow_private=True)
    assert limited.ok and limited.meta["truncated"]
    assert "elided" in limited.output
    unlimited = web_fetch(server, max_chars=None, allow_private=True)
    assert unlimited.ok and unlimited.output == "plain text\nsecond line"


@pytest.mark.parametrize("path", ["/large", "/large-stream"])
def test_download_limit(server, path):
    result = web_fetch(server + path, allow_private=True)
    assert not result.ok and "5 MiB" in result.output


def test_redirect_does_not_inherit_private_host_approval(server):
    result = web_fetch(server + "/redirect", allow_private=True)
    assert not result.ok and "SSRF" in result.output


def test_invalid_no_proxy_preserves_explicit_environment_proxy(monkeypatch):
    import httpx

    import museai_acp.web as module
    real_client = httpx.Client
    calls = []
    def factory(**kwargs):
        calls.append(kwargs)
        if "trust_env" not in kwargs:
            raise httpx.InvalidURL("Invalid port: ':1]'")
        return real_client(**kwargs)
    monkeypatch.setattr(httpx, "Client", factory)
    monkeypatch.setattr(module, "getproxies_environment", lambda: {
        "http": "http://proxy.example:8080", "no": "[::1]",
    })
    info = module.UrlInfo("http://example.com/a", "example.com", False, ("93.184.216.34",))
    with module._client(info, 30):
        pass
    assert calls[-1]["proxy"] == "http://proxy.example:8080"
    assert calls[-1]["trust_env"] is False


def test_no_proxy_matches_original_host_before_dns_pinning(monkeypatch):
    import museai_acp.web as module
    monkeypatch.setattr(module, "getproxies_environment", lambda: {
        "http": "http://proxy.example:8080", "no": "example.com,[::1]",
    })
    info = module.UrlInfo("http://example.com/a", "example.com", False, ("93.184.216.34",))
    with module._client(info, 30) as client:
        assert client.trust_env is False


def test_pinned_https_keeps_hostname_verification_through_connect_proxy(monkeypatch):
    import ssl

    import museai_acp.web as module
    observed = []
    def wrap_socket(self, *args, server_hostname=None, **kwargs):
        observed.append(server_hostname)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", wrap_socket)
    context = module._PinnedTLSContext("example.com", "93.184.216.34")
    context.wrap_socket(object(), server_hostname="93.184.216.34")
    assert observed == ["example.com"]
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED


def test_request_uses_checked_ip_and_original_host(monkeypatch):
    import httpx

    import museai_acp.web as module
    requests = []
    dns_calls = []

    def resolve(*args, **kwargs):
        dns_calls.append(args)
        # 第二次解析若发生就会得到内网地址，实际请求必须复用首次地址。
        address = "93.184.216.34" if len(dns_calls) == 1 else "127.0.0.1"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))]

    def respond(request):
        requests.append(request)
        return httpx.Response(200, headers={"content-type": "text/plain"}, text="safe")

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(module, "_client", lambda *args: httpx.Client(
        transport=httpx.MockTransport(respond), trust_env=False))
    result = web_fetch("https://example.com/page")
    assert result.ok and result.output == "safe"
    assert len(dns_calls) == 1
    assert requests[0].url.host == "93.184.216.34"
    assert requests[0].headers["host"] == "example.com"
    assert requests[0].extensions["sni_hostname"] == "example.com"
