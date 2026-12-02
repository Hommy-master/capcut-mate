"""出网 URL 安全校验，用于阻止 SSRF。

规则：
- 只允许 http/https；
- 目标主机解析出的 **所有** 地址都必须是公网地址
  （拒绝回环、私网、链路本地/云元数据、保留、组播等）；
- 通过 SafeHTTPAdapter 发请求时，requests 跟随重定向的每一跳都会重新校验。

DNS 解析失败默认视为不安全；下载器里已有完整的网络重试链路时，可以传
``require_resolvable=False``，把解析失败交给实际 HTTP 请求处理（此时仍会
拦截 IP 字面量和能解析出的非公网地址）。
"""
from __future__ import annotations

import ipaddress
import socket
from typing import Tuple
from urllib.parse import unquote, urlparse

from requests.adapters import HTTPAdapter


class UnsafeUrlError(ValueError):
    """URL 协议不受支持，或目标地址不是公网地址。"""


def _parse_http_url(url: str) -> Tuple[str, str, int]:
    if not isinstance(url, str) or not url.strip():
        raise UnsafeUrlError("empty url")

    try:
        parsed = urlparse(url.strip())
    except ValueError as exc:
        raise UnsafeUrlError(f"invalid url: {exc}") from exc
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise UnsafeUrlError(f"unsupported scheme: {parsed.scheme or '(none)'}")

    host = parsed.hostname
    if not host:
        raise UnsafeUrlError("missing host")

    try:
        port = parsed.port
    except ValueError as exc:
        raise UnsafeUrlError(f"invalid port: {exc}") from exc
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, host.rstrip("."), port


def _as_public_ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """把字符串转成 IP；IPv4-mapped IPv6 按其 IPv4 地址判断。"""
    ip = ipaddress.ip_address(value.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip


def _ensure_public_ip(value: str) -> None:
    try:
        ip = _as_public_ip(value)
    except ValueError as exc:
        raise UnsafeUrlError(f"invalid address {value!r}") from exc
    if not ip.is_global:
        raise UnsafeUrlError(f"non-public address: {value}")


def _resolve_and_check(host: str, port: int) -> None:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise UnsafeUrlError(f"cannot resolve host {host!r}: {exc}") from exc

    addresses = {info[4][0] for info in infos if info and info[4]}
    if not addresses:
        raise UnsafeUrlError(f"cannot resolve host {host!r}")
    # 任一解析结果非公网即拒绝：防止一个域名同时返回公网/私网地址来绕过。
    for address in addresses:
        _ensure_public_ip(address)


def validate_public_http_url(url: str, *, require_resolvable: bool = True) -> None:
    """校验 URL 只指向公网 http(s) 地址。

    Raises:
        UnsafeUrlError: 协议不支持、缺少主机、端口非法，或目标不是公网地址。
    """
    _, host, port = _parse_http_url(url)
    # 兼容 IPv6 zone id 的百分号编码，例如 fe80::1%25eth0
    ip_candidate = unquote(host)

    try:
        ipaddress.ip_address(ip_candidate.split("%", 1)[0])
    except ValueError:
        # 域名：先解析再校验。解析失败时按 require_resolvable 决定是否放行。
        try:
            _resolve_and_check(host, port)
        except UnsafeUrlError:
            if require_resolvable:
                raise
        return

    # IP 字面量（含 IPv6）：直接校验，不触发 DNS。
    _ensure_public_ip(ip_candidate)


class SafeHTTPAdapter(HTTPAdapter):
    """在真正发送请求（包括每一次重定向）前校验目标 URL。"""

    def send(self, request, **kwargs):
        validate_public_http_url(request.url)
        return super().send(request, **kwargs)
