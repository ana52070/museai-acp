"""Tests for proxy resolution and the curl_cffi patches.

The important property is not "a proxy is found" but "once installed, every call
muse-cli makes actually carries it". curl_cffi's ``WebSocket.connect`` advertises a
``proxies`` kwarg and silently ignores it, which is what made the gateway time out
while login succeeded - so the WebSocket patch is pinned here specifically.
"""

from __future__ import annotations

import sys

import pytest

from museai_acp import proxy

# --------------------------------------------------------------------------- #
# resolution
# --------------------------------------------------------------------------- #


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """Start each test with no proxy environment at all."""
    for name in (*proxy.ENV_VARS, *proxy.BYPASS_VARS):
        monkeypatch.delenv(name, raising=False)
    # Never let the Windows system proxy leak into a test that asserts "None".
    monkeypatch.setattr(proxy, "windows_system_proxy", lambda: None)
    # Forget any patch installed by a previous test.
    monkeypatch.setattr(proxy.install, "_installed_for", None, raising=False)


def test_no_proxy_configured_returns_none() -> None:
    assert proxy.resolve_proxy() is None


@pytest.mark.parametrize("var", ["MUSEAI_PROXY", "HTTPS_PROXY", "https_proxy", "ALL_PROXY"])
def test_env_var_is_honoured(monkeypatch, var: str) -> None:
    monkeypatch.setenv(var, "http://127.0.0.1:8080")
    assert proxy.resolve_proxy() == "http://127.0.0.1:8080"


def test_bare_host_port_gets_a_scheme(monkeypatch) -> None:
    """`host:port` is what people paste; curl needs a URL."""
    monkeypatch.setenv("MUSEAI_PROXY", "127.0.0.1:8080")
    assert proxy.resolve_proxy() == "http://127.0.0.1:8080"


def test_museai_proxy_wins_over_https_proxy(monkeypatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://other:1")
    monkeypatch.setenv("MUSEAI_PROXY", "http://mine:2")
    assert proxy.resolve_proxy() == "http://mine:2"


@pytest.mark.parametrize("bypass", ["*", "muse.ai,example.test", "*.muse.ai"])
def test_bypass_variables_disable_proxying(monkeypatch, bypass: str) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8080")
    monkeypatch.setenv("MUSEAI_NO_PROXY", bypass)
    assert proxy.resolve_proxy() is None


def test_system_proxy_is_used_when_no_env_is_set(monkeypatch) -> None:
    monkeypatch.setattr(proxy, "windows_system_proxy", lambda: "http://127.0.0.1:7896")
    assert proxy.resolve_proxy() == "http://127.0.0.1:7896"


def test_install_without_a_proxy_is_a_noop() -> None:
    assert proxy.install() is None


# --------------------------------------------------------------------------- #
# credential redaction in logs
# --------------------------------------------------------------------------- #


def test_redact_hides_proxy_credentials() -> None:
    assert proxy._redact("http://user:secret@proxy:8080") == "http://***@proxy:8080"


def test_redact_leaves_a_plain_url_alone() -> None:
    assert proxy._redact("http://127.0.0.1:8080") == "http://127.0.0.1:8080"


# --------------------------------------------------------------------------- #
# the patches themselves
# --------------------------------------------------------------------------- #


def test_install_patches_http_calls(monkeypatch) -> None:
    from curl_cffi import requests as curl_requests

    seen: dict[str, object] = {}

    def fake_get(url, **kwargs):
        seen.update(kwargs)
        return "ok"

    monkeypatch.setattr(curl_requests, "get", fake_get, raising=False)
    monkeypatch.setattr(proxy.install, "_installed_for", None, raising=False)

    assert proxy.install("http://127.0.0.1:8080") == "http://127.0.0.1:8080"
    assert curl_requests.get("https://example.test") == "ok"
    assert seen["proxies"] == {
        "http": "http://127.0.0.1:8080",
        "https": "http://127.0.0.1:8080",
    }


def test_explicit_proxies_argument_wins(monkeypatch) -> None:
    """A caller that passes its own proxy must not be overridden."""
    from curl_cffi import requests as curl_requests

    seen: dict[str, object] = {}

    def fake_post(url, **kwargs):
        seen.update(kwargs)
        return "ok"

    monkeypatch.setattr(curl_requests, "post", fake_post, raising=False)
    monkeypatch.setattr(proxy.install, "_installed_for", None, raising=False)
    proxy.install("http://ours:1")

    curl_requests.post("https://example.test", proxies={"https": "http://theirs:2"})
    assert seen["proxies"] == {"https": "http://theirs:2"}


def test_install_patches_the_websocket_through_curl_options(monkeypatch) -> None:
    """The WebSocket must get CURLOPT_PROXY, not a `proxies=` kwarg.

    curl_cffi's WebSocket.connect accepts `proxies` but ignores it - proven by
    pointing it at a dead proxy and still seeing a full-length timeout. The only
    thing that reaches libcurl is curl_options, so that is what gets asserted.
    """
    from curl_cffi import CurlOpt
    from curl_cffi import requests as curl_requests

    captured: dict[str, object] = {}

    class FakeWebSocket:
        def connect(self, url, **kwargs):
            captured.clear()
            captured.update(kwargs)
            return self

    monkeypatch.setattr(curl_requests, "WebSocket", FakeWebSocket, raising=False)
    monkeypatch.setattr(proxy.install, "_installed_for", None, raising=False)
    proxy.install("http://127.0.0.1:8080")

    ws = curl_requests.WebSocket()
    ws.connect("wss://example.test", impersonate="chrome")

    options = captured.get("curl_options")
    assert isinstance(options, dict)
    assert options[CurlOpt.PROXY] == "http://127.0.0.1:8080"
    assert "proxies" not in captured, "proxies= is ignored by curl_cffi"


def test_websocket_patch_keeps_existing_curl_options(monkeypatch) -> None:
    from curl_cffi import CurlOpt
    from curl_cffi import requests as curl_requests

    captured: dict[str, object] = {}

    class FakeWebSocket:
        def connect(self, url, **kwargs):
            captured.clear()
            captured.update(kwargs)
            return self

    monkeypatch.setattr(curl_requests, "WebSocket", FakeWebSocket, raising=False)
    monkeypatch.setattr(proxy.install, "_installed_for", None, raising=False)
    proxy.install("http://127.0.0.1:8080")

    ws = curl_requests.WebSocket()
    ws.connect("wss://example.test", curl_options={CurlOpt.TIMEOUT_MS: 5000})

    options = captured["curl_options"]
    assert options[CurlOpt.TIMEOUT_MS] == 5000, "caller's options must survive"
    assert options[CurlOpt.PROXY] == "http://127.0.0.1:8080"


def test_install_is_idempotent(monkeypatch) -> None:
    from curl_cffi import requests as curl_requests

    calls: list[str] = []

    def fake_get(url, **kwargs):
        calls.append(url)
        return "ok"

    monkeypatch.setattr(curl_requests, "get", fake_get, raising=False)
    monkeypatch.setattr(proxy.install, "_installed_for", None, raising=False)

    proxy.install("http://127.0.0.1:8080")
    first = curl_requests.get
    proxy.install("http://127.0.0.1:8080")
    second = curl_requests.get

    assert first is second, "a second install with the same proxy must not re-wrap"


# --------------------------------------------------------------------------- #
# Windows registry parsing
# --------------------------------------------------------------------------- #


@pytest.mark.skipif(sys.platform != "win32", reason="registry is Windows-only")
def test_windows_system_proxy_returns_a_url_or_none() -> None:
    value = proxy.windows_system_proxy()
    assert value is None or value.startswith(("http://", "https://"))


def test_windows_system_proxy_is_none_off_windows() -> None:
    if sys.platform == "win32":
        pytest.skip("only meaningful off Windows")
    assert proxy.windows_system_proxy() is None
