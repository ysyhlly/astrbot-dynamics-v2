"""Text tokenization, CJK bigrams, rerank excerpts, signal filters, and lazy vector cosine math."""

from __future__ import annotations

import array
import json
import math
import re
from collections.abc import Sequence
from typing import Any

from ..defaults import DEFAULT_STOPWORDS

_TOKEN_RE = re.compile(r"[a-zA-Z0-9_]+|[\u4e00-\u9fff]+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_URL_RE = re.compile(r"https?://\S+")
_MEDIA_PLACEHOLDER_RE = re.compile(
    r"\[(?:图片|表情|动画表情|语音|视频|文件|转发|回复|合并转发|戳一戳|"
    r"Image|Sticker|Emoji|Audio|Voice|Video|File|"
    r"At:[^\]]*|Face:[^\]]*|Reply:[^\]]*|Forward:[^\]]*)\]",
    re.IGNORECASE,
)
_MEANINGFUL_CHAR_RE = re.compile(r"[A-Za-z0-9\u4e00-\u9fff]")
_TRIVIAL_FILLER_RE = re.compile(
    r"^(?:哈+|呵+|嘿+|嘻+|呜+|啊+|哦+|噢+|嗯+|额+|呃+|诶+|唉+|哇+|呀+|哟+|嘛+|啦+|咯+|"
    r"h+|ha+|he+|hh+|233+|666+|www+|lol+|lmao+|xd+|ok+|okk+|k+|"
    r"嗯嗯+|好好+|行行+|对对+|是的+|好的+|收到+|谢谢+|感谢+|"
    r"早安|晚安|早|晚|拜拜|再见|加油|确实|可以|行|好|是|对|不|没|有|"
    r"牛|强|赞|顶|草|典|绷|急|寄|赢|麻|乐|润|溜|\+1|[0-9]{1,2})$",
    re.IGNORECASE,
)
_QUALIFIERS_RE = re.compile(
    r"不|没|未|否|以前|后来|现在|曾经|更正|补充|改为|取消|引用|转述|承诺|答应|"
    r"\b(?:not|never|no|before|after|now|correction|instead|cancelled|quoted|promised)\b",
    re.IGNORECASE,
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?；;])\s*")
_ASCII_ALNUM_RE = re.compile(r"[A-Za-z0-9]")

_JIEBA_MOD: Any = None
_JIEBA_CHECKED = False


def _lazy_jieba() -> Any:
    global _JIEBA_MOD, _JIEBA_CHECKED
    if not _JIEBA_CHECKED:
        _JIEBA_CHECKED = True
        try:
            import jieba  # type: ignore[import-not-found]

            _JIEBA_MOD = jieba
        except ImportError:
            _JIEBA_MOD = None
    return _JIEBA_MOD


def with_cjk_bigrams(tokens: list[str], text: str) -> list[str]:
    """Append CJK character bigrams so proper nouns and short queries match reliably in FTS5."""
    merged = list(tokens)
    for match in _CJK_RUN_RE.finditer(str(text or "")):
        run = match.group(0)
        if len(run) == 1:
            merged.append(run)
        else:
            merged.extend(run[i : i + 2] for i in range(len(run) - 1))
    return list(dict.fromkeys(merged))


def tokenize(text: str, *, tokenizer: str = "builtin", remove_stopwords: bool = True) -> list[str]:
    """Tokenize text with zero-jieba default (2G RAM safe) and optional lazy jieba."""
    cleaned = _URL_RE.sub(" ", str(text or "")).strip()
    if not cleaned:
        return []
    raw_tokens: list[str] = []
    if tokenizer == "jieba":
        jb = _lazy_jieba()
        if jb is not None:
            raw_tokens = [t.strip().casefold() for t in jb.cut(cleaned) if t.strip()]
    if not raw_tokens:
        for match in _TOKEN_RE.findall(cleaned.casefold()):
            if _CJK_RUN_RE.fullmatch(match):
                raw_tokens.append(match)
                if len(match) <= 4:
                    raw_tokens.extend(list(match))
            elif len(match) >= 2:
                raw_tokens.append(match)
    out: list[str] = []
    for tok in raw_tokens:
        if not tok or all(not c.isalnum() for c in tok):
            continue
        if remove_stopwords and tok in DEFAULT_STOPWORDS:
            continue
        out.append(tok)
    return with_cjk_bigrams(out, cleaned)


def index_text(text: str, *, tokenizer: str = "builtin") -> str:
    """Build space-delimited FTS5 indexed content."""
    return " ".join(tokenize(text, tokenizer=tokenizer, remove_stopwords=True))


def build_fts_query(query: str, *, tokenizer: str = "builtin", max_terms: int = 24) -> str:
    """Build a safe FTS5 OR query string from user query text."""
    tokens = tokenize(query, tokenizer=tokenizer, remove_stopwords=True)[:max_terms]
    if not tokens:
        return ""
    return " OR ".join(f'"{t.replace(chr(34), chr(34) * 2)}"' for t in tokens)


def scoring_excerpt(query: str, content: str, *, target_chars: int = 400) -> str:
    """Build a bounded qualifier-preserving excerpt for rerank scoring."""
    text = str(content or "").strip()
    if len(text) <= target_chars:
        return text
    terms = set(tokenize(query, remove_stopwords=True))
    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(text) if s.strip()]
    if len(sentences) <= 1:
        return text[: max(1, target_chars - 1)].rstrip() + "…"
    scored: list[tuple[int, int, int, str]] = []
    for idx, sent in enumerate(sentences):
        low = sent.casefold()
        hit = sum(1 for t in terms if t in low) if terms else 0
        qual = 1 if _QUALIFIERS_RE.search(sent) else 0
        scored.append((hit, qual, -idx, sent))
    chosen: set[int] = set()
    used = 0
    for _hit, _qual, neg_idx, sent in sorted(scored, reverse=True):
        idx = -neg_idx
        extra = len(sent) + (1 if chosen else 0)
        if used + extra > target_chars:
            if not chosen:
                return sent[: max(1, target_chars - 1)].rstrip() + "…"
            continue
        chosen.add(idx)
        used += extra
    if not chosen:
        return text[: max(1, target_chars - 1)].rstrip() + "…"
    joined = " ".join(sentences[i] for i in sorted(chosen))
    return joined if len(joined) <= target_chars else joined[: max(1, target_chars - 1)].rstrip() + "…"


def has_substantive_signal(turns: Sequence[Any]) -> bool:
    """Return False for pure filler/laughter/placeholder batches to save LLM calls."""
    if not turns:
        return False
    speakers: set[str] = set()
    chars = 0
    for item in turns:
        raw = item.get("text", "") if isinstance(item, dict) else getattr(item, "text", "")
        uid = item.get("sender_id", "") if isinstance(item, dict) else getattr(item, "sender_id", "")
        stripped = _MEDIA_PLACEHOLDER_RE.sub("", str(raw or "")).strip()
        if not stripped:
            continue
        meaningful = "".join(_MEANINGFUL_CHAR_RE.findall(stripped))
        if not meaningful:
            continue
        if _TRIVIAL_FILLER_RE.fullmatch(stripped) or _TRIVIAL_FILLER_RE.fullmatch(meaningful):
            continue
        if len(meaningful) >= 2:
            return True
        chars += len(meaningful)
        if uid:
            speakers.add(str(uid))
        if len(speakers) >= 2 and chars >= 2:
            return True
    return False


def parse_json_object(raw: str) -> dict[str, Any]:
    """Strip <think> blocks and markdown code fences, then parse a JSON object."""
    cleaned = re.sub(r"<think>.*?</think>", "", str(raw or ""), flags=re.IGNORECASE | re.DOTALL).strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE).strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start != -1 and end > start:
        cleaned = cleaned[start : end + 1]
    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("Expected JSON object from LLM output.")
    return data


def jargon_matches(term: str, query: str) -> bool:
    """Case-insensitive term match with ASCII word-boundary protection."""
    clean_term = str(term or "").strip()
    if not clean_term or not query:
        return False
    is_ascii = all(ord(ch) < 128 for ch in clean_term)
    if is_ascii and len(clean_term) < 2:
        return False
    t_cf, q_cf = clean_term.casefold(), query.casefold()
    prefix = r"(?<![A-Za-z0-9])" if _ASCII_ALNUM_RE.match(t_cf[0]) else ""
    suffix = r"(?![A-Za-z0-9])" if _ASCII_ALNUM_RE.match(t_cf[-1]) else ""
    if prefix or suffix:
        return re.search(prefix + re.escape(t_cf) + suffix, q_cf) is not None
    return t_cf in q_cf


def cosine_similarities(query_vec: Sequence[float], blobs: Sequence[bytes]) -> list[float]:
    """Compute cosine similarities between query_vec and float32 BLOBs (lazy-imports numpy)."""
    if not query_vec or not blobs:
        return []
    dim = len(query_vec)
    try:
        import numpy as np  # type: ignore[import-not-found]

        q = np.asarray(query_vec, dtype=np.float32)
        q_norm = float(np.linalg.norm(q))
        if q_norm <= 1e-12:
            return [0.0] * len(blobs)
        scores: list[float] = []
        for blob in blobs:
            vec = np.frombuffer(blob, dtype=np.float32)
            if vec.shape[0] != dim:
                scores.append(0.0)
                continue
            v_norm = float(np.linalg.norm(vec))
            scores.append(float(np.dot(q, vec) / (q_norm * v_norm)) if v_norm > 1e-12 else 0.0)
        return scores
    except ImportError:
        pass

    q_list = [float(x) for x in query_vec]
    q_norm = math.sqrt(sum(x * x for x in q_list))
    if q_norm <= 1e-12:
        return [0.0] * len(blobs)
    out: list[float] = []
    for blob in blobs:
        arr = array.array("f")
        arr.frombytes(blob)
        if len(arr) != dim:
            out.append(0.0)
            continue
        v_norm = math.sqrt(sum(v * v for v in arr))
        if v_norm <= 1e-12:
            out.append(0.0)
            continue
        dot = sum(a * b for a, b in zip(q_list, arr, strict=False))
        out.append(dot / (q_norm * v_norm))
    return out
