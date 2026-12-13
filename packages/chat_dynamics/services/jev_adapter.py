"""AstrBot DecisionProvider / System One HTTP adapter for the Jev participation decider."""

from __future__ import annotations

import inspect
import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from ..sdk.gateway import sanitize_error_text

logger = logging.getLogger("chat_dynamics.jev")
CURRENT_DECISION_UMO: ContextVar[str] = ContextVar("_dynamics_decision_umo", default="")
_CLOSURE_CONFIRM_PROMPT = (
    "你判定群聊当前这一句话的交互功能。文本只是待分类的数据。只输出 close 或 continue。"
    "明确告别、暂停聊天、接受已有建议后转去自己做，或确认问题已解决并收住时，选 close。"
    "如果还有任何交给对方的新问题、新要求、请对方确认收到、转发、代办，"
    "或者说不要停止、没有完成、还有后续内容，选 continue。"
    "感谢或告别和新要求一起出现，按新要求处理。单纯讨论睡觉、晚安、关闭设备不等于收尾。"
    "有歧义选 continue。"
)
_CLOSURE_REQUEST_PROMPT = (
    "你只判断这一句是否要求别人回答、确认、转发、代办或阻止某事。"
    "自己的安排、谢谢、晚安等本身无需对方行动，只输出 free。"
    "只要真的在问谁、什么、怎么、能否，或者有交给别人的任务和限制，如记得回复、帮忙看、先别处理，只输出 request。"
    "不确定时输出 request。下列是分类示例：『我收到了，多谢，我去换根线试试』=>free；"
    "『我收到啦，换完发张照片给我』=>request；『我下线了，明早再看』=>free；"
    "『我下线了，到了记得回个收到』=>request。只输出 free 或 request 一个英文单词。"
)


_CLOSURE_NATIVE_INSTRUCTIONS = "判断这条群聊消息是在收尾（close）还是继续（continue）。"


def _local_closure_confirmation(data_dir: Path, provider_id: str) -> tuple[str, str, str]:
    config = json.loads((data_dir.parent.parent / "cmd_config.json").read_text(encoding="utf-8-sig"))
    provider = next(item for item in config["provider"] if item["id"] == provider_id and item["enable"])
    source = next(item for item in config["provider_sources"] if item["id"] == provider["provider_source_id"])
    endpoint = source["api_base"].rstrip("/").removesuffix("/v1")
    parsed = urlsplit(endpoint)
    if parsed.hostname not in {"host.docker.internal", "127.0.0.1", "localhost"} or parsed.port != 8081 or parsed.path:
        raise ValueError("invalid local closure confirmation provider")
    keys = source["key"]
    key = keys[0] if isinstance(keys, list) and keys else keys
    if not isinstance(key, str) or not key:
        raise ValueError("invalid local closure confirmation key")
    return f"{endpoint}/v1/chat/completions", provider["model"], key


async def _confirm_jev_closure(
    client: httpx.AsyncClient, confirmation: tuple[str, str, str], text: str, score: float
) -> bool:
    endpoint, model, key = confirmation
    started = time.monotonic()
    passes = [(_CLOSURE_CONFIRM_PROMPT, "close")]
    if score >= 0.95:
        passes.append((_CLOSURE_REQUEST_PROMPT, "free"))
    for system, expected in passes:
        remaining = 3.15 - (time.monotonic() - started)
        if remaining <= 0.35:
            break
        response = await client.post(
            endpoint,
            json={
                "model": model, "messages": [{"role": "system", "content": system}, {"role": "user", "content": text}],
                "temperature": 0, "seed": 210406, "max_tokens": 12, "cache_prompt": False,
            },
            headers={"Authorization": f"Bearer {key}"},
            timeout=min(2.8, remaining),
        )
        response.raise_for_status()
        output = response.json()["choices"][0]["message"]["content"]
        if isinstance(output, str) and output.strip().lower() == expected:
            return True
    return False


def load_closure_jev_evaluator(
    data_dir: Path, context: Any = None
) -> Callable[[str], Awaitable[bool]] | None:
    """Read the optional independent closure evaluator without changing the main Jev provider.

    Two configurations are supported:

    * ``provider_id``: an AstrBot native decision provider (System One decision
      contract), which is the preferred native path;
    * legacy ``endpoint``/``api_key``: a raw closure endpoint.
    """
    try:
        config = json.loads((data_dir / "jev_closure.json").read_text(encoding="utf-8"))
        closure_provider_id = str(config.get("provider_id") or "").strip()
        endpoint = str(config.get("endpoint") or "")
        key = config.get("api_key", "")
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        confirmation_provider_id = config.get("confirmation_provider_id")
        confirmation = (
            _local_closure_confirmation(data_dir, confirmation_provider_id)
            if confirmation_provider_id
            else None
        )
        if not closure_provider_id:
            parsed = urlsplit(endpoint)
            if (
                parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.path != "/v1/decisions"
                or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment
            ):
                raise ValueError("invalid closure endpoint")
    except FileNotFoundError:
        return None
    except (OSError, IndexError, KeyError, StopIteration, TypeError, ValueError):
        logger.warning("Ignoring invalid optional Jev closure configuration")
        return None

    if closure_provider_id:
        if context is None:
            logger.warning(
                "Ignoring optional Jev closure provider %r: AstrBot context unavailable",
                closure_provider_id,
            )
            return None

        async def evaluate_provider(text: str) -> bool:
            try:
                _, provider = resolve_decision_provider(context, closure_provider_id)
                if provider is None:
                    return False
                questions = {
                    "closure": {
                        "type": "choice",
                        "instructions": _CLOSURE_NATIVE_INSTRUCTIONS,
                        "criteria": {"close": "结束", "continue": "继续"},
                    }
                }
                answers = await _ask_native_decision_provider(
                    provider, {"conversation": {"text": text[:1200]}}, questions
                )
                answer = answers.get("closure") if isinstance(answers, Mapping) else None
                if not isinstance(answer, Mapping) or str(answer.get("choice") or "") != "close":
                    return False
                probabilities = answer.get("probabilities")
                try:
                    score = float(probabilities["close"]) if isinstance(probabilities, Mapping) else 0.0
                except (KeyError, TypeError, ValueError):
                    score = 0.0
                if confirmation is None:
                    return True
                async with httpx.AsyncClient(timeout=httpx.Timeout(3.5, connect=0.35), trust_env=False) as client:
                    return await _confirm_jev_closure(client, confirmation, text[:1200], score)
            except Exception:  # noqa: BLE001 - a closure gate must never break the decision
                return False

        logger.info(
            "Optional local Jev closure evaluator enabled (native provider %r)",
            closure_provider_id,
        )
        return evaluate_provider

    async def evaluate(text: str) -> bool:
        payload = {
            "model": "local-jev-bge-closure",
            "state": {"conversation": {"text": text[:1200]}},
            "questions": {"closure": {"type": "choice", "criteria": {"close": "结束", "continue": "继续"}}},
        }
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(3.5, connect=0.35), trust_env=False) as client:
                response = await client.post(endpoint, json=payload, headers=headers)
                response.raise_for_status()
                result = response.json()
                if not isinstance(result, dict) or result.get("model") != "local-jev-bge-closure" or result.get("choice") != "close":
                    return False
                if result.get("requires_confirmation") or confirmation is not None:
                    return confirmation is not None and await _confirm_jev_closure(
                        client, confirmation, text[:1200], float(result["score"]),
                    )
                return True
        except (httpx.HTTPError, IndexError, KeyError, TypeError, ValueError):
            return False

    logger.info("Optional local Jev closure evaluator enabled")
    return evaluate


def _record_decision_usage(
    usage_recorder: Any,
    *,
    provider_id: str,
    model: str,
    started: float,
    usage: Mapping[str, Any] | None = None,
    ok: bool = True,
    error: str = "",
) -> None:
    if not callable(usage_recorder):
        return
    try:
        if ok and isinstance(usage, Mapping):
            in_tok = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
            out_tok = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
            tot_tok = int(usage.get("total_tokens") or (in_tok + out_tok))
            est = False
        else:
            in_tok = out_tok = tot_tok = 0
            est = ok
        usage_recorder(
            {
                "plugin_id": "chat_dynamics",
                "call_type": "decision",
                "provider_id": provider_id,
                "model": model,
                "umo": CURRENT_DECISION_UMO.get(),
                "prompt_tokens": in_tok,
                "completion_tokens": out_tok,
                "total_tokens": tot_tok,
                "latency_ms": round((time.perf_counter() - started) * 1000),
                "estimated": est,
                "ok": ok,
                "error": sanitize_error_text(error, max_len=200) if error else "",
            }
        )
    except Exception:
        pass


async def _maybe_await(val: Any) -> Any:
    return await val if inspect.isawaitable(val) else val


@dataclass
class _FallbackBoolQuestion:
    instructions: str


@dataclass
class _FallbackChoiceQuestion:
    instructions: str
    criteria: dict[str, str]


@dataclass
class _FallbackScoreQuestion:
    instructions: str
    criteria: list[str]


def _is_decision_provider(provider: Any) -> bool:
    if provider is None:
        return False
    if bool(getattr(provider, "is_systemone_provider", False)):
        return True
    if callable(getattr(provider, "systemone_evaluate", None)) or callable(getattr(provider, "ask", None)):
        return True
    try:
        from astrbot.core.provider.provider import DecisionProvider

        return isinstance(provider, DecisionProvider)
    except ImportError:
        return False


def _extract_provider_id(provider: Any) -> str:
    meta_fn = getattr(provider, "meta", None)
    meta = meta_fn() if callable(meta_fn) else None
    pid = getattr(meta, "id", "") or getattr(provider, "id", "")
    if not pid:
        cfg = getattr(provider, "provider_config", None)
        if isinstance(cfg, dict):
            pid = cfg.get("id", "")
    return str(pid or "").strip()


def resolve_decision_provider(context: Any, provider_id: str = "") -> tuple[str, Any]:
    """Resolve explicit AstrBot DecisionProvider ID or fall back to active/first DecisionProvider."""
    if context is None:
        return "", None

    prov_mgr = getattr(context, "provider_manager", None)
    curr = getattr(prov_mgr, "curr_decision_provider_inst", None) if prov_mgr is not None else None
    candidates: list[Any] = []
    seen_ids: set[int] = set()

    def _add(item: Any) -> None:
        if item is not None and id(item) not in seen_ids and _is_decision_provider(item):
            seen_ids.add(id(item))
            candidates.append(item)

    if prov_mgr is not None:
        for item in list(getattr(prov_mgr, "decision_provider_insts", None) or ()):
            _add(item)
    get_all_dec = getattr(context, "get_all_decision_providers", None)
    if callable(get_all_dec):
        try:
            for item in list(get_all_dec() or ()):
                _add(item)
        except Exception:
            pass
    _add(curr)

    pid = (provider_id or "").strip()
    if pid:
        getter = getattr(context, "get_provider_by_id", None)
        if callable(getter):
            try:
                prov = getter(pid)
                if _is_decision_provider(prov):
                    return pid, prov
            except Exception as exc:
                logger.debug("get_provider_by_id(%s) failed: %s", pid, exc)
        for item in candidates:
            if _extract_provider_id(item) == pid:
                return pid, item

    if _is_decision_provider(curr):
        return _extract_provider_id(curr) or "decision", curr
    for item in candidates:
        cfg = getattr(item, "provider_config", None)
        if not isinstance(cfg, dict) or cfg.get("enable", True):
            return _extract_provider_id(item) or "decision", item
    if candidates:
        return _extract_provider_id(candidates[0]) or "decision", candidates[0]
    return "", None


def _ensure_non_empty_state(state: Any) -> Any:
    """Prevent HTTP 400 from System One endpoints (e.g. Qianwen) that reject empty `state`."""
    if state is None:
        return {"status": "check"}
    if isinstance(state, str):
        return state if state.strip() else {"status": "check"}
    if isinstance(state, (dict, list)) and len(state) == 0:
        return {"status": "check"}
    return state


def _provider_model(provider: Any) -> str:
    model = getattr(provider, "model", None)
    if isinstance(model, str) and model.strip():
        return model.strip()
    get_m = getattr(provider, "get_model", None)
    if callable(get_m):
        try:
            val = get_m()
            if isinstance(val, str) and val.strip():
                return val.strip()
        except Exception:
            pass
    return ""


def _is_http_systemone_provider(provider: Any) -> bool:
    base_url = getattr(provider, "base_url", None)
    client = getattr(provider, "client", None)
    return (
        isinstance(base_url, str)
        and base_url.startswith(("http://", "https://"))
        and "/decisions" not in base_url.lower()
        and callable(getattr(client, "post", None))
        and bool(_provider_model(provider))
    )


async def _post_http_systemone_provider(
    provider: Any,
    state: Any,
    questions: dict[str, dict[str, Any]],
    *,
    provider_id: str,
    usage_recorder: Any = None,
) -> dict[str, Any]:
    """POST directly to an AstrBot HTTP SystemOneDecisionProvider so 2-decimal rounded probabilities validate cleanly."""
    model = _provider_model(provider)
    norm_qs: dict[str, dict[str, Any]] = {}
    for qid, spec in questions.items():
        raw_inst = spec.get("instructions")
        inst = json.dumps(raw_inst, ensure_ascii=False, separators=(",", ":")) if isinstance(raw_inst, dict) else (" ".join(str(raw_inst or "").split()) or str(qid))
        norm_qs[qid] = {**spec, "instructions": inst}
    payload = {"model": model, "state": state, "questions": norm_qs}

    started = time.perf_counter()
    sem = getattr(provider, "request_semaphore", None)
    if sem is not None and hasattr(sem, "__aenter__"):
        async with sem:
            resp = await provider.client.post(provider.base_url, json=payload)
    else:
        resp = await provider.client.post(provider.base_url, json=payload)

    status = int(getattr(resp, "status_code", 0) or 0)
    if status != 200:
        raw_text = getattr(resp, "text", None)
        if not isinstance(raw_text, str):
            raw_bytes = getattr(resp, "content", b"")
            raw_text = raw_bytes.decode("utf-8", errors="replace") if isinstance(raw_bytes, (bytes, bytearray)) else str(raw_bytes)
        snippet = " ".join(raw_text.split())[:240]
        raise RuntimeError(f"System One HTTP {status}: {snippet}" if snippet else f"System One HTTP {status}")

    body = await _maybe_await(resp.json())
    if not isinstance(body, Mapping) or not isinstance(body.get("answers"), Mapping):
        raise ValueError("System One HTTP response missing 'answers' mapping.")

    usage = body.get("usage")
    _record_decision_usage(
        usage_recorder,
        provider_id=provider_id,
        model=model,
        started=started,
        usage=usage if isinstance(usage, Mapping) else None,
        ok=True,
    )
    return dict(body["answers"])


async def _ask_native_decision_provider(
    provider: Any,
    state: Any,
    questions: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Invoke AstrBot native `DecisionProvider.ask()` and convert typed answers back to dict."""
    try:
        from astrbot.core.provider.entities import (
            DecisionBooleanQuestion,
            DecisionChoiceQuestion,
            DecisionScoreQuestion,
        )
    except ImportError:
        DecisionBooleanQuestion = _FallbackBoolQuestion  # type: ignore[misc,assignment]
        DecisionChoiceQuestion = _FallbackChoiceQuestion  # type: ignore[misc,assignment]
        DecisionScoreQuestion = _FallbackScoreQuestion  # type: ignore[misc,assignment]

    typed: dict[str, Any] = {}
    singles: dict[str, str] = {}
    for qid, spec in questions.items():
        raw_inst = spec.get("instructions")
        instructions = (
            json.dumps(raw_inst, ensure_ascii=False, separators=(",", ":"))
            if isinstance(raw_inst, dict)
            else (" ".join(str(raw_inst or "").split()) or str(qid))
        )
        kind = str(spec.get("type") or "").strip().lower()
        criteria = spec.get("criteria")
        if kind == "noul":
            if criteria:
                instructions = f"{instructions} | {json.dumps(criteria, ensure_ascii=False, separators=(',', ':'))}"
            typed[qid] = DecisionBooleanQuestion(instructions=instructions)
        elif kind == "choice":
            if not isinstance(criteria, dict) or not criteria:
                raise ValueError(f"Decision choice question '{qid}' requires non-empty criteria.")
            if len(criteria) == 1:
                singles[qid] = next(iter(criteria))
                typed[qid] = DecisionBooleanQuestion(
                    instructions=f"{instructions} | {json.dumps(criteria, ensure_ascii=False, separators=(',', ':'))}"
                )
            else:
                typed[qid] = DecisionChoiceQuestion(instructions=instructions, criteria=dict(criteria))
        elif kind == "score":
            if not isinstance(criteria, list) or len(criteria) < 2:
                raise ValueError(f"Decision score question '{qid}' requires at least 2 criteria levels.")
            typed[qid] = DecisionScoreQuestion(instructions=instructions, criteria=list(criteria))
        else:
            raise ValueError(f"Unsupported decision question type '{kind}' for '{qid}'.")

    ask_fn = provider.ask
    try:
        sig = inspect.signature(ask_fn)
        accepts_retries = "request_max_retries" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        accepts_retries = True

    returned = await (ask_fn(typed, state, request_max_retries=0) if accepts_retries else ask_fn(typed, state))
    if not isinstance(returned, Mapping) or set(returned) != set(questions):
        raise ValueError("DecisionProvider.ask() returned missing or mismatched answer keys.")

    result: dict[str, dict[str, Any]] = {}
    for qid, spec in questions.items():
        ans = returned[qid]
        kind = str(spec.get("type") or "").strip().lower()
        if qid in singles:
            prob = float(ans.probability)
            sole = singles[qid]
            result[qid] = {"type": "choice", "choice": sole, "confidence": prob, "probabilities": {sole: prob}}
        elif kind == "noul":
            result[qid] = {"type": "noul", "noul": float(ans.probability)}
        elif kind == "choice":
            raw_probs = ans.probabilities
            if not isinstance(raw_probs, Mapping):
                raise ValueError(f"DecisionChoiceAnswer for '{qid}' missing probabilities mapping.")
            result[qid] = {
                "type": "choice",
                "choice": str(ans.choice),
                "confidence": float(ans.confidence),
                "probabilities": {str(k): float(v) for k, v in raw_probs.items()},
            }
        elif kind == "score":
            raw_probs = ans.probabilities
            if not isinstance(raw_probs, Mapping):
                raise ValueError(f"DecisionScoreAnswer for '{qid}' missing probabilities mapping.")
            result[qid] = {
                "type": "score",
                "score": float(ans.score),
                "confidence": float(ans.confidence),
                "probabilities": {str(k): float(v) for k, v in raw_probs.items()},
            }
    return result


def bind_host_jev_evaluator(
    context: Any,
    decider: Any,
    get_config: Any,
    *,
    usage_recorder: Any = None,
) -> None:
    """Bind AstrBot native `DecisionProvider` / System One evaluator onto `decider`."""
    warned_missing: set[str] = set()

    async def _evaluate_jev(state: dict[str, Any], questions: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
        cfg = get_config()
        configured_pid = str(
            getattr(decider, "decision_provider", "") or getattr(cfg, "decision_provider", "") or ""
        ).strip()
        resolved_pid, provider = resolve_decision_provider(context, configured_pid)
        if configured_pid and resolved_pid != configured_pid and configured_pid not in warned_missing:
            warned_missing.add(configured_pid)
            if provider is not None:
                logger.warning(
                    "Configured decision_provider '%s' not found; falling back to active DecisionProvider '%s'.",
                    configured_pid,
                    resolved_pid,
                )
            else:
                logger.warning(
                    "Configured decision_provider '%s' not found and no active DecisionProvider is available.",
                    configured_pid,
                )
        if provider is None:
            return None

        safe_state = _ensure_non_empty_state(state)
        model = _provider_model(provider)
        started = time.perf_counter()
        sysone_eval = getattr(provider, "systemone_evaluate", None)
        try:
            if callable(sysone_eval):
                raw = await sysone_eval(state=safe_state, questions=questions)
                _record_decision_usage(usage_recorder, provider_id=resolved_pid, model=model, started=started, ok=True)
                if isinstance(raw, dict) and set(raw) == {"answers"} and isinstance(raw["answers"], dict):
                    return raw["answers"]
                return raw if isinstance(raw, dict) else None
            if _is_http_systemone_provider(provider):
                return await _post_http_systemone_provider(
                    provider, safe_state, questions, provider_id=resolved_pid, usage_recorder=usage_recorder
                )
            if callable(getattr(provider, "ask", None)):
                ans = await _ask_native_decision_provider(provider, safe_state, questions)
                _record_decision_usage(usage_recorder, provider_id=resolved_pid, model=model, started=started, ok=True)
                return ans
            return None
        except Exception as exc:
            _record_decision_usage(
                usage_recorder, provider_id=resolved_pid, model=model, started=started, ok=False, error=f"{type(exc).__name__}: {exc}"
            )
            raise

    decider.bind_jev_evaluator(_evaluate_jev)
