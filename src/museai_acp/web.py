"""受地址策略和下载上限约束的网页读取工具。"""
from __future__ import annotations

import ipaddress
import logging
import re
import socket
import ssl
import time
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit
from urllib.request import getproxies_environment, proxy_bypass_environment

import httpx

from .proxy import windows_system_proxy
from .tools import ToolResult, truncate_middle

log = logging.getLogger(__name__)
MAX_DOWNLOAD_BYTES = 5 * 1024 * 1024
_FAKE_IP_NETWORK = ipaddress.ip_network("198.18.0.0/15")
_LOCAL_HOST_SUFFIXES = (".localhost", ".local")


@dataclass(frozen=True, slots=True)
class UrlInfo:
    url: str
    host: str
    private: bool
    addresses: tuple[str, ...]
    via_proxy: bool = False
    fake_ip: bool = False
    proxy_detected: bool = False


def normalize_host(url: str) -> str | None:
    """提取并规范化主机名，与 inspect_url 的信任键保持一致。"""
    if not isinstance(url, str):
        return None
    try:
        host = httpx.URL(url).host.lower().rstrip(".")
    except (TypeError, ValueError, httpx.InvalidURL):
        return None
    return host or None


def _is_local_hostname(host: str) -> bool:
    return host == "localhost" or host.endswith(_LOCAL_HOST_SUFFIXES)


def _proxy_for_url(scheme: str, host: str, proxies: dict[str, str] | None = None) -> str | None:
    """返回该 URL 实际会走的环境代理地址；直连或绕过时返回 None。"""
    resolved_proxies = getproxies_environment() if proxies is None else proxies
    if not resolved_proxies or _is_local_hostname(host) or proxy_bypass_environment(host, resolved_proxies):
        return None
    proxy = (resolved_proxies.get(scheme.lower()) or resolved_proxies.get("all") or "").strip()
    if not proxy:
        return None
    if "://" not in proxy:
        proxy = f"http://{proxy}"
    return proxy


def _has_system_or_env_proxy(proxies: dict[str, str]) -> bool:
    if any(key != "no" and str(value).strip() for key, value in proxies.items()):
        return True
    return windows_system_proxy() is not None


def private_address_reason(info: UrlInfo) -> str:
    """生成带 fake-ip / 代理诊断提示的 SSRF 拒绝原因。"""
    if info.fake_ip:
        addrs = ", ".join(info.addresses) or "unknown"
        if info.proxy_detected:
            return (
                f"SSRF protection: DNS for {info.host} resolved to fake-ip range "
                f"({addrs} in 198.18.0.0/15) while a proxy is configured, so this direct "
                "request cannot verify the real target; ensure HTTP_PROXY/HTTPS_PROXY "
                "covers this host (not bypassed by NO_PROXY) or approve in ask mode"
            )
        return (
            f"SSRF protection: DNS for {info.host} resolved to benchmark/fake-ip range "
            f"({addrs} in 198.18.0.0/15), typically caused by a TUN/fake-ip proxy without "
            "HTTP_PROXY/HTTPS_PROXY; private/reserved addresses require explicit ask "
            "approval and are refused in auto mode"
        )
    return (
        "SSRF protection: private/loopback/link-local addresses require explicit ask "
        "approval for this host; auto mode refuses internal network access"
    )


def inspect_url(url: str) -> UrlInfo:
    """校验协议、主机和全部 DNS 地址，供审批层与执行层分别调用。"""
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError("web_fetch only permits http/https URLs")
    if not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise ValueError("URL requires a hostname and must not contain credentials")
    try:
        normalized = httpx.URL(url)
    except httpx.InvalidURL as exc:
        raise ValueError(f"invalid URL: {exc}") from exc
    host = normalized.host.lower().rstrip(".")
    if not host or "%" in host:
        raise ValueError("invalid URL hostname")
    port = parsed.port or (443 if scheme == "https" else 80)
    proxies = getproxies_environment()
    try:
        ip_literal = ipaddress.ip_address(host)
    except ValueError:
        ip_literal = None

    if ip_literal is not None:
        private = not ip_literal.is_global
        via_proxy = (not private) and bool(_proxy_for_url(scheme, host, proxies))
        return UrlInfo(str(normalized), host, private, (str(ip_literal),), via_proxy=via_proxy)

    if _is_local_hostname(host):
        try:
            records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            addresses = tuple(dict.fromkeys(record[4][0] for record in records))
        except OSError:
            addresses = ()
        return UrlInfo(str(normalized), host, True, addresses, via_proxy=False)

    if _proxy_for_url(scheme, host, proxies) is not None:
        # 经由 HTTP(S) 代理请求时由代理端解析目标域名，本地 DNS（如 Clash fake-ip）不代表真实目标。
        return UrlInfo(str(normalized), host, False, (), via_proxy=True)

    records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = tuple(dict.fromkeys(record[4][0] for record in records))
    if not addresses:
        raise ValueError(f"no addresses resolved for {host}")
    ip_objs = [ipaddress.ip_address(address) for address in addresses]
    fake_ip = bool(ip_objs) and all(
        isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _FAKE_IP_NETWORK
        for ip_obj in ip_objs
    )
    # A DNS name that resolves only into the RFC 2544 benchmark range is a TUN/fake-ip
    # proxy artefact, not an internal service: the proxy forwards to the real public
    # target. IP literals in that range are still treated as private above.
    private = not fake_ip and any(not ip_obj.is_global for ip_obj in ip_objs)
    proxy_detected = _has_system_or_env_proxy(proxies) if fake_ip else False
    return UrlInfo(
        str(normalized),
        host,
        private,
        addresses,
        via_proxy=False,
        fake_ip=fake_ip,
        proxy_detected=proxy_detected,
    )


class _ReadableHTML(HTMLParser):
    """提取标题、段落及链接，丢弃脚本与样式。"""

    _blocks = frozenset({"title", "p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "section", "article"})

    def __init__(self, url: str):
        super().__init__(convert_charrefs=True)
        self.url = url
        self.parts: list[str] = []
        self.hidden: list[str] = []
        self.links: list[str | None] = []

    def handle_starttag(self, tag: str, attrs):
        if tag in {"script", "style"}:
            self.hidden.append(tag)
        if self.hidden:
            return
        if tag in self._blocks:
            self.parts.append("\n")
        if tag == "a":
            href = dict(attrs).get("href")
            self.links.append(urljoin(self.url, href) if href else None)

    def handle_endtag(self, tag: str):
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
            return
        if tag == "a" and self.links:
            href = self.links.pop()
            if href:
                self.parts.append(f" ({href})")
        if tag in self._blocks:
            self.parts.append("\n")

    def handle_data(self, data: str):
        if not self.hidden:
            self.parts.append(re.sub(r"\s+", " ", data))

    def text(self) -> str:
        lines = [line.strip() for line in "".join(self.parts).splitlines()]
        return "\n".join(line for line in lines if line)


class _PinnedTLSContext(ssl.SSLContext):
    """CONNECT 代理同样使用原主机的 SNI 与证书校验名。"""

    def __new__(cls, hostname: str, address: str):
        del hostname, address
        return super().__new__(cls, ssl.PROTOCOL_TLS_CLIENT)

    def __init__(self, hostname: str, address: str):
        self.hostname = hostname
        self.address = address
        self.load_default_certs()

    def wrap_socket(self, *args, server_hostname=None, **kwargs):
        if server_hostname == self.address:
            server_hostname = self.hostname
        return super().wrap_socket(*args, server_hostname=server_hostname, **kwargs)


def _client(info: UrlInfo, remaining: float) -> httpx.Client:
    """保留环境代理；错误的 NO_PROXY 不影响抓取，也不修改进程环境。"""
    kwargs: dict[str, object] = {"timeout": min(30.0, remaining), "follow_redirects": False}
    proxies = getproxies_environment()
    if info.via_proxy:
        proxy = _proxy_for_url(urlsplit(info.url).scheme, info.host, proxies)
        if not proxy:
            raise ValueError(f"missing proxy URL for {info.host}")
        try:
            return httpx.Client(trust_env=False, proxy=proxy, **kwargs)
        except (ValueError, httpx.InvalidURL, ImportError) as exc:
            raise ValueError(f"invalid proxy configuration: {exc}") from exc

    if info.addresses:
        address = next((a for a in info.addresses if ":" not in a), info.addresses[0])
        kwargs["verify"] = _PinnedTLSContext(info.host, address)
    if (
        proxy_bypass_environment(info.host, proxies)
        or _is_local_hostname(info.host)
        or (info.addresses and all(ipaddress.ip_address(a).is_loopback for a in info.addresses))
    ):
        return httpx.Client(trust_env=False, **kwargs)
    try:
        return httpx.Client(**kwargs)
    except (ValueError, httpx.InvalidURL, ImportError) as exc:
        # urllib 的绕过匹配不会将 [::1] 当成带无效端口的 URL。
        proxy = None
        if not proxy_bypass_environment(info.host, proxies):
            proxy = proxies.get(urlsplit(info.url).scheme) or proxies.get("all")
        log.warning("Invalid HTTP proxy environment (%s); preserving explicit proxy", type(exc).__name__)
        try:
            return httpx.Client(trust_env=False, proxy=proxy, **kwargs)
        except (ValueError, httpx.InvalidURL, ImportError):
            return httpx.Client(trust_env=False, **kwargs)


def web_fetch(url: str, max_chars: int = 20000, *, allow_private: bool = False) -> ToolResult:
    """GET 网页；私网只能由审批层在 ask 模式明确授权。"""
    if not isinstance(url, str):
        return ToolResult(False, "url must be a string")
    try:
        limit = max(1, min(int(20000 if max_chars is None else max_chars), 200000))
        original = inspect_url(url)
        info = original
        deadline = time.monotonic() + 30
        for _ in range(6):
            if info.private and (not allow_private or info.host != original.host):
                return ToolResult(False, private_address_reason(info))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return ToolResult(False, "web_fetch timed out after 30s")
            if info.via_proxy:
                request_url: str | httpx.URL = info.url
                request_kwargs: dict[str, object] = {}
            else:
                if not info.addresses:
                    return ToolResult(False, f"web_fetch failed: no addresses resolved for {info.host}")
                # 固定已检查地址，避免 httpx 再次解析主机引入 DNS rebinding。
                address = next((a for a in info.addresses if ":" not in a), info.addresses[0])
                parsed = urlsplit(info.url)
                host_header = f"[{info.host}]" if ":" in info.host else info.host
                if parsed.port is not None:
                    host_header += f":{parsed.port}"
                request_url = httpx.URL(info.url).copy_with(host=address)
                request_kwargs = {
                    "headers": {"Host": host_header},
                    "extensions": {"sni_hostname": info.host},
                }
            with (_client(info, remaining) as client,
                  client.stream("GET", request_url, **request_kwargs) as response):
                if response.is_redirect and response.headers.get("location"):
                    info = inspect_url(urljoin(info.url, response.headers["location"]))
                    continue
                response.raise_for_status()
                declared = response.headers.get("content-length", "")
                if declared.isdigit() and int(declared) > MAX_DOWNLOAD_BYTES:
                    return ToolResult(False, "web_fetch download exceeds 5 MiB limit")
                body = bytearray()
                for chunk in response.iter_bytes(chunk_size=65536):
                    if time.monotonic() >= deadline:
                        return ToolResult(False, "web_fetch timed out after 30s")
                    if len(body) + len(chunk) > MAX_DOWNLOAD_BYTES:
                        return ToolResult(False, "web_fetch download exceeds 5 MiB limit")
                    body.extend(chunk)
                content_type = response.headers.get("content-type", "application/octet-stream")
                media_type = content_type.split(";", 1)[0].strip().lower()
                meta = {"url": info.url, "content_type": content_type, "size": len(body), "truncated": False}
                textual = (media_type.startswith("text/") or media_type in {"application/json", "application/xml", "application/javascript", "application/xhtml+xml"}
                           or media_type.endswith(("+json", "+xml")))
                if not textual:
                    return ToolResult(True, f"[{media_type}: {len(body)} bytes]", meta=meta)
                encoding = response.encoding or "utf-8"
                try:
                    text = body.decode(encoding, errors="replace")
                except LookupError:
                    text = body.decode("utf-8", errors="replace")
                if media_type in {"text/html", "application/xhtml+xml"}:
                    parser = _ReadableHTML(info.url)
                    parser.feed(text)
                    parser.close()
                    text = parser.text()
                meta["truncated"] = len(text) > limit
                return ToolResult(True, truncate_middle(text, limit), meta=meta)
        return ToolResult(False, "web_fetch exceeded redirect limit (5)")
    except (TypeError, ValueError, OSError, httpx.HTTPError, httpx.InvalidURL) as exc:
        return ToolResult(False, f"web_fetch failed: {exc}")
