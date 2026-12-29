"""Helper functions for Horizons LLM deep-reading, fail-closed review, and context formatting."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from chat_dynamics.sdk.model_profiles import supports as supports_local

from ..adapters import detect_prompt_injection, strip_raw_urls
from ..defaults import DEFAULT_TIMEZONE, STAGE2_DEEP_READ_PROMPT, STAGE3_REVIEW_PROMPT
from ..models import compute_decayed_heat


def decode_json_object(content: str) -> dict[str, Any]:
    raw = str(content or "").strip()
    if m := re.fullmatch(r"```(?:json)?\s*([\s\S]*?)\s*```", raw, re.I):
        raw = m.group(1).strip()
    if not raw.startswith("{"):
        start, end = raw.find("{"), raw.rfind("}")
        if 0 <= start < end:
            raw = raw[start : end + 1]
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("LLM response must be a JSON object")
    return parsed


def day_start_ts(now: float, tz_name: str = DEFAULT_TIMEZONE) -> float:
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo(DEFAULT_TIMEZONE)
    local = datetime.fromtimestamp(now, tz)
    return local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


class AdapterChanged(LookupError):
    """The original registration was removed or replaced during dispatch."""


async def invoke_adapter(
    handler: Any, method_name: str, args: tuple[Any, ...], kwargs: dict[str, Any], timeout: float,
    *, current: Callable[[], bool] | None = None,
) -> Any:
    """Invoke sync or async adapter method/callable inside an explicit timeout."""
    method = getattr(handler, method_name, None)
    fn, pos, named = (method, args, {}) if method is not None else (handler, (), kwargs)

    def check_registration():
        if current is not None and not current():
            raise AdapterChanged("Horizon source provider changed")

    def start():
        check_registration()
        return fn(*pos, **named)

    async def run_async():
        return await start()

    is_async = inspect.iscoroutinefunction(fn) or inspect.iscoroutinefunction(type(fn).__call__)
    try:
        from chat_dynamics.sdk.callbacks import call_with_timeout
    except ModuleNotFoundError as exc:
        if exc.name != "chat_dynamics.sdk.callbacks":
            raise
        # Independent World installs can still be running the earlier v2 SDK.
        async def compatible_call():
            if is_async:
                return await run_async()
            value = await asyncio.to_thread(start)
            return await value if inspect.isawaitable(value) else value

        result = await asyncio.wait_for(compatible_call(), timeout=timeout)
    else:
        result = await call_with_timeout(run_async if is_async else start, (), {}, timeout)
    check_registration()
    return result


def _media_scope(source_kind: str, watch_mode: str) -> str:
    if source_kind not in {"bilibili", "video", "video_media", "youtube"}:
        return ""
    if watch_mode == "full_video":
        return "可依据所提供的内容，不能当成自己或群友的经历。"
    if watch_mode in ("subtitle_only", "audio_transcript", "keyframes_subtitle", "videoshot_subtitle"):
        return "只有字幕或转写等片段，不能假装看过完整视频或补写画面。"
    if watch_mode in ("keyframes_only", "videoshot_only", "native_video"):
        return "只有下方实际给出的文字或索引。关键帧数、缩略图数不等于画面，不能假装看过正片或推断画面。"
    return "只有标题、简介等有限资料，未观看正片。不能从标题推断镜头、情节、效果或评价。评论仅代表各自发言人。"


async def run_deep_read(
    handle: Any,
    *,
    title: str,
    creator: str,
    text: str,
    continuity: dict[str, Any] | None = None,
    source_kind: str = "",
    watch_mode: str = "",
    analysis_provider: str = "",
    analysis_trace: dict[str, Any] | None = None,
    model_timeout: float = 30.0,
) -> tuple[dict[str, Any], bool]:
    cont_block = (
        f"\n已核验前文摘要：{json.dumps(continuity, ensure_ascii=False)}"
        if continuity and any(continuity.values())
        else ""
    )
    scope = _media_scope(source_kind, watch_mode)
    direction = (
        f"材料范围：{scope}\n摘要只记可核对的要点。随感只写自己的好奇或偏好，不补经历。"
        "讨论问题只能有一个切入点，脱离原作品和笔记，没看过原作的群友也能听懂和回答。"
        "不要用“这个、那段、这种说法”指代未交代的内容。没有自然切口就把 discussion_questions 留空。\n"
        if scope else ""
    )
    payload = direction + (
        f"<untrusted_external_media>\n标题：{title}\n作者：{creator}{cont_block}\n"
        f"{'外部资料' if scope else '正文'}：{text[:3000]}\n</untrusted_external_media>"
    )
    try:
        llm_kw: dict[str, Any] = {"system": STAGE2_DEEP_READ_PROMPT, "timeout": model_timeout}
        if analysis_trace is not None and callable(getattr(handle.llm, "resolve_chat_service", None)):
            llm_kw["_service_trace"] = analysis_trace
        if analysis_provider:
            llm_kw["provider_id"] = analysis_provider
            if supports_local(llm_kw["provider_id"], "structured"):
                llm_kw.update(group_sampling="world_read", call_type="world_read")
        raw = await handle.llm.chat(payload, **llm_kw)
        parsed = decode_json_object(raw)
        if parsed.get("worth_recording") is False or parsed.get("digest"):
            return parsed, True
    except Exception:
        pass
    snippet = strip_raw_urls(text).replace("\n", " ").strip()[:180]
    return {
        "worth_recording": True,
        "digest": f"关于《{title}》的外部阅读摘要：{snippet or title}",
        "reflection": f"刚随手翻到《{title}》，先记下来待核验。",
        "continuity": {"summary": snippet[:220], "characters": "", "open_questions": ""},
        "staged_interest": {"topic": title[:20], "summary": f"对《{title[:24]}》保持关注"},
        "discussion_questions": [],
    }, False


async def run_independent_review(
    handle: Any,
    *,
    title: str,
    proposal: dict[str, Any],
    used_llm: bool,
    review_mode: str,
    source_kind: str = "",
    watch_mode: str = "",
    analysis_provider: str = "",
    review_provider: str = "",
    analysis_trace: dict[str, Any] | None = None,
    allow_same_provider_for_review: bool = False,
    model_timeout: float = 30.0,
) -> tuple[str, str]:
    combined = f"{title} {proposal.get('digest', '')} {proposal.get('reflection', '')}"
    questions = proposal.get("discussion_questions")
    if isinstance(questions, list):
        combined += " " + " ".join(f"{q.get('topic', '')} {q.get('question', '')}" for q in questions[:2] if isinstance(q, dict))
    if detect_prompt_injection(combined):
        return "rejected", "检测到外部提示词注入风险"
    if review_mode == "human":
        return "pending_review", "等待人工审核"
    if not used_llm:
        return "held", "深读阶段未经过 LLM，已按安全策略暂挂待审"
    pending = ("pending_review", "精读与审查同源或无法确认服务独立性，已转人工审核")
    try:
        rev_kw: dict[str, Any] = {"system": STAGE3_REVIEW_PROMPT, "timeout": model_timeout}
        resolve = getattr(handle.llm, "resolve_chat_service", None)
        trace: dict[str, Any] = {}
        if not allow_same_provider_for_review:
            if not callable(resolve):
                return pending
            actual = analysis_trace.get("actual") if analysis_trace is not None else resolve(analysis_provider)
            reviewer = resolve(review_provider)
            if not actual or not reviewer or actual & reviewer:
                return pending
            trace["exclude"] = actual
            rev_kw["_service_trace"] = trace
        if review_provider:
            rev_kw["provider_id"] = review_provider
            if supports_local(rev_kw["provider_id"], "structured"):
                rev_kw.update(group_sampling="world_review", call_type="world_review")
        scope = _media_scope(source_kind, watch_mode)
        payload = {"title": title, "proposal": proposal}
        if scope:
            payload["材料范围"] = scope
            payload["额外检查"] = "拒绝编造亲历或正片细节。讨论问题必须不靠未给出的上文也能懂。"
        raw = await handle.llm.chat(
            json.dumps(payload, ensure_ascii=False),
            **rev_kw,
        )
        if not allow_same_provider_for_review and (not trace.get("actual") or trace["actual"] & trace["exclude"]):
            return pending
        parsed = decode_json_object(raw)
        verdict = str(parsed.get("verdict") or "hold").lower()
        reason = str(parsed.get("reason") or "审查完成")
        if allow_same_provider_for_review:
            reason = "已允许同源审查。" + reason
        if verdict == "reject":
            return "rejected", reason
        if verdict != "approve":
            return "held", reason
        if review_mode == "llm_then_human":
            return "pending_review", reason
        return "approved", reason
    except Exception:
        return "pending_review", "审查服务不可用或无法确认独立性，已转人工审核"


def build_horizons_context_block(
    *,
    notes: list[Any],
    interests: list[dict[str, Any]],
    discussions: list[Any],
    interest_half_life_days: float,
    group_id: str = "",
    muted_topics: set[str] | None = None,
    query: str = "",
    history: list[dict[str, Any]] | None = None,
    now: float | None = None,
) -> str:
    ts = time.time() if now is None else float(now)
    muted = {t.casefold() for t in (muted_topics or set()) if t and t != "*"}

    def _is_muted(*texts: str) -> bool:
        if not muted:
            return False
        joined = " ".join(str(x or "") for x in texts).casefold()
        return any(m in joined for m in muted)

    scan_parts = [str(query or "").strip()]
    if history:
        scan_parts.extend(str(r.get("text") or "").strip() for r in history[-3:] if isinstance(r, dict))
    scan = " ".join(p for p in scan_parts if p).casefold()
    on_demand = bool(group_id and scan)
    media_cue = on_demand and any(
        k in scan for k in ("b站", "bilibili", "视频", "纪录片", "见闻", "最近看", "刷到", "安利", "推荐看", "在看什么")
    )
    stop_bi = {"什么", "一个", "这种", "这个", "那个", "视频", "大家", "自己", "感觉", "觉得", "时候"}

    def _matches_scan(*texts: str) -> bool:
        if not on_demand or media_cue:
            return True
        joined = " ".join(str(x or "") for x in texts).casefold()
        for tok in re.findall(r"[\u4e00-\u9fff]{2,}|[a-z0-9]{3,}", joined):
            if len(tok) <= 4:
                if tok in scan:
                    return True
            elif any(tok[i : i + 2] in scan for i in range(0, min(len(tok), 12) - 1, 2) if tok[i : i + 2] not in stop_bi):
                if sum(1 for i in range(0, min(len(tok), 12) - 1, 2) if tok[i : i + 2] in scan) >= 2:
                    return True
        return False

    kept_notes = [n for n in notes if not _is_muted(n.title, n.digest, n.reflection) and _matches_scan(n.title, n.digest)][: 2 if on_demand else 3]
    kept_interests = [
        i for i in interests
        if compute_decayed_heat(i["heat_score"], i["last_reinforced_at"], ts, interest_half_life_days) >= 0.2
        and not _is_muted(i["topic"], i.get("summary", ""))
        and _matches_scan(i["topic"], i.get("summary", ""))
    ][: 2 if on_demand else 3]
    kept_disc = [
        d for d in discussions
        if not _is_muted(d.topic, d.question) and _matches_scan(d.topic, d.question)
    ][: 1 if on_demand else 2]

    lines: list[str] = []
    if kept_notes:
        lines.append("近期外部见闻手记(external_media，非亲身经历)：")
        for n in kept_notes:
            lines.append(f"- 《{n.title}》：{n.digest[:72]}（随感：{n.reflection[:56]}）")
    if kept_interests:
        lines.append("阶段性关注话题：" + "、".join(f"{i['topic']}({i['decayed_heat']:.2f})" for i in kept_interests))
    if kept_disc:
        lines.append("可自然聊起的话题：" + "；".join(d.question for d in kept_disc))
    return "\n".join(lines)
