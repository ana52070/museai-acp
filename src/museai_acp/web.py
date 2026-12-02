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

from .tools import ToolResult, truncate_middle

log = logging.getLogger(__name__)
MAX_DOWNLOAD_BYTES = 5 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class UrlInfo:
    url: str
    host: str
    private: bool
    addresses: tuple[str, ...]


def normalize_host(url: str) -> str | None:
    """提取并规范化主机名，与 inspect_url 的信任键保持一致。"""
    if not isinstance(url, str):
        return None
    try:
        host = httpx.URL(url).host.lower().rstrip(".")
    except (TypeError, ValueError, httpx.InvalidURL):
        return None
    return host or None


def inspect_url(url: str) -> UrlInfo:
    """校验协议、主机和全部 DNS 地址，供审批层与执行层分别调用。"""
    parsed = urlsplit(url)
    if parsed.scheme.lower() not in {"http", "https"}:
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
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    try:
        addresses = (str(ipaddress.ip_address(host)),)
    except ValueError:
        records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        addresses = tuple(dict.fromkeys(record[4][0] for record in records))
    if not addresses:
        raise ValueError(f"no addresses resolved for {host}")
    private = any(not ipaddress.ip_address(address).is_global for address in addresses)
    return UrlInfo(str(normalized), host, private, addresses)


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
    address = next((a for a in info.addresses if ":" not in a), info.addresses[0])
    kwargs = {"timeout": min(30.0, remaining), "follow_redirects": False,
              "verify": _PinnedTLSContext(info.host, address)}
    proxies = getproxies_environment()
    if (proxy_bypass_environment(info.host, proxies) or info.host == "localhost"
            or all(ipaddress.ip_address(a).is_loopback for a in info.addresses)):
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
                return ToolResult(False, "SSRF protection: private/loopback/link-local addresses require explicit ask approval for this host; auto mode refuses internal network access")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return ToolResult(False, "web_fetch timed out after 30s")
            # 固定已检查地址，避免 httpx 再次解析主机引入 DNS rebinding。
            address = next((a for a in info.addresses if ":" not in a), info.addresses[0])
            endpoint = httpx.URL(info.url).copy_with(host=address)
            parsed = urlsplit(info.url)
            host_header = f"[{info.host}]" if ":" in info.host else info.host
            if parsed.port is not None:
                host_header += f":{parsed.port}"
            with (_client(info, remaining) as client,
                  client.stream("GET", endpoint, headers={"Host": host_header},
                                extensions={"sni_hostname": info.host}) as response):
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
