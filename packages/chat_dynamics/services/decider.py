"""Participation decision engine (Jev / LLM switchable) backing the `chat.decider` slot."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from collections.abc import Awaitable, Callable
from typing import Any

from ..defaults import (
    ACTION_CRITERIA,
    ACTION_GOALS_ZH,
    ACTIONS,
    DECISION_SYSTEM_PROMPT,
    DECISION_TIMEOUT_SECONDS,
    DEFAULT_DECISION_PROMPT,
    DEFAULT_JOIN_FLOOR,
    DEFAULT_MIN_CONFIDENCE,
    LENGTH_CRITERIA,
    LENGTHS,
    MAX_DECISION_OUTPUT_CHARS,
    MAX_DECISION_REQUEST_CHARS,
    PRESENCE_THRESHOLDS,
    REASON_CRITERIA,
    REASONS,
    STATE_CRITERIA,
    STATES,
)
from ..models import DecisionInput, ParticipationDecision
from ..sdk import LLMGateway
from .graph import unwrap_fenced_json

logger = logging.getLogger("chat_dynamics.decider")

_STOP_RE = re.compile(r"(?:闭嘴|别说话|安静|停一下|别回了|stop|shut\s+up|be\s+quiet)", re.IGNORECASE)
_TRIVIAL_CHATTER_RE = re.compile(r"^(?:嗯+|哦+|啊+|哈+|6+|ok|好的|行|收到|草+|\+1|[~～?？!！.\s]+)$", re.IGNORECASE)
_SECRET_PATTERNS = (
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/-]+=*"), r"\1[REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"), "[REDACTED]"),
    (
        re.compile(r"(?i)(api[_-]?key|authorization|x-api-key|access[_-]?token|secret|token)(\s*[:=]\s*[\"']?)[^\s\"',;{}]+([\"']?)"),
        r"\1\2[REDACTED]\3",
    ),
)

JevEvaluator = Callable[[dict[str, Any], dict[str, Any]], Awaitable[dict[str, Any] | None]]


def sanitize_error_detail(exc: BaseException, *, max_len: int = 240) -> str:
    """Format a concise, single-line error summary with credentials/tokens redacted."""
    parts = [str(exc).strip()]
    for attr in ("body", "response_text", "detail"):
        extra = getattr(exc, attr, None)
        if isinstance(extra, (bytes, bytearray)):
            extra = extra.decode("utf-8", errors="replace")
        if isinstance(extra, str) and extra.strip() and extra.strip() not in parts[0]:
            parts.append(extra.strip())
    text = " | ".join(p for p in parts if p) or type(exc).__name__
    for pattern, repl in _SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_len:
        return text[: max_len - 3].rstrip() + "..."
    return text


def build_decision_questions() -> dict[str, dict[str, Any]]:
    """Closed-vocabulary question schema shared by both Jev and LLM backends."""
    return {
        "join": {
            "type": "noul",
            "instructions": "Probability that this participant should join and reply to the current turn.",
        },
        "action": {
            "type": "choice",
            "instructions": "Select the most appropriate conversational action for this turn.",
            "criteria": ACTION_CRITERIA,
        },
        "state": {
            "type": "choice",
            "instructions": "Select the resulting interaction state for this turn.",
            "criteria": STATE_CRITERIA,
        },
        "length": {
            "type": "choice",
            "instructions": "Select the target reply length.",
            "criteria": LENGTH_CRITERIA,
        },
        "reason": {
            "type": "choice",
            "instructions": "Select the primary reason behind the participation decision.",
            "criteria": REASON_CRITERIA,
        },
    }


def build_decision_state(inp: DecisionInput, *, decision_prompt: str = DEFAULT_DECISION_PROMPT) -> dict[str, Any]:
    """Build bounded JSON state payload for Jev / LLM participation judgment."""
    state: dict[str, Any] = {
        "participation_policy": f"presence={inp.presence_knob}",
        "decision_prompt": decision_prompt[:2000],
        "persona_id": inp.persona_id,
        "previous_state": inp.previous_state,
        "vibe_mode": inp.vibe_mode.value,
        "telemetrics": inp.telemetrics.to_dict(),
        "routing": inp.routing.to_dict(),
        "conversation": {
            "msg_id": inp.msg_id,
            "author_id": inp.user_id,
            "author_name": inp.sender_name,
            "text": inp.text[:1600],
            "history": inp.recent_history[-10:],
        },
    }
    raw = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
    if len(raw) > MAX_DECISION_REQUEST_CHARS:
        state["conversation"]["history"] = inp.recent_history[-4:]
        state["conversation"]["text"] = inp.text[:800]
    return state


def _unique_dict(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"Duplicate JSON key: {k}")
        out[k] = v
    return out


def parse_decision_answers(raw_output: str, questions: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Strictly validate closed-vocabulary JSON answers; reject malformed output wholly."""
    if not isinstance(raw_output, str) or len(raw_output) > MAX_DECISION_OUTPUT_CHARS:
        raise ValueError("Decision output invalid or too large.")
    envelope = json.loads(unwrap_fenced_json(raw_output), object_pairs_hook=_unique_dict)
    if not isinstance(envelope, dict) or set(envelope) != {"answers"}:
        raise ValueError("Decision envelope must contain only 'answers'.")
    answers = envelope["answers"]
    if not isinstance(answers, dict) or set(answers) != set(questions):
        raise ValueError("Decision answer keys mismatch declared questions.")

    validated: dict[str, dict[str, Any]] = {}
    for qid, spec in questions.items():
        ans = answers[qid]
        kind = spec["type"]
        if not isinstance(ans, dict) or ans.get("type") != kind:
            raise ValueError(f"Answer '{qid}' has wrong type.")
        if kind == "noul":
            prob = ans.get("noul")
            if isinstance(prob, bool) or not isinstance(prob, (int, float)) or not math.isfinite(prob) or not 0.0 <= prob <= 1.0:
                raise ValueError(f"Invalid noul probability for '{qid}'.")
            validated[qid] = {"type": "noul", "noul": float(prob)}
        elif kind == "choice":
            criteria = set(spec["criteria"])
            choice = ans.get("choice")
            conf = ans.get("confidence")
            probs = ans.get("probabilities")
            if choice not in criteria:
                raise ValueError(f"Unknown choice '{choice}' for '{qid}'.")
            if isinstance(conf, bool) or not isinstance(conf, (int, float)) or not math.isfinite(conf) or not 0.0 <= conf <= 1.0:
                raise ValueError(f"Invalid confidence for '{qid}'.")
            if not isinstance(probs, dict) or set(probs) != criteria:
                raise ValueError(f"Probabilities keys mismatch for '{qid}'.")
            norm_probs: dict[str, float] = {}
            for k, v in probs.items():
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 0.0 <= v <= 1.0:
                    raise ValueError(f"Invalid probability value for '{qid}.{k}'.")
                norm_probs[k] = float(v)
            if not math.isclose(sum(norm_probs.values()), 1.0, abs_tol=0.05):
                raise ValueError(f"Probabilities for '{qid}' do not sum to 1.")
            if norm_probs[choice] + 1e-6 < max(norm_probs.values()):
                raise ValueError(f"Choice '{choice}' contradicts probability distribution for '{qid}'.")
            validated[qid] = {
                "type": "choice",
                "choice": choice,
                "confidence": float(conf),
                "probabilities": norm_probs,
            }
    return validated


def map_answers_to_decision(
    answers: dict[str, dict[str, Any]],
    inp: DecisionInput,
    *,
    backend: str,
) -> ParticipationDecision:
    """Convert validated closed-vocabulary answers into a ParticipationDecision with policy floors."""
    thresholds = PRESENCE_THRESHOLDS.get(inp.presence_knob, PRESENCE_THRESHOLDS["sensible"])
    join_floor = thresholds["join_floor"] if not inp.explicit_reply_to_bot else min(DEFAULT_JOIN_FLOOR, 0.55)
    min_conf = thresholds["min_confidence"]

    join_prob = float(answers["join"]["noul"])
    action = str(answers["action"]["choice"])
    action_conf = float(answers["action"]["confidence"])
    state = str(answers["state"]["choice"])
    length = str(answers["length"]["choice"])
    reason = str(answers["reason"]["choice"])

    if action not in ACTIONS:
        action = "ignore"
    if state not in STATES:
        state = "observing"
    if length not in LENGTHS:
        length = "normal"
    if reason not in REASONS:
        reason = "low_value_chatter"

    should_reply = (
        action != "ignore"
        and join_prob >= join_floor
        and action_conf >= min_conf
    )
    if not should_reply:
        action = "ignore"
        state = "observing"

    return ParticipationDecision(
        should_reply=should_reply,
        action=action,
        state=state,
        length=length,
        reason=reason,
        confidence=action_conf,
        join_probability=join_prob,
        target_msg_id=inp.msg_id,
        backend=backend,
        goal=ACTION_GOALS_ZH.get(action, ""),
    )


class BuiltinParticipationDecider:
    """Builtin `chat.decider` slot provider supporting switchable Jev & LLM backends."""

    def __init__(
        self,
        llm: LLMGateway,
        *,
        backend: str = "jev",
        decision_provider: str = "",
        decision_llm_provider: str = "",
        timeout: float = DECISION_TIMEOUT_SECONDS,
        reply_probability_threshold: float = 70.0,
        min_confidence: float = DEFAULT_MIN_CONFIDENCE,
        decision_prompt: str = DEFAULT_DECISION_PROMPT,
        jev_evaluator: JevEvaluator | None = None,
    ) -> None:
        self.llm = llm
        self.backend = backend
        self.decision_provider = decision_provider
        self.decision_llm_provider = decision_llm_provider
        self.timeout = max(1.0, float(timeout))
        self.reply_probability_threshold = max(0.0, min(100.0, float(reply_probability_threshold)))
        self.min_confidence = max(0.1, min(0.99, float(min_confidence)))
        self.decision_prompt = decision_prompt or DEFAULT_DECISION_PROMPT
        self._jev_evaluator = jev_evaluator

    def configure(
        self,
        *,
        backend: str | None = None,
        decision_provider: str | None = None,
        decision_llm_provider: str | None = None,
        timeout: float | None = None,
        reply_probability_threshold: float | None = None,
        min_confidence: float | None = None,
        decision_prompt: str | None = None,
    ) -> None:
        if backend is not None:
            self.backend = backend if backend in {"jev", "llm"} else "jev"
        if decision_provider is not None:
            self.decision_provider = str(decision_provider or "").strip()
        if decision_llm_provider is not None:
            self.decision_llm_provider = str(decision_llm_provider or "").strip()
        if timeout is not None:
            self.timeout = max(1.0, min(30.0, float(timeout)))
        if reply_probability_threshold is not None:
            self.reply_probability_threshold = max(0.0, min(100.0, float(reply_probability_threshold)))
        if min_confidence is not None:
            self.min_confidence = max(0.1, min(0.99, float(min_confidence)))
        if decision_prompt is not None:
            clean = str(decision_prompt or "").strip()
            self.decision_prompt = clean[:4000] if clean else DEFAULT_DECISION_PROMPT

    def bind_jev_evaluator(self, fn: JevEvaluator | None) -> None:
        self._jev_evaluator = fn

    async def __call__(self, inp: DecisionInput) -> ParticipationDecision:
        return await self.decide(inp)

    async def decide(self, inp: DecisionInput) -> ParticipationDecision:
        text = (inp.text or "").strip()
        if not text:
            return ParticipationDecision(False, "ignore", "observing", "brief", "low_value_chatter", 1.0, 0.0, inp.msg_id, "builtin:rule")

        # 1. Explicit stop / cool-down phrase calls for restraint unless directly addressed with another request.
        if _STOP_RE.search(text) and not inp.is_private:
            return ParticipationDecision(
                should_reply=False,
                action="ignore",
                state="disengaging",
                length="brief",
                reason="boundary_or_sensitive",
                confidence=0.95,
                join_probability=0.05,
                target_msg_id=inp.msg_id,
                backend="builtin:rule",
                goal=ACTION_GOALS_ZH["ignore"],
            )

        # 2. Fast-path: private direct chat or explicit platform @bot never blocks on remote decider timeout.
        if inp.is_private or inp.explicit_mention:
            return ParticipationDecision(
                should_reply=True,
                action="reply",
                state="focused" if ("?" in text or "？" in text) else "casual",
                length="normal",
                reason="addressed_question" if ("?" in text or "？" in text) else "addressed_request",
                confidence=1.0,
                join_probability=1.0,
                target_msg_id=inp.msg_id,
                backend="builtin:direct",
                goal=ACTION_GOALS_ZH["reply"],
            )

        # 3. Ghost mode strictly ignores unaddressed ambient messages.
        if inp.presence_knob == "ghost" and not inp.explicit_reply_to_bot:
            return ParticipationDecision(
                should_reply=False,
                action="ignore",
                state="observing",
                length="brief",
                reason="low_value_chatter",
                confidence=0.95,
                join_probability=0.05,
                target_msg_id=inp.msg_id,
                backend="builtin:ghost",
                goal=ACTION_GOALS_ZH["ignore"],
            )

        # 4. Pure ambient filler (not replying to bot) stays silent without wasting model budget.
        if not inp.explicit_reply_to_bot and _TRIVIAL_CHATTER_RE.match(text):
            return ParticipationDecision(
                should_reply=False,
                action="ignore",
                state="observing",
                length="brief",
                reason="low_value_chatter",
                confidence=0.90,
                join_probability=0.10,
                target_msg_id=inp.msg_id,
                backend="builtin:rule",
                goal=ACTION_GOALS_ZH["ignore"],
            )

        # 5. Explicitly addressing another peer without targeting the bot -> ignore.
        if inp.routing.addressee_ids and not inp.routing.bot_is_addressee and inp.routing.addressee_confidence >= 0.85:
            return ParticipationDecision(
                should_reply=False,
                action="ignore",
                state="observing",
                length="brief",
                reason="other_recipient",
                confidence=inp.routing.addressee_confidence,
                join_probability=0.10,
                target_msg_id=inp.msg_id,
                backend="builtin:rule",
                goal=ACTION_GOALS_ZH["ignore"],
            )

        # 6. Model-backed closed-vocabulary evaluation (Jev or LLM switchable).
        questions = build_decision_questions()
        state = build_decision_state(inp, decision_prompt=self.decision_prompt)

        decision: ParticipationDecision | None = None
        if self.backend == "jev":
            if self._jev_evaluator is not None:
                decision = await self._run_jev(state, questions, inp)
            elif self.decision_llm_provider:
                decision = await self._run_llm(state, questions, inp)
        elif self.backend == "llm":
            decision = await self._run_llm(state, questions, inp)

        if decision is not None:
            prob_floor = self.reply_probability_threshold / 100.0
            if decision.should_reply and not inp.explicit_mention and (
                decision.join_probability < prob_floor or decision.confidence < self.min_confidence
            ):
                decision.should_reply = False
                decision.action = "ignore"
                decision.state = "observing"
                decision.goal = ACTION_GOALS_ZH["ignore"]
            return decision

        # 7. Conservative heuristic fallback when remote decider is unbound/unavailable.
        return self._heuristic_fallback(inp)

    async def _run_jev(
        self, state: dict[str, Any], questions: dict[str, dict[str, Any]], inp: DecisionInput
    ) -> ParticipationDecision | None:
        assert self._jev_evaluator is not None
        safe_state = state if state else {"status": "check"}
        try:
            raw_answers = await asyncio.wait_for(self._jev_evaluator(safe_state, questions), timeout=self.timeout)
            if not isinstance(raw_answers, dict):
                return None
            validated = parse_decision_answers(json.dumps({"answers": raw_answers}, ensure_ascii=False), questions)
            return map_answers_to_decision(validated, inp, backend="builtin:jev")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Jev decider failed (%s: %s); falling back conservatively.",
                type(exc).__name__,
                sanitize_error_detail(exc),
            )
            return None

    async def _run_llm(
        self, state: dict[str, Any], questions: dict[str, dict[str, Any]], inp: DecisionInput
    ) -> ParticipationDecision | None:
        payload = json.dumps({"state": state, "questions": questions}, ensure_ascii=False, separators=(",", ":"))
        try:
            raw = await self.llm.chat(
                payload,
                system=DECISION_SYSTEM_PROMPT,
                provider_id=self.decision_llm_provider,
                timeout=self.timeout,
                umo=inp.umo,
            )
            validated = parse_decision_answers(raw, questions)
            return map_answers_to_decision(validated, inp, backend="builtin:llm")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "LLM decider unavailable/invalid (%s: %s); falling back conservatively.",
                type(exc).__name__,
                sanitize_error_detail(exc),
            )
            return None

    def _heuristic_fallback(self, inp: DecisionInput) -> ParticipationDecision:
        if inp.explicit_reply_to_bot:
            return ParticipationDecision(
                should_reply=True,
                action="reply",
                state="casual",
                length="normal",
                reason="ongoing_thread",
                confidence=0.80,
                join_probability=0.85,
                target_msg_id=inp.msg_id,
                backend="builtin:fallback",
                goal=ACTION_GOALS_ZH["reply"],
            )
        if inp.routing.bot_is_addressee and inp.routing.addressee_confidence >= DEFAULT_MIN_CONFIDENCE:
            return ParticipationDecision(
                should_reply=True,
                action="reply",
                state="casual",
                length="normal",
                reason="ongoing_thread",
                confidence=inp.routing.addressee_confidence,
                join_probability=0.75,
                target_msg_id=inp.msg_id,
                backend="builtin:fallback",
                goal=ACTION_GOALS_ZH["reply"],
            )
        return ParticipationDecision(
            should_reply=False,
            action="ignore",
            state="observing",
            length="brief",
            reason="low_value_chatter",
            confidence=0.70,
            join_probability=0.20,
            target_msg_id=inp.msg_id,
            backend="builtin:fallback",
            goal=ACTION_GOALS_ZH["ignore"],
        )
