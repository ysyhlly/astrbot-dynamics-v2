"""Natural segmented pacing delivery & style shaping backing the `chat.pacer` slot."""

from __future__ import annotations

import hashlib
import math
import re
import uuid

from ..defaults import (
    DEFAULT_BASE_THINKING_DELAY,
    DEFAULT_CHARS_PER_SECOND,
    DEFAULT_INTER_BURST_INTERVAL,
    DEFAULT_MAX_FRAGMENT_CHARS,
    DEFAULT_MAX_REPLY_FRAGMENTS,
    DEFAULT_MAX_TYPING_DELAY,
    DEFAULT_MIN_FRAGMENT_CHARS,
    DEFAULT_MIN_TYPING_DELAY,
)
from ..models import GroupChatMode, PacedPlan, PacedSegment

_ROBOTIC_SIGNOFFS = (
    re.compile(r"如果您?还有(?:其他|其它)?(?:任何)?问题[，,]?(?:请)?随时(?:问我|告诉我|找我|联系我)[。!！]?", re.I),
    re.compile(r"希望(?:这个|这些|我的)?(?:回答|解释|建议|内容|信息)?(?:能够|能|可以)?(?:帮到|帮助|对)(?:您|你)(?:有所帮助|有所启发|有用)?[。!！]?", re.I),
    re.compile(r"如果还有疑问[，,]?(?:欢迎|可以)继续提问[。!！]?", re.I),
    re.compile(r"祝(?:您|你)生活愉快[！!。]?", re.I),
    re.compile(r"作为(?:一个)?(?:AI|人工智能)(?:助手)?[，,]?", re.I),
    re.compile(r"随时乐意(?:为(?:您|你))?效劳[。!！]?", re.I),
    re.compile(r"很高兴能为(?:您|你)解答[。!！]?", re.I),
)
_PROTECTED_RE = re.compile(r"(```[\s\S]*?```|`[^`\n]+`|\$\$[\s\S]*?\$\$|\$[^$\n]+\$|https?://\S+)")
_STRUCTURE_LINE_RE = re.compile(r"(?m)^\s*(?:[-*+] |\d+[.)] |\|)")


def scale_delay(delay: float, factor: float = 1.0) -> float:
    clamped = max(0.5, min(2.5, float(factor)))
    return round(max(0.0, float(delay) * clamped), 3)


class StyleShaper:
    """Degrades overly formal AI assistant boilerplate into natural group chat prose."""

    def __init__(self, *, strip_markdown_in_banter: bool = True) -> None:
        self.strip_markdown_in_banter = strip_markdown_in_banter

    def clean_robotic_signoffs(self, text: str) -> str:
        parts = _PROTECTED_RE.split(text or "")
        for idx in range(0, len(parts), 2):
            for pat in _ROBOTIC_SIGNOFFS:
                parts[idx] = pat.sub("", parts[idx])
        return re.sub(r"[\s\n]+$", "", "".join(parts)).strip()

    def strip_markdown(self, text: str) -> str:
        saved: list[str] = []
        marker = f"\ue000CD{uuid.uuid4().hex}X{{}}\ue001"

        def _save(match: re.Match[str]) -> str:
            saved.append(match.group(0))
            return marker.format(len(saved) - 1)

        out = _PROTECTED_RE.sub(_save, text)
        out = re.sub(r"^#{1,6}\s+", "", out, flags=re.MULTILINE)
        out = re.sub(r"\*\*([^*]+)\*\*", r"\1", out)
        out = re.sub(r"(?<![\w*])\*(?!\s)([^*\n]*?\S)\*(?![\w*])", r"\1", out)
        out = re.sub(r"__([^_]+)__", r"\1", out)
        out = re.sub(r"(?<![A-Za-z0-9])_([^_\n]+)_(?![A-Za-z0-9])", r"\1", out)
        out = re.sub(r"~~([^~]+)~~", r"\1", out)
        out = re.sub(r"^>\s+", "", out, flags=re.MULTILINE)
        for i, block in enumerate(saved):
            out = out.replace(marker.format(i), block, 1)
        return out.strip()

    def adapt(self, text: str, mode: GroupChatMode) -> str:
        cleaned = self.clean_robotic_signoffs(text)
        if mode in {GroupChatMode.FAST_BANTER, GroupChatMode.CHILL_FADE} and self.strip_markdown_in_banter:
            cleaned = self.strip_markdown(cleaned)
        return cleaned.strip()


class BuiltinPacer:
    """Builtin `chat.pacer` slot provider: segments replies and computes human typing delays."""

    def __init__(
        self,
        *,
        style_shaper: StyleShaper | None = None,
        chars_per_second: float = DEFAULT_CHARS_PER_SECOND,
        base_thinking_delay: float = DEFAULT_BASE_THINKING_DELAY,
        min_typing_delay: float = DEFAULT_MIN_TYPING_DELAY,
        max_typing_delay: float = DEFAULT_MAX_TYPING_DELAY,
        inter_burst_interval: float = DEFAULT_INTER_BURST_INTERVAL,
        max_fragments: int = DEFAULT_MAX_REPLY_FRAGMENTS,
        max_fragment_chars: int = DEFAULT_MAX_FRAGMENT_CHARS,
    ) -> None:
        self.style_shaper = style_shaper or StyleShaper()
        self.chars_per_second = max(1.0, float(chars_per_second))
        self.base_thinking_delay = max(0.0, float(base_thinking_delay))
        self.min_typing_delay = max(0.0, float(min_typing_delay))
        self.max_typing_delay = max(self.min_typing_delay, float(max_typing_delay))
        self.inter_burst_interval = max(0.0, float(inter_burst_interval))
        self.default_max_fragments = max(1, min(10, int(max_fragments)))
        self.default_max_fragment_chars = max(30, min(600, int(max_fragment_chars)))

    def configure(
        self,
        *,
        chars_per_second: float | None = None,
        base_thinking_delay: float | None = None,
        inter_burst_interval: float | None = None,
        max_fragments: int | None = None,
        max_fragment_chars: int | None = None,
        strip_markdown_in_banter: bool | None = None,
    ) -> None:
        if chars_per_second is not None:
            self.chars_per_second = max(1.0, float(chars_per_second))
        if base_thinking_delay is not None:
            self.base_thinking_delay = max(0.0, float(base_thinking_delay))
        if inter_burst_interval is not None:
            self.inter_burst_interval = max(0.0, float(inter_burst_interval))
        if max_fragments is not None:
            self.default_max_fragments = max(1, min(10, int(max_fragments)))
        if max_fragment_chars is not None:
            self.default_max_fragment_chars = max(30, min(600, int(max_fragment_chars)))
        if strip_markdown_in_banter is not None:
            self.style_shaper.strip_markdown_in_banter = bool(strip_markdown_in_banter)

    @staticmethod
    def _preserve_structure(text: str) -> bool:
        return any(tok in text for tok in ("`", "$", "http://", "https://")) or _STRUCTURE_LINE_RE.search(text) is not None

    @staticmethod
    def _limit_fragments(parts: list[str], max_fragments: int) -> list[str]:
        cap = max(1, min(int(max_fragments), 10))
        if len(parts) <= cap:
            return list(parts)
        return [*parts[: cap - 1], "\n\n".join(parts[cap - 1 :])]

    def shape_and_fragment(
        self,
        text: str,
        mode: GroupChatMode,
        *,
        max_fragments: int = DEFAULT_MAX_REPLY_FRAGMENTS,
        min_fragment_chars: int = DEFAULT_MIN_FRAGMENT_CHARS,
        max_fragment_chars: int = DEFAULT_MAX_FRAGMENT_CHARS,
    ) -> list[str]:
        raw = (text or "").strip()
        if not raw:
            return []
        if self._preserve_structure(raw):
            return [self.style_shaper.clean_robotic_signoffs(raw) or raw]

        paragraphs = [p.strip() for p in re.split(r"\r?\n(?:[^\S\r\n]*\r?\n)+", raw) if p.strip()]
        if len(paragraphs) > 1:
            adapted_paras = [self.style_shaper.adapt(p, mode) for p in paragraphs]
            adapted_paras = [p for p in adapted_paras if p]
            return self._limit_fragments(adapted_paras, max_fragments)

        adapted = self.style_shaper.adapt(raw, mode)
        if not adapted:
            return []
        if mode == GroupChatMode.SERIOUS_INQUIRY and len(adapted) <= max_fragment_chars * 2:
            return [adapted]
        if len(adapted) < 35:
            return [adapted]

        cap = max(1, min(int(max_fragments), 10))
        target_chars = max(max_fragment_chars, math.ceil(len(adapted) / cap))
        chunks = self._split_preserving(adapted, r"[。？！?!]\s*|\n+")
        if len(chunks) <= 1:
            chunks = self._split_preserving(adapted, r"[；;，,]\s*")

        expanded: list[str] = []
        for chunk in chunks:
            while len(chunk) > target_chars:
                window = chunk[: target_chars + 1]
                pos = max(window.rfind(tok) for tok in (" ", "，", ",", "；", ";", "：", ":"))
                split_at = target_chars if pos < int(target_chars * 0.6) else pos + 1
                expanded.append(chunk[:split_at])
                chunk = chunk[split_at:]
            if chunk:
                expanded.append(chunk)

        fragments: list[str] = []
        curr = ""
        for part in expanded:
            if not curr:
                curr = part
            elif len(curr) + len(part) < min_fragment_chars or len(fragments) >= cap - 1:
                curr += part
            else:
                fragments.append(curr.strip())
                curr = part
        if curr.strip():
            fragments.append(curr.strip())
        return [f for f in self._limit_fragments(fragments, cap) if f]

    @staticmethod
    def _split_preserving(text: str, pattern: str) -> list[str]:
        chunks: list[str] = []
        start = 0
        for match in re.finditer(pattern, text):
            chunks.append(text[start : match.end()])
            start = match.end()
        if start < len(text):
            chunks.append(text[start:])
        return chunks

    def opening_delay(
        self,
        *,
        first_fragment: str,
        input_text: str,
        mode: GroupChatMode,
        mpm: float = 0.0,
        elapsed_gen_seconds: float = 0.0,
        delay_scale: float = 1.0,
        jitter_seed: str = "",
    ) -> float:
        read_time = min(2.4, len((input_text or "").strip()) / 45.0)
        typing_time = min(2.0, len((first_fragment or "").strip()) / max(10.0, min(self.chars_per_second, 24.0)))
        target = self.base_thinking_delay + read_time + typing_time
        if mode == GroupChatMode.FAST_BANTER or mpm >= 12.0:
            target *= 0.72
        elif 0.0 < mpm <= 2.5:
            target *= 1.12
        digest = hashlib.sha1(f"{jitter_seed}:{len(input_text)}:{len(first_fragment)}".encode()).digest()
        jitter = 0.88 + (digest[0] / 255.0) * 0.24
        bounded = max(self.min_typing_delay, min(self.max_typing_delay, target * jitter))
        # Subtract already-elapsed LLM generation latency so slow responses never double-sleep.
        remaining = max(0.0, scale_delay(bounded, delay_scale) - max(0.0, float(elapsed_gen_seconds)))
        return round(remaining, 3)

    def inter_burst_delay(
        self,
        *,
        fragment_text: str,
        mode: GroupChatMode,
        mpm: float = 0.0,
        delay_scale: float = 1.0,
        jitter_seed: str = "",
    ) -> float:
        clean = (fragment_text or "").strip()
        typing_time = len(clean) / max(8.0, min(self.chars_per_second, 22.0))
        base = max(0.5, self.inter_burst_interval * 0.65) + min(2.2, typing_time)
        if mpm >= 12.0 or mode == GroupChatMode.FAST_BANTER:
            base *= 0.82
        elif 0.0 < mpm <= 3.0:
            base *= 1.12
        digest = hashlib.sha1(f"{jitter_seed}:{clean[:40]}".encode()).digest()
        ratio = 0.85 + (digest[0] / 255.0) * 0.30
        bounded = max(0.4, min(max(3.6, self.inter_burst_interval * 2.5), base * ratio))
        return scale_delay(bounded, delay_scale)

    def __call__(
        self,
        *,
        text: str,
        mode: GroupChatMode = GroupChatMode.CHILL_FADE,
        input_text: str = "",
        mpm: float = 0.0,
        elapsed_gen_seconds: float = 0.0,
        delay_scale: float = 1.0,
        max_fragments: int | None = None,
        max_fragment_chars: int | None = None,
        jitter_seed: str = "",
    ) -> PacedPlan:
        frags_cap = self.default_max_fragments if max_fragments is None else max_fragments
        chars_cap = self.default_max_fragment_chars if max_fragment_chars is None else max_fragment_chars
        fragments = self.shape_and_fragment(text, mode, max_fragments=frags_cap, max_fragment_chars=chars_cap)
        segments: list[PacedSegment] = []
        total = 0.0
        for idx, frag in enumerate(fragments):
            if idx == 0:
                delay = self.opening_delay(
                    first_fragment=frag,
                    input_text=input_text,
                    mode=mode,
                    mpm=mpm,
                    elapsed_gen_seconds=elapsed_gen_seconds,
                    delay_scale=delay_scale,
                    jitter_seed=jitter_seed,
                )
            else:
                delay = self.inter_burst_delay(
                    fragment_text=frag,
                    mode=mode,
                    mpm=mpm,
                    delay_scale=delay_scale,
                    jitter_seed=f"{jitter_seed}:{idx}",
                )
            total += delay
            segments.append(PacedSegment(text=frag, delay_seconds=delay))
        return PacedPlan(segments=segments, mode=mode.value, total_delay_seconds=round(total, 3), backend="builtin")
