"""Proxy support for the upstream connection.

Why this exists
---------------
``curl_cffi`` does not read the Windows system proxy (the registry
``ProxyEnable``/``ProxyServer`` values). ``muse-cli`` therefore connects directly,
which works on an open network but times out on any host that needs a proxy to
reach meta.com infrastructure -- the common case behind a corporate proxy or a
local VPN client. The symptom is confusing: ``muse.ai`` login *succeeds* (because
``Invoke-WebRequest`` and browsers do honour the system proxy) while the gateway
WebSocket times out, which looks like a server fault rather than a routing one.

What this does
--------------
Resolves a proxy URL from, in order:

1. ``MUSEAI_PROXY`` / ``HTTPS_PROXY`` / ``ALL_PROXY`` (and the lowercase forms);
2. the Windows system proxy from the registry, unless ``MUSEAI_NO_PROXY`` is set.

Then patches ``curl_cffi.requests.get/post`` and
``curl_cffi.requests.WebSocket.connect`` so every call muse-cli makes carries it.
Patching at that layer is deliberate: muse-cli builds its own ``Gateway`` and its
own WebSocket inside ``Gateway.__init__``, so there is no parameter to pass
through, and forking the library to add one would defeat the point of depending
on it.

Everything here is a no-op when no proxy is configured.
"""

from __future__ import annotations

import logging
import os
import sys

log = logging.getLogger(__name__)

ENV_VARS = ("MUSEAI_PROXY", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")
BYPASS_VARS = ("MUSEAI_NO_PROXY", "NO_PROXY", "no_proxy")


def windows_system_proxy() -> str | None:
    """Read the per-user Windows proxy, if one is enabled.

    Returns a URL like ``http://127.0.0.1:7896``. Only the current user's hive is
    read; nothing is written.
    """
    if sys.platform != "win32":
        return None
    try:
        import winreg
    except ImportError:  # pragma: no cover - non-Windows
        return None

    key_path = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            if not enabled:
                return None
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
    except OSError:
        return None

    if not server:
        return None
    server = str(server).strip()
    # The value can be a single "host:port" or a per-scheme list
    # ("http=host:port;https=host:port"). curl_cffi takes a URL, so normalise.
    if "=" in server:
        parts = dict(
            item.split("=", 1) for item in server.split(";") if "=" in item
        )
        server = (parts.get("https") or parts.get("http") or "").strip()
        if not server:
            return None
    if "://" not in server:
        server = f"http://{server}"
    return server


def resolve_proxy() -> str | None:
    """The proxy URL to use, or None for a direct connection."""
    for name in BYPASS_VARS:
        value = os.environ.get(name, "").strip()
        # Any non-empty value that includes '*' or 'muse.ai' means "do not proxy".
        if value and ("*" in value or "muse.ai" in value):
            log.info("proxy bypassed by %s=%s", name, value)
            return None

    for name in ENV_VARS:
        value = os.environ.get(name, "").strip()
        if value:
            if "://" not in value:
                value = f"http://{value}"
            log.info("using proxy from %s: %s", name, _redact(value))
            return value

    system = windows_system_proxy()
    if system:
        log.info("using the Windows system proxy: %s", _redact(system))
        return system
    return None


def _redact(url: str) -> str:
    """Hide any credentials embedded in a proxy URL before logging it."""
    if "@" not in url:
        return url
    scheme, _, rest = url.partition("://")
    _, _, host = rest.rpartition("@")
    return f"{scheme}://***@{host}"


def curl_opt_proxy():
    """``CurlOpt.PROXY``, resolved lazily so importing this module stays cheap."""
    from curl_cffi import CurlOpt

    return CurlOpt.PROXY


def install(proxy: str | None = None) -> str | None:
    """Patch curl_cffi to route through ``proxy``. Returns the URL actually used.

    Safe to call more than once: the patch is applied once and records the proxy
    it was applied with.
    """
    resolved = proxy if proxy is not None else resolve_proxy()
    if not resolved:
        return None
    if getattr(install, "_installed_for", None) == resolved:
        return resolved

    try:
        from curl_cffi import requests as curl_requests
    except ImportError:  # pragma: no cover - dependency of muse-cli
        log.warning("curl_cffi is not importable; proxy settings ignored")
        return None

    proxies = {"http": resolved, "https": resolved}

    for func_name in ("get", "post", "put", "delete", "head", "patch", "request"):
        original = getattr(curl_requests, func_name, None)
        if original is None or getattr(original, "_museai_proxy_patched", False):
            continue

        def make_wrapper(fn):
            def wrapper(*args, **kwargs):
                # An explicit proxies= argument always wins over our default.
                kwargs.setdefault("proxies", proxies)
                return fn(*args, **kwargs)

            wrapper._museai_proxy_patched = True  # type: ignore[attr-defined]
            wrapper.__name__ = getattr(fn, "__name__", "wrapper")
            wrapper.__doc__ = getattr(fn, "__doc__", None)
            return wrapper

        setattr(curl_requests, func_name, make_wrapper(original))

    # The WebSocket needs special handling. curl_cffi's WebSocket.connect()
    # advertises a `proxies=` kwarg but *ignores* it: with a deliberately dead
    # proxy it still burns the full timeout instead of failing fast, which is how
    # this was diagnosed. Setting the proxy through curl_options reaches libcurl
    # directly and works. Verified against the real gateway: direct = timeout,
    # via curl_options = connect in 0.6s and the Noise handshake completes.
    websocket_cls = getattr(curl_requests, "WebSocket", None)
    if websocket_cls is not None:
        original_connect = getattr(websocket_cls, "connect", None)
        if original_connect is not None and not getattr(
            original_connect, "_museai_proxy_patched", False
        ):

            def make_connect(fn):
                def connect(self, *args, **kwargs):
                    options = dict(kwargs.get("curl_options") or {})
                    options.setdefault(curl_opt_proxy(), resolved)
                    kwargs["curl_options"] = options
                    return fn(self, *args, **kwargs)

                connect._museai_proxy_patched = True  # type: ignore[attr-defined]
                connect.__name__ = getattr(fn, "__name__", "connect")
                connect.__doc__ = getattr(fn, "__doc__", None)
                return connect

            websocket_cls.connect = make_connect(original_connect)

    install._installed_for = resolved  # type: ignore[attr-defined]
    log.info("upstream proxy installed: %s", _redact(resolved))
    return resolved
