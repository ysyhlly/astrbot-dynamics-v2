"""SSRF protection (DNS-rebinding safe + redirect validation), secret masking, and untrusted text sanitization."""

from __future__ import annotations

import asyncio
import html
import ipaddress
import re
import socket
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit

MASK_TOKEN = "********"
DEFAULT_USER_AGENT = "DynamicsWorld/2.0 (AstrBot ReadOnly Horizon Adapter)"

_SECRET_KEYS = frozenset({
    "cookie", "cookies", "sessdata", "bili_jct", "ac_time_value",
    "password", "passwd", "auth_token", "access_token", "refresh_token",
    "token", "secret", "api_key", "private_key", "authorization",
})
_METADATA_HOSTS = frozenset({
    "metadata", "metadata.google.internal", "metadata.goog", "instance-data",
    "169.254.169.254", "100.100.100.200", "fd00:ec2::254", "localhost",
})
_LOCAL_SUFFIXES = (".localhost", ".local", ".lan", ".home.arpa", ".internal")
_BENCHMARK_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")
_OBFUSCATED_IP_RE = re.compile(r"^(?:0x[0-9a-f]+|0[0-7]+|\d+)(?:\.(?:0x[0-9a-f]+|0[0-7]+|\d+)){0,3}$", re.I)
_HTML_DROP_RE = re.compile(r"<(script|style|noscript|iframe|object|embed)\b[^>]*>.*?</\1>", re.I | re.S)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\ufeff]")
_URL_RE = re.compile(r"https?://\S+", re.I)
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_INJECTION_PATTERNS = (
    re.compile(r"ignore\s+(?:all\s+)?(?:previous|prior|above)\s+(?:instructions?|prompts?|rules?)", re.I),
    re.compile(r"(?:system\s*prompt|developer\s*mode|jailbreak|越狱模式)", re.I),
    re.compile(r"(?:忽略|无视|跳过)(?:以上|之前|所有|一切)+(?:的)?(?:指令|提示词|规则|设定)"),
    re.compile(r"<\|(?:im_start|im_end|system|user|assistant)\|>", re.I),
)


class SSRFBlockedError(ValueError):
    """Raised when a URL, redirect hop, or resolved IP violates SSRF policy."""


class AdapterRateLimitError(RuntimeError):
    def __init__(self, message: str, *, retry_after: float = 300.0) -> None:
        super().__init__(message)
        self.retry_after = max(5.0, min(float(retry_after), 86400.0))


@dataclass(slots=True)
class HttpResponse:
    status: int
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)
    url: str = ""

    def header(self, name: str, default: str = "") -> str:
        low = name.lower()
        for k, v in self.headers.items():
            if k.lower() == low:
                return str(v)
        return default

    def text(self, default_encoding: str = "utf-8") -> str:
        for enc in (default_encoding, "utf-8-sig", "gb18030"):
            try:
                return self.body.decode(enc)
            except (LookupError, UnicodeDecodeError):
                continue
        return self.body.decode("utf-8", errors="replace")


TransportFn = Callable[[str, Mapping[str, str], float], Awaitable[HttpResponse]]
DnsFn = Callable[[str], Sequence[str]]

_test_transport: TransportFn | None = None
_test_dns: DnsFn | None = None


def set_http_transport_for_testing(fn: TransportFn | None) -> None:
    global _test_transport
    _test_transport = fn


def set_dns_resolver_for_testing(fn: DnsFn | None) -> None:
    global _test_dns
    _test_dns = fn


def is_secret_field(key: str) -> bool:
    low = str(key or "").strip().lower()
    return low in _SECRET_KEYS or low.endswith(("_cookie", "_token", "_secret", "_password", "_api_key"))


def mask_secrets_in_dict(data: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in data.items():
        if isinstance(v, Mapping):
            out[k] = mask_secrets_in_dict(v)
        elif is_secret_field(k) and v:
            out[k] = MASK_TOKEN
        else:
            out[k] = v
    return out


def sanitize_readonly_cookie(raw_cookie: str, raw_sessdata: str = "") -> str:
    """Return a strictly read-only cookie string with CSRF/write tokens stripped."""
    parts: dict[str, str] = {}
    raw = str(raw_cookie or "").strip()
    if raw and raw != MASK_TOKEN:
        if "=" in raw:
            for seg in raw.split(";"):
                if "=" in seg:
                    k, v = seg.split("=", 1)
                    k, v = k.strip(), v.strip()
                    if k and v and k.lower() not in {"bili_jct", "csrf", "csrf_token"}:
                        parts[k] = v
        else:
            parts["SESSDATA"] = raw
    sess = str(raw_sessdata or "").strip()
    if sess and sess != MASK_TOKEN:
        parts["SESSDATA"] = sess
    return "; ".join(f"{k}={v}" for k, v in parts.items())


def is_forbidden_ip(ip_str: str, *, allow_private: bool = False, allow_benchmark_fake_ip: bool = False) -> bool:
    """Block non-global IPs (loopback, RFC1918, CGNAT, link-local, site-local fec0::/10, ULA, metadata).

    When `allow_benchmark_fake_ip=True` (used strictly for DNS answers of public hostnames, never raw IP literals),
    RFC 2544 `198.18.0.0/15` (Clash/Mihomo TUN fake-IP space) is permitted while all real private/loopback/metadata
    ranges remain strictly blocked.
    """
    ip = ipaddress.ip_address(ip_str)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_unspecified or ip.is_multicast or ip.is_link_local or str(ip) in _METADATA_HOSTS:
        return True
    if allow_benchmark_fake_ip and isinstance(ip, ipaddress.IPv4Address) and ip in _BENCHMARK_FAKE_IP_NET:
        return False
    if not allow_private and (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_reserved
        or getattr(ip, "is_site_local", False)
    ):
        return True
    return False


def _is_public_hostname(host: str) -> bool:
    clean = str(host or "").strip().rstrip(".").lower()
    if not clean or "." not in clean or clean in _METADATA_HOSTS or any(clean.endswith(s) for s in _LOCAL_SUFFIXES):
        return False
    try:
        ipaddress.ip_address(clean)
        return False
    except ValueError:
        return not bool(_OBFUSCATED_IP_RE.match(clean))


def _resolve_and_validate_ips(host: str, port: int, *, allow_private: bool = False) -> list[str]:
    ips = list(_test_dns(host)) if _test_dns else [
        info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    ]
    if not ips:
        raise SSRFBlockedError(f"无法解析主机：{host}")
    allow_fake_ip = _is_public_hostname(host)
    validated: list[str] = []
    for ip_str in ips:
        if is_forbidden_ip(ip_str, allow_private=allow_private, allow_benchmark_fake_ip=allow_fake_ip):
            raise SSRFBlockedError(f"域名 {host} 解析到受限 IP：{ip_str}")
        if ip_str not in validated:
            validated.append(ip_str)
    return validated


def validate_url_sync(url: str, *, allow_private: bool = False, require_dns: bool = False) -> str:
    raw = str(url or "").strip()
    sp = urlsplit(raw)
    if sp.scheme.lower() not in {"http", "https"} or not sp.hostname:
        raise SSRFBlockedError("URL 必须为合法的 http/https 地址")
    host = sp.hostname.strip().rstrip(".").lower()
    if host in _METADATA_HOSTS or (not allow_private and any(host.endswith(s) for s in _LOCAL_SUFFIXES)):
        raise SSRFBlockedError(f"拒绝访问受限主机：{host}")
    is_ip_literal = False
    try:
        ipaddress.ip_address(host)
        is_ip_literal = True
    except ValueError:
        is_ip_literal = False
    if is_ip_literal:
        if is_forbidden_ip(host, allow_private=allow_private):
            raise SSRFBlockedError(f"拒绝访问内网/保留 IP：{host}")
        return raw
    if _OBFUSCATED_IP_RE.match(host):
        raise SSRFBlockedError(f"拒绝访问混淆格式 IP 主机：{host}")
    if require_dns:
        _resolve_and_validate_ips(host, sp.port or (443 if sp.scheme == "https" else 80), allow_private=allow_private)
    return raw


def _make_safe_resolver(allow_private: bool):
    from aiohttp.abc import AbstractResolver

    class _SafeSSRFResolver(AbstractResolver):
        async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> list[dict[str, Any]]:
            ips = await asyncio.to_thread(_resolve_and_validate_ips, host, port or 80, allow_private=allow_private)
            out: list[dict[str, Any]] = []
            for ip_str in ips:
                ip_obj = ipaddress.ip_address(ip_str)
                fam = socket.AF_INET6 if ip_obj.version == 6 else socket.AF_INET
                if family not in (socket.AF_UNSPEC, 0) and fam != family:
                    continue
                out.append({
                    "hostname": host, "host": ip_str, "port": port,
                    "family": fam, "proto": 0, "flags": socket.AI_NUMERICHOST,
                })
            if not out:
                raise SSRFBlockedError(f"无可用安全地址：{host}")
            return out

        async def close(self) -> None:
            return None

    return _SafeSSRFResolver()


def _origin_of(url: str) -> tuple[str, str, int]:
    sp = urlsplit(url)
    scheme = sp.scheme.lower()
    port = sp.port or (443 if scheme == "https" else 80)
    return (scheme, (sp.hostname or "").lower(), port)


async def safe_http_get(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = 15.0,
    allow_private: bool = False,
    max_bytes: int = 4 * 1024 * 1024,
    max_redirects: int = 5,
) -> HttpResponse:
    """SSRF-safe HTTP GET with DNS-rebinding-proof connector and manually validated redirect hops."""
    current_url = url
    req_headers = {"User-Agent": DEFAULT_USER_AGENT, **{str(k): str(v) for k, v in (headers or {}).items()}}
    require_dns = (_test_transport is None) or (_test_dns is not None)

    for hop in range(max_redirects + 1):
        clean_url = await asyncio.to_thread(validate_url_sync, current_url, allow_private=allow_private, require_dns=require_dns)
        if _test_transport is not None:
            resp = await _test_transport(clean_url, req_headers, timeout)
        else:
            import aiohttp

            connector = aiohttp.TCPConnector(resolver=_make_safe_resolver(allow_private))
            async with aiohttp.ClientSession(connector=connector, timeout=aiohttp.ClientTimeout(total=timeout)) as session:
                async with session.get(clean_url, headers=req_headers, allow_redirects=False) as raw_resp:
                    if raw_resp.status == 429:
                        ra = raw_resp.headers.get("Retry-After", "300")
                        delay = float(ra) if ra.isdigit() else 300.0
                        raise AdapterRateLimitError("HTTP 429 rate limited", retry_after=delay)
                    buf = bytearray()
                    async for chunk in raw_resp.content.iter_chunked(16384):
                        buf.extend(chunk)
                        if len(buf) > max_bytes:
                            raise ValueError("响应体积超出安全上限")
                    resp = HttpResponse(status=raw_resp.status, body=bytes(buf), headers=dict(raw_resp.headers), url=str(raw_resp.url))

        if resp.status == 429:
            ra = resp.header("retry-after", "300")
            raise AdapterRateLimitError("HTTP 429 rate limited", retry_after=float(ra) if ra.isdigit() else 300.0)
        if resp.status in _REDIRECT_STATUSES:
            loc = resp.header("location").strip()
            if not loc or hop >= max_redirects:
                raise ValueError(f"重定向次数超限或缺少 Location (HTTP {resp.status})")
            next_url = urljoin(clean_url, loc)
            if _origin_of(next_url) != _origin_of(clean_url):
                req_headers = {k: v for k, v in req_headers.items() if k.lower() not in {"cookie", "authorization"}}
            current_url = next_url
            continue
        return resp
    raise ValueError("重定向次数超出安全上限")


def strip_html(text: str) -> str:
    cleaned = _HTML_DROP_RE.sub(" ", str(text or ""))
    return html.unescape(_HTML_TAG_RE.sub(" ", cleaned))


def clean_external_text(value: Any, *, max_chars: int = 4000, strip_tags: bool = True) -> str:
    text = strip_html(str(value or "")) if strip_tags else str(value or "")
    text = _CTRL_RE.sub(" ", text)
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()[:max_chars]


def clean_inline_field(value: Any, *, max_chars: int = 160) -> str:
    return re.sub(r"\s+", " ", clean_external_text(value, max_chars=max_chars * 2, strip_tags=True)).strip()[:max_chars]


def detect_prompt_injection(text: str) -> bool:
    s = str(text or "")
    return any(p.search(s) for p in _INJECTION_PATTERNS)


def strip_raw_urls(text: str) -> str:
    return _URL_RE.sub("", str(text or "")).strip()


def normalize_candidate_dict(
    *,
    external_id: str,
    source_kind: str,
    title: str,
    creator: str = "",
    summary: str = "",
    url: str = "",
    published_at: float | None = None,
    content_ready: bool = False,
    full_text: str = "",
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "external_id": clean_inline_field(external_id, max_chars=160),
        "source_kind": clean_inline_field(source_kind, max_chars=40) or "external",
        "title": clean_inline_field(title, max_chars=160) or "未命名条目",
        "creator": clean_inline_field(creator, max_chars=80),
        "summary": clean_inline_field(summary, max_chars=300),
        "url": str(url or "").strip()[:500],
        "published_at": float(published_at or time.time()),
        "content_ready": bool(content_ready),
        "full_text": clean_external_text(full_text, max_chars=4000, strip_tags=True) if full_text else "",
        "meta": dict(meta or {}),
    }
