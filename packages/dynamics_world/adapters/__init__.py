"""Built-in Horizons source adapters registered on SDK v2 `world.horizon_source` slot."""

from __future__ import annotations

from typing import Any

from .bilibili import BilibiliHorizonAdapter, parse_bilibili_video_ref, sign_wbi_params
from .clippings import ClippingsHorizonAdapter, extract_article_from_html
from .ebook import EbookHorizonAdapter, parse_local_ebook
from .rss import RSSHorizonAdapter
from .ssrf import (
    MASK_TOKEN,
    AdapterRateLimitError,
    HttpResponse,
    SSRFBlockedError,
    clean_external_text,
    clean_inline_field,
    detect_prompt_injection,
    is_forbidden_ip,
    mask_secrets_in_dict,
    normalize_candidate_dict,
    sanitize_readonly_cookie,
    set_dns_resolver_for_testing,
    set_http_transport_for_testing,
    strip_raw_urls,
    validate_url_sync,
)
from .video_media import VideoMediaHorizonAdapter, filter_danmaku, parse_danmaku_xml, select_watch_mode


def create_builtin_adapters() -> list[Any]:
    """Instantiate all 5 built-in Horizons adapters."""
    return [
        RSSHorizonAdapter(),
        BilibiliHorizonAdapter(),
        EbookHorizonAdapter(),
        ClippingsHorizonAdapter(),
        VideoMediaHorizonAdapter(),
    ]


__all__ = [
    "MASK_TOKEN",
    "AdapterRateLimitError",
    "BilibiliHorizonAdapter",
    "ClippingsHorizonAdapter",
    "EbookHorizonAdapter",
    "HttpResponse",
    "RSSHorizonAdapter",
    "SSRFBlockedError",
    "VideoMediaHorizonAdapter",
    "clean_external_text",
    "clean_inline_field",
    "create_builtin_adapters",
    "detect_prompt_injection",
    "extract_article_from_html",
    "filter_danmaku",
    "is_forbidden_ip",
    "mask_secrets_in_dict",
    "normalize_candidate_dict",
    "parse_bilibili_video_ref",
    "parse_danmaku_xml",
    "parse_local_ebook",
    "sanitize_readonly_cookie",
    "select_watch_mode",
    "set_dns_resolver_for_testing",
    "set_http_transport_for_testing",
    "sign_wbi_params",
    "strip_raw_urls",
    "validate_url_sync",
]
