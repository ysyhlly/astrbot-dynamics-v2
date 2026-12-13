"""Tests for `before_decision_context` middleware, bounded `persona_context`, and proactive attachments."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from chat_dynamics.api import CoreWebHost
from chat_dynamics.defaults import DEFAULT_DECISION_PROMPT, MAX_DECISION_REQUEST_CHARS, MAX_PERSONA_CONTEXT_CHARS
from chat_dynamics.models import CoreConfig, DecisionInput, GroupChatMode, RoomTelemetrics, RoutingResult
from chat_dynamics.sdk import DynamicsHub, ReplyDraft, ReplySentEvent
from chat_dynamics.sdk.bus import MIDDLEWARE_NAMES
from chat_dynamics.services.decider import build_decision_state
from chat_dynamics.services.scheduler import CoreDialogueScheduler
from chat_dynamics.store import CoreSessionStore


def _sample_decision_input(**overrides: Any) -> DecisionInput:
    base: dict[str, Any] = {
        "umo": "qq:group:1001",
        "group_id": "1001",
        "user_id": "u1",
        "sender_name": "小明",
        "text": "上海今天下小雨，去咖啡馆坐坐吗？",
        "msg_id": "m_1",
        "persona_id": "mika",
        "vibe_mode": GroupChatMode.CHILL_FADE,
        "telemetrics": RoomTelemetrics(mpm=4.0),
        "routing": RoutingResult(),
        "presence_knob": "sensible",
    }
    base.update(overrides)
    return DecisionInput(**base)


def _make_scheduler(
    tmp_path: Path,
    *,
    sent_segments: list[tuple[str, str, str, dict[str, Any]]] | None = None,
) -> tuple[DynamicsHub, CoreDialogueScheduler, CoreWebHost, CoreSessionStore]:
    hub = DynamicsHub()
    handle = hub.register_extension("chat_dynamics", "2.0.0", official=True)
    store = CoreSessionStore(tmp_path / "core.db")
    store.init()
    cfg = CoreConfig(
        enable=True,
        takeover_groups=["1001"],
        debounce_seconds=0.2,
        participation_backend="jev",
    )

    async def _reply_gen(_ctx: Any, _dec: Any) -> str:
        return "我刚好在附近喝咖啡呢。"

    async def _send_seg(umo: str, gid: str, text: str, meta: dict[str, Any]) -> None:
        if sent_segments is not None:
            sent_segments.append((umo, gid, text, meta))

    async def _no_sleep(_sec: float) -> None:
        return None

    scheduler = CoreDialogueScheduler(
        handle=handle,
        config=cfg,
        store=store,
        reply_generator=_reply_gen,
        segment_sender=_send_seg,
        sleep_fn=_no_sleep,
    )
    host = CoreWebHost(handle=handle, scheduler=scheduler, store=store)
    return hub, scheduler, host, store


def test_before_decision_context_injects_into_build_decision_state() -> None:
    assert "before_decision_context" in MIDDLEWARE_NAMES
    assert "persona_context" in DEFAULT_DECISION_PROMPT

    hub = DynamicsHub()
    world = hub.register_extension("dynamics_world", "2.0.0", official=True)

    def inject_world(inp: DecisionInput) -> DecisionInput:
        inp.context_blocks["world_state"] = {
            "state": "awake",
            "location_mode": "outing",
            "city": "上海",
            "weather": "小雨 18°C",
            "activity": "在静安寺附近某咖啡馆喝拿铁",
            "topic_hooks": ["小雨", "咖啡馆"],
        }
        return inp

    world.use("before_decision_context", inject_world, priority=30)

    # Empty context_blocks omits persona_context cleanly.
    plain_inp = _sample_decision_input()
    plain_state = build_decision_state(plain_inp)
    assert "persona_context" not in plain_state

    # Middleware-enriched DecisionInput feeds persona_context into build_decision_state.
    enriched = asyncio.run(hub.bus.run_middleware("before_decision_context", plain_inp, timeout=0.5))
    state = build_decision_state(enriched)
    assert "persona_context" in state
    assert state["persona_context"]["world_state"]["city"] == "上海"
    assert state["persona_context"]["world_state"]["topic_hooks"] == ["小雨", "咖啡馆"]
    encoded_ctx = json.dumps(state["persona_context"], ensure_ascii=False, separators=(",", ":"))
    assert len(encoded_ctx) <= MAX_PERSONA_CONTEXT_CHARS


def test_build_decision_state_truncates_persona_context_to_450_chars() -> None:
    oversized_blocks = {
        "world_state": {
            "state": "outing",
            "activity": '在"静安寺"附近的咖啡馆喝拿铁，顺便整理手账' * 20,
            "quotes": ['"a"', '"b"', '"c"'] * 30,
        },
        "extra_plugin": {"notes": "很长的扩展上下文内容" * 80},
    }
    inp = _sample_decision_input(
        context_blocks=oversized_blocks,
        recent_history=[{"id": f"h{i}", "user_id": "u1", "text": "聊点什么" * 30} for i in range(12)],
    )
    state = build_decision_state(inp)
    assert "persona_context" in state
    encoded_ctx = json.dumps(state["persona_context"], ensure_ascii=False, separators=(",", ":"))
    assert len(encoded_ctx) <= 450
    assert isinstance(state["persona_context"], str)
    assert state["persona_context"].endswith("...")

    full_raw = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
    assert len(full_raw) <= MAX_DECISION_REQUEST_CHARS


def test_decision_state_serializes_recipient_clues_before_history() -> None:
    inp = _sample_decision_input(
        recent_history=[{"sender_name": "小林", "text": "刚才在聊周末的安排。"}],
        metadata={"reply_to_sender_id": "u2", "reply_to_sender_name": "小林",
                  "reply_to_text": "周末去哪儿？", "mentioned_ids": ["u2"]},
    )

    conversation = build_decision_state(inp)["conversation"]

    assert list(conversation) == ["author", "text", "quote", "mentions", "history"]
    assert conversation["quote"] == {"to_id": "u2", "to_name": "小林", "text": "周末去哪儿？"}
    assert conversation["mentions"] == ["u2"]
    assert conversation["history"] == [{"u": "小林", "t": "刚才在聊周末的安排。"}]


def test_before_decision_context_timeout_and_error_fail_open_in_scheduler(tmp_path: Path) -> None:
    hub, scheduler, _host, store = _make_scheduler(tmp_path)
    slow_ext = hub.register_extension("slow_ext", "1.0.0")
    crash_ext = hub.register_extension("crash_ext", "1.0.0")
    good_ext = hub.register_extension("good_ext", "1.0.0")

    async def slow_hook(inp: DecisionInput) -> DecisionInput:
        await asyncio.sleep(1.5)
        inp.context_blocks["slow"] = "should_never_apply"
        return inp

    def crash_hook(_inp: DecisionInput) -> DecisionInput:
        raise RuntimeError("middleware boom")

    def good_hook(inp: DecisionInput) -> DecisionInput:
        inp.context_blocks["world_state"] = {"state": "sleep", "busy_hint": "深夜熟睡中"}
        return inp

    slow_ext.use("before_decision_context", slow_hook, priority=10)
    crash_ext.use("before_decision_context", crash_hook, priority=20)
    good_ext.use("before_decision_context", good_hook, priority=30)

    observed_states: list[dict[str, Any]] = []

    async def mock_jev(state: dict[str, Any], _questions: dict[str, Any]) -> dict[str, Any]:
        observed_states.append(state)
        return {
            "join": {"type": "noul", "noul": 0.15},
            "action": {
                "type": "choice",
                "choice": "ignore",
                "confidence": 0.90,
                "probabilities": {"ignore": 0.90, "acknowledge": 0.03, "clarify": 0.02, "reply": 0.03, "close": 0.02},
            },
            "state": {
                "type": "choice",
                "choice": "observing",
                "confidence": 0.90,
                "probabilities": {
                    "observing": 0.90, "casual": 0.02, "focused": 0.02,
                    "supportive": 0.02, "playful": 0.02, "disengaging": 0.02,
                },
            },
            "length": {
                "type": "choice",
                "choice": "brief",
                "confidence": 0.85,
                "probabilities": {"brief": 0.85, "normal": 0.10, "detailed": 0.05},
            },
            "reason": {
                "type": "choice",
                "choice": "low_value_chatter",
                "confidence": 0.86,
                "probabilities": {
                    "addressed_request": 0.02, "addressed_question": 0.02, "ongoing_thread": 0.02,
                    "open_group_topic": 0.02, "social_signal": 0.02, "other_recipient": 0.02,
                    "boundary_or_sensitive": 0.02, "low_value_chatter": 0.86,
                },
            },
        }

    scheduler.decider.bind_jev_evaluator(mock_jev)

    async def _run() -> None:
        try:
            ok = await scheduler.ingest_message(
                umo="qq:group:1001",
                group_id="1001",
                user_id="u1",
                sender_name="Alice",
                text="大家晚安，我准备睡了。",
                persona_id="mika",
                immediate=True,
            )
            assert ok is True
        finally:
            await scheduler.close()
            store.close()

    asyncio.run(_run())
    assert len(observed_states) == 1
    assert observed_states[0]["persona_context"]["world_state"] == {"state": "sleep", "busy_hint": "深夜熟睡中"}
    assert "rhythm_state" in observed_states[0]["persona_context"]
    assert "slow" not in observed_states[0]["persona_context"]


def test_dispatch_proactive_outreach_and_api_forward_attachments(tmp_path: Path) -> None:
    sent_segments: list[tuple[str, str, str, dict[str, Any]]] = []
    hub, scheduler, host, store = _make_scheduler(tmp_path, sent_segments=sent_segments)
    observer = hub.register_extension("observer", "1.0.0")
    seen_drafts: list[list[dict[str, Any]]] = []
    sent_events: list[ReplySentEvent] = []

    def inspect_draft(draft: ReplyDraft) -> ReplyDraft:
        seen_drafts.append(list(draft.attachments))
        return draft

    observer.use("after_reply_draft", inspect_draft, priority=10)
    observer.on("after_reply_sent", lambda ev: sent_events.append(ev), priority=10)

    cafe_img = tmp_path / "cafe_rain.png"
    cafe_img.write_bytes(b"\x89PNG\r\n\x1a\n")
    sunset_img = tmp_path / "sunset.png"
    sunset_img.write_bytes(b"\x89PNG\r\n\x1a\n")
    snap_attachment = {"type": "image", "file_path": str(cafe_img.resolve()), "caption": "窗外刚下起小雨"}

    async def _run() -> None:
        try:
            # 1. Direct scheduler call with attachments.
            res1 = await scheduler.send_proactive_outreach(
                umo="qq:group:1001",
                group_id="1001",
                persona_id="mika",
                text="刚路过街角咖啡馆，拍了张窗外小雨。",
                reason="world_snapshot",
                attachments=[snap_attachment],
            )
            assert res1["sent"] is True
            assert res1["attachments"] == [snap_attachment]

            # 2. HTTP API dispatch forwarding attachments (and ignoring non-dict junk items).
            status, res2 = await host.dispatch_http(
                "POST",
                "/api/dynamics/core/outreach/dispatch",
                body={
                    "umo": "qq:group:1001",
                    "group_id": "1001",
                    "persona_id": "mika",
                    "text": "晚霞挺好看的，顺手分享一下。",
                    "reason": "world_snapshot_api",
                    "attachments": [{"type": "image", "file_path": str(sunset_img.resolve())}, "ignored_string"],
                },
            )
            assert status == 200
            assert res2["sent"] is True
            assert res2["attachments"] == [{"type": "image", "file_path": str(sunset_img.resolve())}]
        finally:
            await scheduler.close()
            store.close()

    asyncio.run(_run())

    assert seen_drafts == [
        [snap_attachment],
        [{"type": "image", "file_path": str(sunset_img.resolve())}],
    ]
    assert len(sent_segments) >= 4
    # Text and image attachments are delivered as separate bubbles.
    assert sent_segments[0][2].strip() != "" and sent_segments[0][3]["attachments"] == []
    assert sent_segments[1][2] == "" and sent_segments[1][3]["attachments"] == [snap_attachment]
    assert sent_segments[1][3].get("attachment_only") is True
    assert sent_segments[-2][2].strip() != "" and sent_segments[-2][3]["attachments"] == []
    assert sent_segments[-1][2] == "" and sent_segments[-1][3]["attachments"] == [{"type": "image", "file_path": str(sunset_img.resolve())}]
    assert sent_segments[-1][3].get("attachment_only") is True
    assert len(sent_events) == 2
    assert sent_events[0].metadata["attachments"] == [snap_attachment]
    assert sent_events[1].metadata["attachments"] == [{"type": "image", "file_path": str(sunset_img.resolve())}]
