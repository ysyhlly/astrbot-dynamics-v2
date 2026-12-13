"""Unit & contract tests for Core dialogue scheduling algorithms (debounce, DAG, decider, pacer, budget)."""

from __future__ import annotations

import asyncio
import json

import pytest

from chat_dynamics.models import DecisionInput, GroupChatMode, RoomTelemetrics, RoutingResult
from chat_dynamics.sdk import LLMGateway
from chat_dynamics.services import (
    AgentBudgetScheduler,
    BudgetBusyError,
    BuiltinPacer,
    BuiltinParticipationDecider,
    ConversationDAG,
    ConversationRouter,
    DebounceBuffer,
    IncompletenessDetector,
    StyleShaper,
    VibeAnalyzer,
    build_decision_questions,
    parse_decision_answers,
)


def test_incompleteness_detector_bilingual_and_syntax() -> None:
    det = IncompletenessDetector()
    assert det.is_incomplete("我觉得这件事但是") is True
    assert det.is_incomplete("I wanted to ask because") is True
    assert det.is_incomplete("先看这段代码 ```python\nprint(1)") is True
    assert det.is_incomplete("这个方案（还没写完") is True
    assert det.is_incomplete("等一下") is True
    assert det.is_incomplete("好的") is False
    assert det.is_incomplete("ok") is False
    assert det.is_incomplete("然后呢？") is False


def test_debounce_merges_bursts_stretches_incomplete_and_splits_topic_shift() -> None:
    async def run() -> None:
        flushed = []

        async def on_flush(res) -> None:
            flushed.append(res)

        buf = DebounceBuffer(base_cooldown=0.08, extended_cooldown=0.16, max_cap=0.5)
        try:
            await buf.ingest("u1", "alice", "我刚才想说因为", None, on_flush, msg_id="m1")
            await asyncio.sleep(0.05)
            # Still open because trailing conjunction stretched window to 0.16s.
            assert len(flushed) == 0
            await buf.ingest("u1", "alice", "今天服务器有点慢。", None, on_flush, msg_id="m2")
            await asyncio.sleep(0.14)
            assert len(flushed) == 1
            assert "我刚才想说因为\n今天服务器有点慢。" == flushed[0].consolidated_text
            assert flushed[0].was_extended is True
            assert flushed[0].message_count == 2

            # Explicit topic shift separates the buffered turn cleanly.
            await buf.ingest("u1", "alice", "第一件事先记着", None, on_flush, msg_id="m3")
            await buf.ingest("u1", "alice", "换个话题，晚饭吃啥？", None, on_flush, msg_id="m4", immediate=True)
            await asyncio.sleep(0.05)
            assert len(flushed) == 3
            texts = {r.consolidated_text for r in flushed[1:]}
            assert "第一件事先记着" in texts
            assert "换个话题，晚饭吃啥？" in texts
        finally:
            await buf.close()

    asyncio.run(run())


def test_conversation_dag_out_of_order_cycle_and_causality_guards() -> None:
    dag = ConversationDAG("umo:1", max_nodes=20)
    # Child arrives before quoted parent -> reconciled once parent arrives.
    child = dag.add_message(msg_id="m2", user_id="bob", sender_name="Bob", text="同意", timestamp=102.0, reply_to_id="m1")
    parent = dag.add_message(msg_id="m1", user_id="alice", sender_name="Alice", text="去吃火锅吗", timestamp=100.0)
    assert "m1" in child.parent_ids
    assert child.thread_id == parent.thread_id

    # Idempotent re-delivery does not duplicate node.
    assert dag.add_message(msg_id="m1", user_id="alice", sender_name="Alice", text="dup", timestamp=100.0) is parent

    # Causal inversion rejected.
    m3 = dag.add_message(msg_id="m3", user_id="carol", sender_name="Carol", text="我也去", timestamp=105.0)
    assert dag.link_inferred_reply("m1", "m3", confidence=0.9) is False
    # Valid inferred reply adopts thread.
    assert dag.link_inferred_reply("m3", "m2", confidence=0.85) is True
    assert m3.thread_id == parent.thread_id
    # Explicit platform reply cannot be overridden by inferred edge.
    assert dag.link_inferred_reply("m2", "m3", confidence=0.9) is False
    # Cycle rejected.
    assert dag.link_inferred_reply("m1", "m2", confidence=0.9) is False


def test_vibe_analyzer_schmitt_hysteresis() -> None:
    vibe = VibeAnalyzer(window_seconds=60.0)
    now = 1000.0
    for i in range(14):
        vibe.record_message("g1", "哈哈太草了😂", timestamp=now - 20 + i, user_id=f"u{i % 3}")
    assert vibe.get_mode("g1", now=now) == GroupChatMode.FAST_BANTER

    # Drop to 8 MPM (still above fast_banter_exit_mpm=7.0) -> stays FAST_BANTER due to hysteresis.
    vibe.reset_session("g2")
    for i in range(14):
        vibe.record_message("g2", "666 😂", timestamp=now - 55 + i * 2, user_id="u1")
    assert vibe.get_mode("g2", now=now) == GroupChatMode.FAST_BANTER
    # Advance time so 8 messages remain in window.
    assert vibe.get_mode("g2", now=now + 14) == GroupChatMode.FAST_BANTER
    # Advance further until < 3 MPM -> CHILL_FADE.
    assert vibe.get_mode("g2", now=now + 55) == GroupChatMode.CHILL_FADE


def test_router_switchable_rerank_and_llm_attribution() -> None:
    async def run() -> None:
        dag = ConversationDAG("umo:route")
        n1 = dag.add_message(msg_id="m1", user_id="u1", sender_name="A", text="Python asyncio 协程怎么取消", timestamp=100.0)
        dag.assign_topic(n1, "t_python")
        n2 = dag.add_message(msg_id="m2", user_id="u2", sender_name="B", text="今晚团建吃火锅还是烤肉", timestamp=101.0)
        dag.assign_topic(n2, "t_dinner")
        n3 = dag.add_message(msg_id="m3", user_id="u3", sender_name="C", text="用 cancel 之后记得 await 一下", timestamp=105.0)

        router = ConversationRouter()
        base, candidates, history = router.route_deterministic(dag, n3, bot_id="bot")
        assert len(candidates) == 2

        gw = LLMGateway()

        async def mock_rerank(_q: str, _docs: list[str], **_kw):
            # Candidates are sorted newest first: t_dinner (0), t_python (1).
            idx_python = next(i for i, c in enumerate(candidates) if c["id"] == "t_python")
            return [{"index": idx_python, "relevance_score": 0.91}, {"index": 1 - idx_python, "relevance_score": 0.12}]

        async def mock_chat(_prompt: str, **_kw) -> str:
            return json.dumps(
                {
                    "topic": "t_python",
                    "topic_confidence": 0.88,
                    "recipients": ["u1"],
                    "recipient_status": "MATCH",
                    "recipient_confidence": 0.86,
                }
            )

        gw.bind_rerank(mock_rerank)
        gw.bind_chat(mock_chat)

        r_rerank = await router.attribute_out_of_lock(
            base=base, text=n3.text, author_id="u3", bot_id="bot",
            candidates=candidates, history=history, backend="rerank", llm=gw,
        )
        assert r_rerank.topic_id == "t_python"
        assert r_rerank.backend_used == "rerank"

        r_llm = await router.attribute_out_of_lock(
            base=base, text=n3.text, author_id="u3", bot_id="bot",
            candidates=candidates, history=history, backend="llm", llm=gw,
        )
        assert r_llm.topic_id == "t_python"
        assert r_llm.addressee_ids == ("u1",)
        assert r_llm.backend_used == "llm"

        forwarded = dag.add_message(
            msg_id="m4", user_id="u3", sender_name="C", text="@B 把票留着", timestamp=109.0,
            mentioned_users=["u2"],
        )
        explicit, candidates, history = router.route_deterministic(dag, forwarded, bot_id="bot")
        strict = await router.attribute_out_of_lock(
            base=explicit, text=forwarded.text, author_id="u3", bot_id="bot",
            candidates=candidates, history=history, backend="llm", llm=gw,
        )
        assert strict.backend_used == "llm"
        assert strict.addressee_ids == ("u2",)
        assert strict.addressee_confidence == 1.0

    asyncio.run(run())


def _make_valid_answers(join: float = 0.88, action: str = "reply") -> dict:
    action_probs = {k: (0.85 if k == action else 0.0375) for k in ("ignore", "acknowledge", "clarify", "reply", "close")}
    state_probs = {k: (0.85 if k == "casual" else 0.03) for k in ("observing", "casual", "focused", "supportive", "playful", "disengaging")}
    len_probs = {"brief": 0.1, "normal": 0.8, "detailed": 0.1}
    reason_probs = {
        k: (0.86 if k == "open_group_topic" else 0.02)
        for k in (
            "addressed_request", "addressed_question", "ongoing_thread", "open_group_topic",
            "social_signal", "other_recipient", "boundary_or_sensitive", "low_value_chatter",
        )
    }
    return {
        "join": {"type": "noul", "noul": join},
        "action": {"type": "choice", "choice": action, "confidence": 0.85, "probabilities": action_probs},
        "state": {"type": "choice", "choice": "casual", "confidence": 0.85, "probabilities": state_probs},
        "length": {"type": "choice", "choice": "normal", "confidence": 0.80, "probabilities": len_probs},
        "reason": {"type": "choice", "choice": "open_group_topic", "confidence": 0.86, "probabilities": reason_probs},
    }


def test_decider_closed_vocabulary_and_jev_llm_switching() -> None:
    questions = build_decision_questions()
    valid_raw = json.dumps({"answers": _make_valid_answers()})
    parsed = parse_decision_answers(valid_raw, questions)
    assert parsed["action"]["choice"] == "reply"

    # Reject malformed/missing keys cleanly.
    with pytest.raises(ValueError):
        parse_decision_answers('{"answers":{"join":{"type":"noul","noul":0.5}}}', questions)

    async def run() -> None:
        gw = LLMGateway()

        async def mock_chat(_p: str, **_kw) -> str:
            return valid_raw

        gw.bind_chat(mock_chat)
        decider = BuiltinParticipationDecider(gw, backend="llm")

        inp = DecisionInput(
            umo="u:1", group_id="g1", user_id="u1", sender_name="Alice",
            text="大家觉得周末去哪玩比较好？", msg_id="m1", persona_id="p1",
            vibe_mode=GroupChatMode.FAST_BANTER, telemetrics=RoomTelemetrics(mpm=10.0),
            routing=RoutingResult(), presence_knob="sensible",
        )
        res_llm = await decider.decide(inp)
        assert res_llm.should_reply is True
        assert res_llm.backend == "builtin:llm"

        # Switch to Jev backend.
        async def mock_jev(_state, _qs):
            return _make_valid_answers(join=0.2, action="ignore")

        decider.configure(backend="jev")
        decider.bind_jev_evaluator(mock_jev)
        res_jev = await decider.decide(inp)
        assert res_jev.should_reply is False
        assert res_jev.backend == "builtin:jev"

        # Ghost mode blocks ambient without calling model.
        inp_ghost = DecisionInput(
            umo="u:1", group_id="g1", user_id="u1", sender_name="Alice",
            text="随便聊聊", msg_id="m2", persona_id="p1",
            vibe_mode=GroupChatMode.CHILL_FADE, telemetrics=RoomTelemetrics(),
            routing=RoutingResult(), presence_knob="ghost",
        )
        res_ghost = await decider.decide(inp_ghost)
        assert res_ghost.should_reply is False
        assert res_ghost.backend == "builtin:ghost"

        # Explicit @bot fast-paths directly to reply.
        inp_at = DecisionInput(
            umo="u:1", group_id="g1", user_id="u1", sender_name="Alice",
            text="帮我看看这个报错？", msg_id="m3", persona_id="p1",
            vibe_mode=GroupChatMode.SERIOUS_INQUIRY, telemetrics=RoomTelemetrics(),
            routing=RoutingResult(explicit_mention=True, bot_is_addressee=True),
            explicit_mention=True, presence_knob="ghost",
        )
        res_at = await decider.decide(inp_at)
        assert res_at.should_reply is True
        assert res_at.backend == "builtin:direct"

    asyncio.run(run())


def test_pacer_style_shaping_segmentation_and_latency_subtraction() -> None:
    shaper = StyleShaper()
    cleaned = shaper.adapt("**好主意**，我们用 `asyncio.gather` 试试。希望这个回答能帮到你！", GroupChatMode.FAST_BANTER)
    assert "希望这个回答" not in cleaned
    assert "`asyncio.gather`" in cleaned
    assert "**" not in cleaned

    pacer = BuiltinPacer()
    plan = pacer(
        text="第一句聊一下背景情况吧！第二句补充一点具体细节给你参考。第三句咱们看看效果怎么样。",
        mode=GroupChatMode.FAST_BANTER,
        input_text="怎么弄",
        mpm=14.0,
        elapsed_gen_seconds=0.0,
    )
    assert len(plan.segments) >= 2
    assert plan.segments[0].delay_seconds > 0

    # Slow LLM call waives opening floor by default (0.0s), while legacy waive=False preserves ~0.6-1.0s floor.
    plan_slow = pacer(
        text="收到啦，我马上看看。",
        mode=GroupChatMode.CHILL_FADE,
        elapsed_gen_seconds=10.0,
    )
    assert plan_slow.segments[0].delay_seconds == 0.0
    assert plan_slow.segments[0].delay_seconds < plan.segments[0].delay_seconds

    legacy_pacer = BuiltinPacer(waive_floor_on_slow_gen=False)
    plan_legacy_slow = legacy_pacer(
        text="收到啦，我马上看看。",
        mode=GroupChatMode.CHILL_FADE,
        elapsed_gen_seconds=10.0,
    )
    assert 0.6 <= plan_legacy_slow.segments[0].delay_seconds <= 1.0
    assert plan_legacy_slow.segments[0].delay_seconds < plan.segments[0].delay_seconds

    zero_pacer = BuiltinPacer(base_thinking_delay=0.0, min_typing_delay=0.0)
    plan_zero = zero_pacer(text="收到啦，我马上看看。", mode=GroupChatMode.CHILL_FADE, elapsed_gen_seconds=10.0)
    assert plan_zero.segments[0].delay_seconds == 0.0

    # Code blocks are preserved intact without fragmenting.
    code_plan = pacer(text="```python\ndef hi():\n    return 1\n```", mode=GroupChatMode.SERIOUS_INQUIRY)
    assert len(code_plan.segments) == 1
    assert "def hi():" in code_plan.segments[0].text


def test_agent_budget_priority_queue_and_circuit_breaker() -> None:
    async def run() -> None:
        budget = AgentBudgetScheduler(capacity=2, reply_reserve=1, max_queue=2, circuit_threshold=2, circuit_base_cooldown=1.0)
        order: list[str] = []
        gate = asyncio.Event()

        async def hold_bg() -> str:
            order.append("bg1_start")
            await gate.wait()
            return "ok"

        async def fast_reply() -> str:
            order.append("reply_run")
            return "reply_ok"

        t_bg = asyncio.create_task(budget.run("background", hold_bg, provider_id="p1"))
        await asyncio.sleep(0.02)
        # Background takes 1 slot, reply reserve ensures interactive reply enters immediately!
        assert await budget.run("reply", fast_reply, provider_id="p1") == "reply_ok"
        gate.set()
        await t_bg
        assert order == ["bg1_start", "reply_run"]

        # Circuit breaker trips after 2 consecutive upstream failures.
        async def boom() -> None:
            raise RuntimeError("503 upstream down")

        for _ in range(2):
            with pytest.raises(RuntimeError):
                await budget.run("reply", boom, provider_id="bad_prov")
        assert budget.is_circuit_open("bad_prov") is True
        with pytest.raises(BudgetBusyError):
            await budget.run("reply", fast_reply, provider_id="bad_prov")
        assert budget.snapshot()["circuit_skips"] == 1

    asyncio.run(run())


def test_host_jev_binding_native_decision_provider_non_empty_state_and_fallback(monkeypatch, caplog) -> None:
    """Regression test for System One HTTP 400 fix: native DecisionProvider.ask, non-empty state, fallback, redaction."""
    import logging
    import sys
    import types
    from dataclasses import dataclass

    from chat_dynamics.models import CoreConfig
    from chat_dynamics.services.admin_ops import list_host_providers
    from chat_dynamics.services.decider import sanitize_error_detail
    from chat_dynamics.services.host_adapter import bind_host_jev_evaluator

    @dataclass
    class DecisionBooleanQuestion:
        instructions: str

    @dataclass
    class DecisionChoiceQuestion:
        instructions: str
        criteria: dict[str, str]

    @dataclass
    class DecisionScoreQuestion:
        instructions: str
        criteria: list[str]

    @dataclass
    class DecisionBooleanAnswer:
        probability: float

    @dataclass
    class DecisionChoiceAnswer:
        choice: str
        probability: float
        probabilities: dict[str, float]
        confidence: float

    @dataclass
    class DecisionScoreAnswer:
        score: float
        legend: dict[str, str]
        probabilities: dict[str, float]
        confidence: float

    # Stub AstrBot native DecisionProvider entities so conversion uses exact AstrBot classes.
    entities_mod = types.ModuleType("astrbot.core.provider.entities")
    entities_mod.DecisionBooleanQuestion = DecisionBooleanQuestion  # type: ignore[attr-defined]
    entities_mod.DecisionChoiceQuestion = DecisionChoiceQuestion  # type: ignore[attr-defined]
    entities_mod.DecisionScoreQuestion = DecisionScoreQuestion  # type: ignore[attr-defined]
    entities_mod.DecisionBooleanAnswer = DecisionBooleanAnswer  # type: ignore[attr-defined]
    entities_mod.DecisionChoiceAnswer = DecisionChoiceAnswer  # type: ignore[attr-defined]
    entities_mod.DecisionScoreAnswer = DecisionScoreAnswer  # type: ignore[attr-defined]
    prov_pkg = types.ModuleType("astrbot.core.provider")
    prov_pkg.entities = entities_mod  # type: ignore[attr-defined]
    core_pkg = types.ModuleType("astrbot.core")
    core_pkg.provider = prov_pkg  # type: ignore[attr-defined]
    root_pkg = types.ModuleType("astrbot")
    root_pkg.core = core_pkg  # type: ignore[attr-defined]
    for name, mod in [
        ("astrbot", root_pkg),
        ("astrbot.core", core_pkg),
        ("astrbot.core.provider", prov_pkg),
        ("astrbot.core.provider.entities", entities_mod),
    ]:
        monkeypatch.setitem(sys.modules, name, mod)

    ask_calls: list[dict] = []

    class FakeSystemOneDecisionProvider:
        id = "typesafe_decision"
        model_name = "decision-model-preview"
        provider_config = {"id": "typesafe_decision", "enable": True}

        async def ask(self, questions, state, request_max_retries=0):
            # Mirror live Qianwen System One HTTP 400 validation: empty state MUST be rejected!
            assert state and isinstance(state, dict) and len(state) > 0, "state must not be empty"
            ask_calls.append({"questions": questions, "state": state, "retries": request_max_retries})
            assert isinstance(questions["join"], DecisionBooleanQuestion)
            assert isinstance(questions["action"], DecisionChoiceQuestion)
            if "completion" in questions:
                assert isinstance(questions["completion"], DecisionChoiceQuestion)
            if "warmth" in questions:
                assert isinstance(questions["warmth"], DecisionScoreQuestion)
            ans: dict[str, object] = {
                "join": DecisionBooleanAnswer(probability=0.91),
                "action": DecisionChoiceAnswer(
                    choice="reply",
                    probability=0.85,
                    probabilities={k: (0.85 if k == "reply" else 0.0375) for k in questions["action"].criteria},
                    confidence=0.85,
                ),
                "state": DecisionChoiceAnswer(
                    choice="casual",
                    probability=0.85,
                    probabilities={k: (0.85 if k == "casual" else 0.03) for k in questions["state"].criteria},
                    confidence=0.85,
                ),
                "length": DecisionChoiceAnswer(
                    choice="normal",
                    probability=0.80,
                    probabilities={"brief": 0.1, "normal": 0.8, "detailed": 0.1},
                    confidence=0.80,
                ),
                "reason": DecisionChoiceAnswer(
                    choice="open_group_topic",
                    probability=0.86,
                    probabilities={k: (0.86 if k == "open_group_topic" else 0.02) for k in questions["reason"].criteria},
                    confidence=0.86,
                ),
            }
            if "completion" in questions:
                ans["completion"] = DecisionChoiceAnswer(
                    choice="complete",
                    probability=0.92,
                    probabilities={"complete": 0.92, "wait": 0.08},
                    confidence=0.92,
                )
            if "warmth" in questions:
                ans["warmth"] = DecisionScoreAnswer(
                    score=1.5,
                    legend={"0": "cold", "1": "neutral", "2": "warm"},
                    probabilities={"0": 0.1, "1": 0.4, "2": 0.5},
                    confidence=0.82,
                )
            return ans

    decision_inst = FakeSystemOneDecisionProvider()

    class FakeContext:
        provider_manager = type(
            "ProvMgr",
            (),
            {
                "curr_decision_provider_inst": None,
                "decision_provider_insts": [decision_inst],
            },
        )()

        def get_provider_by_id(self, pid: str):
            # Simulate removed legacy 'systemone' ID returning None.
            return decision_inst if pid == "typesafe_decision" else None

        def get_all_providers(self):
            return []

        def get_all_embedding_providers(self):
            return []

        def get_all_rerank_providers(self):
            return []

    async def run() -> None:
        ctx = FakeContext()
        llm_called = {"count": 0}
        gw = LLMGateway()

        async def fail_if_chat_called(_p: str, **_kw) -> str:
            llm_called["count"] += 1
            raise AssertionError("llm_generate must not be invoked for Jev DecisionProvider!")

        gw.bind_chat(fail_if_chat_called)

        # Configured with removed ID 'systemone' -> must fall back cleanly to decision_provider_insts[0].
        cfg = CoreConfig(participation_backend="jev", decision_provider="systemone")
        decider = BuiltinParticipationDecider(gw, backend="jev", decision_provider="systemone")
        bind_host_jev_evaluator(ctx, decider, lambda: cfg)

        # 1. End-to-end decision uses native DecisionProvider.ask() with request_max_retries=0.
        inp = DecisionInput(
            umo="qq:g1", group_id="g1", user_id="u1", sender_name="Alice",
            text="大家周末打算去哪儿玩？", msg_id="m1", persona_id="p1",
            vibe_mode=GroupChatMode.FAST_BANTER, telemetrics=RoomTelemetrics(mpm=8.0),
            routing=RoutingResult(), presence_knob="sensible",
        )
        res = await decider.decide(inp)
        assert res.should_reply is True
        assert res.backend == "builtin:jev"
        assert res.action == "reply"
        assert llm_called["count"] == 0
        assert len(ask_calls) == 1
        assert ask_calls[0]["retries"] == 0

        # 2. Direct invocation with empty state ({}) automatically supplies non-empty {"status": "check"} + score support.
        qs_with_score = {
            **build_decision_questions(),
            "warmth": {"type": "score", "instructions": "How warm?", "criteria": ["cold", "neutral", "warm"]},
        }
        assert decider._jev_evaluator is not None
        direct_ans = await decider._jev_evaluator({}, qs_with_score)
        assert direct_ans is not None
        assert ask_calls[1]["state"] == {"status": "check"}
        assert direct_ans["warmth"]["type"] == "score" and direct_ans["warmth"]["score"] == 1.5

        # 3. list_host_providers exposes AstrBot native decision providers too.
        listed = list_host_providers(ctx)
        assert listed["decision"] == [
            {
                "id": "typesafe_decision",
                "model": "decision-model-preview",
                "type": "decision",
                "label": "typesafe_decision · decision-model-preview",
            }
        ]

        # 4. On upstream HTTP 400 with embedded credentials, decider fails conservatively, never calls llm_generate,
        #    and logs a concise warning with secrets redacted.
        async def boom_jev(_state, _qs):
            raise RuntimeError(
                'HTTP 400 {"code":"InvalidParameter","message":"state must not be empty"} '
                "Authorization: Bearer sk-live-secret-1234567890 api_key=topsecret999"
            )

        decider.bind_jev_evaluator(boom_jev)
        with caplog.at_level(logging.WARNING, logger="chat_dynamics.decider"):
            fallback = await decider.decide(inp)
        assert fallback.should_reply is False
        assert fallback.backend == "builtin:fallback"
        assert llm_called["count"] == 0
        joined_logs = " ".join(r.getMessage() for r in caplog.records)
        assert "HTTP 400" in joined_logs
        assert "sk-live-secret-1234567890" not in joined_logs
        assert "topsecret999" not in joined_logs
        assert "[REDACTED]" in joined_logs

        # Also verify sanitize_error_detail truncates overly long error bodies cleanly.
        long_err = RuntimeError("HTTP 400 " + ("x" * 500))
        sanitized = sanitize_error_detail(long_err, max_len=80)
        assert len(sanitized) <= 80 and sanitized.endswith("...")

        # 5. Catalog-style provider exposing `.systemone_evaluate(state=..., questions=...)` is invoked directly.
        eval_calls: list[dict] = []

        class FakeCatalogSystemOneProvider:
            id = "catalog_sysone"
            is_systemone_provider = True

            async def systemone_evaluate(self, *, state, questions):
                assert state and len(state) > 0
                eval_calls.append({"state": state, "questions": questions})
                return {"answers": _make_valid_answers(join=0.89, action="reply")}

        cat_prov = FakeCatalogSystemOneProvider()
        cat_ctx = type(
            "CatCtx",
            (),
            {"get_provider_by_id": lambda _s, pid: cat_prov if pid == "catalog_sysone" else None},
        )()
        cat_cfg = CoreConfig(participation_backend="jev", decision_provider="catalog_sysone")
        cat_decider = BuiltinParticipationDecider(gw, backend="jev", decision_provider="catalog_sysone")
        bind_host_jev_evaluator(cat_ctx, cat_decider, lambda: cat_cfg)
        cat_res = await cat_decider.decide(inp)
        assert cat_res.should_reply is True and cat_res.backend == "builtin:jev"
        assert len(eval_calls) == 1

    asyncio.run(run())


def test_http_systemone_provider_tolerates_rounded_probabilities_and_records_usage(caplog) -> None:
    """Regression for Qianwen 2-decimal rounded probabilities (sum 0.98 / 1.01) bypassing AstrBot strict 1e-9 check."""
    import logging

    from chat_dynamics.models import CoreConfig
    from chat_dynamics.services.host_adapter import bind_host_jev_evaluator

    async def run() -> None:
        posted: list[dict] = []
        usage_events: list[dict] = []
        responses: list[tuple[int, dict | str]] = [
            # Case 1: Live Qianwen rounded response where action probs sum to 0.98 and reason sums to 1.01 -> ignore.
            (
                200,
                {
                    "answers": {
                        "join": {"type": "noul", "noul": 0.32},
                        "action": {
                            "type": "choice",
                            "choice": "ignore",
                            "confidence": 0.61,
                            "probabilities": {
                                "ignore": 0.68,
                                "acknowledge": 0.0,
                                "clarify": 0.0,
                                "reply": 0.30,
                                "close": 0.0,
                            },
                        },
                        "state": {
                            "type": "choice",
                            "choice": "observing",
                            "confidence": 0.87,
                            "probabilities": {
                                "observing": 0.87,
                                "casual": 0.12,
                                "focused": 0.0,
                                "supportive": 0.0,
                                "playful": 0.0,
                                "disengaging": 0.0,
                            },
                        },
                        "length": {
                            "type": "choice",
                            "choice": "brief",
                            "confidence": 0.90,
                            "probabilities": {"brief": 0.90, "normal": 0.09, "detailed": 0.0},
                        },
                        "reason": {
                            "type": "choice",
                            "choice": "low_value_chatter",
                            "confidence": 0.96,
                            "probabilities": {
                                "addressed_request": 0.01,
                                "addressed_question": 0.01,
                                "ongoing_thread": 0.01,
                                "open_group_topic": 0.01,
                                "social_signal": 0.01,
                                "other_recipient": 0.0,
                                "boundary_or_sensitive": 0.0,
                                "low_value_chatter": 0.96,
                            },
                        },
                    },
                    "usage": {"input_tokens": 681, "output_tokens": 24, "total_tokens": 705},
                },
            ),
            # Case 2: Rounded probabilities (sum 1.01) approving reply!
            (
                200,
                {
                    "answers": {
                        "join": {"type": "noul", "noul": 0.92},
                        "action": {
                            "type": "choice",
                            "choice": "reply",
                            "confidence": 0.89,
                            "probabilities": {
                                "ignore": 0.04,
                                "acknowledge": 0.03,
                                "clarify": 0.03,
                                "reply": 0.89,
                                "close": 0.02,
                            },
                        },
                        "state": {
                            "type": "choice",
                            "choice": "casual",
                            "confidence": 0.88,
                            "probabilities": {
                                "observing": 0.02,
                                "casual": 0.88,
                                "focused": 0.03,
                                "supportive": 0.02,
                                "playful": 0.02,
                                "disengaging": 0.01,
                            },
                        },
                        "length": {
                            "type": "choice",
                            "choice": "normal",
                            "confidence": 0.82,
                            "probabilities": {"brief": 0.09, "normal": 0.82, "detailed": 0.08},
                        },
                        "reason": {
                            "type": "choice",
                            "choice": "open_group_topic",
                            "confidence": 0.85,
                            "probabilities": {
                                "addressed_request": 0.02,
                                "addressed_question": 0.02,
                                "ongoing_thread": 0.03,
                                "open_group_topic": 0.85,
                                "social_signal": 0.03,
                                "other_recipient": 0.02,
                                "boundary_or_sensitive": 0.01,
                                "low_value_chatter": 0.01,
                            },
                        },
                    },
                    "usage": {"input_tokens": 512},
                },
            ),
            # Case 3: HTTP 400 error body with secret is logged concisely and redacted.
            (400, '{"code":"InvalidParameter","message":"bad request Bearer sk-secret-999999999"}'),
        ]

        class FakeHttpResponse:
            def __init__(self, status_code: int, body: dict | str) -> None:
                self.status_code = status_code
                self._body = body
                self.text = body if isinstance(body, str) else json.dumps(body)

            def json(self):
                return self._body

        class FakeHttpClient:
            async def post(self, url: str, *, json: dict):
                posted.append({"url": url, "json": json})
                code, body = responses.pop(0)
                return FakeHttpResponse(code, body)

        class FakeAstrBotHttpSystemOneProvider:
            id = "typesafe_decision"
            base_url = "https://token-plan.maas.qianwenaiapi.com/compatible-mode/v1/systemone"
            model = "decision-model-preview"
            client = FakeHttpClient()
            request_semaphore = asyncio.Semaphore(2)
            provider_config = {"id": "typesafe_decision", "enable": True}

            async def ask(self, *_args, **_kwargs):
                raise AssertionError("ask() should be bypassed for HTTP SystemOneDecisionProvider!")

        prov = FakeAstrBotHttpSystemOneProvider()
        ctx = type(
            "HttpCtx",
            (),
            {"get_provider_by_id": lambda _s, pid: prov if pid == "typesafe_decision" else None},
        )()
        gw = LLMGateway()
        cfg = CoreConfig(participation_backend="jev", decision_provider="typesafe_decision")
        decider = BuiltinParticipationDecider(gw, backend="jev", decision_provider="typesafe_decision")
        bind_host_jev_evaluator(ctx, decider, lambda: cfg, usage_recorder=usage_events.append)

        inp = DecisionInput(
            umo="qq:g2", group_id="g2", user_id="u1", sender_name="Alice",
            text="今天天气真不错，大家午饭准备吃啥？", msg_id="m10", persona_id="p1",
            vibe_mode=GroupChatMode.FAST_BANTER, telemetrics=RoomTelemetrics(mpm=9.0),
            routing=RoutingResult(), presence_knob="sensible",
        )

        # Case 1: 0.98 & 1.01 probability sums pass cleanly -> ignore via builtin:jev.
        r1 = await decider.decide(inp)
        assert r1.backend == "builtin:jev" and r1.should_reply is False and r1.action == "ignore"
        assert posted[0]["url"] == prov.base_url
        assert posted[0]["json"]["model"] == "decision-model-preview"
        assert posted[0]["json"]["state"]
        assert usage_events[0]["prompt_tokens"] == 681 and usage_events[0]["call_type"] == "decision"

        # Case 2: 1.01 probability sum passes cleanly -> reply via builtin:jev.
        r2 = await decider.decide(inp)
        assert r2.backend == "builtin:jev" and r2.should_reply is True and r2.action == "reply"
        assert usage_events[1]["prompt_tokens"] == 512 and usage_events[1]["total_tokens"] == 512

        # Case 3: HTTP 400 fails conservatively and redacts secret token in WARNING log.
        with caplog.at_level(logging.WARNING, logger="chat_dynamics.decider"):
            r3 = await decider.decide(inp)
        assert r3.backend == "builtin:fallback" and r3.should_reply is False
        msg = " ".join(rec.getMessage() for rec in caplog.records)
        assert "System One HTTP 400" in msg
        assert "sk-secret-999999999" not in msg
        assert "[REDACTED]" in msg

    asyncio.run(run())


def test_list_host_providers_all_five_pools_and_dedup() -> None:
    """Verify GET /api/dynamics/core/providers returns chat/decision/rerank/embedding/stt/all cleanly."""
    from chat_dynamics.services.admin_ops import list_host_providers

    class MetaProv:
        def __init__(self, pid: str, model: str = "", *, cfg: dict | None = None) -> None:
            self._pid = pid
            self._model = model
            self.provider_config = cfg or {"id": pid, "enable": True}

        def meta(self):
            return type("Meta", (), {"id": self._pid, "model": self._model})()

    class ConfigModelProv:
        def __init__(self, pid: str, cfg: dict) -> None:
            self.id = pid
            self.provider_config = cfg

    class GetModelProv:
        def __init__(self, pid: str, model: str) -> None:
            self.id = pid
            self._model = model

        def get_model(self) -> str:
            return self._model

    chat_1 = MetaProv("google_gemini/gemini-4-hydrogen", "gemini-4-hydrogen")
    chat_dup_bare = MetaProv("google_gemini/gemini-4-hydrogen", "")
    chat_2 = ConfigModelProv("cpa/grok-4.7-build-fast", {"id": "cpa/grok-4.7-build-fast", "model_config": {"model": "grok-4.7-build-fast"}})
    chat_disabled = ConfigModelProv("disabled_llm", {"id": "disabled_llm", "model": "old", "enable": False})
    dec_1 = ConfigModelProv("typesafe_decision", {"id": "typesafe_decision", "model": "decision-model-preview", "enable": True})
    rerank_1 = GetModelProv("qwr", "gte-rerank-v2")
    emb_1 = MetaProv("qw", "text-embedding-v4")
    stt_1 = GetModelProv("whisper_stt", "whisper-large-v3")

    ctx = type(
        "FullAstrBotCtx",
        (),
        {
            "get_all_providers": lambda _s: [chat_dup_bare],
            "get_all_embedding_providers": lambda _s: [emb_1],
            "get_all_rerank_providers": lambda _s: [rerank_1],
            "get_all_stt_providers": lambda _s: [],
            "provider_manager": type(
                "Mgr",
                (),
                {
                    "provider_insts": [chat_1, chat_2, chat_disabled],
                    "decision_provider_insts": [dec_1],
                    "curr_decision_provider_inst": dec_1,
                    "rerank_provider_insts": [rerank_1],
                    "embedding_provider_insts": [emb_1],
                    "stt_provider_insts": [stt_1],
                },
            )(),
        },
    )()

    res = list_host_providers(ctx)
    assert set(res) == {"chat", "decision", "rerank", "embedding", "stt", "all"}
    assert [p["id"] for p in res["chat"]] == ["google_gemini/gemini-4-hydrogen", "cpa/grok-4.7-build-fast"]
    assert res["chat"][0] == {
        "id": "google_gemini/gemini-4-hydrogen",
        "model": "gemini-4-hydrogen",
        "type": "chat",
        "label": "google_gemini/gemini-4-hydrogen · gemini-4-hydrogen",
    }
    assert res["decision"] == [
        {
            "id": "typesafe_decision",
            "model": "decision-model-preview",
            "type": "decision",
            "label": "typesafe_decision · decision-model-preview",
        }
    ]
    assert res["rerank"] == [{"id": "qwr", "model": "gte-rerank-v2", "type": "rerank", "label": "qwr · gte-rerank-v2"}]
    assert res["embedding"] == [{"id": "qw", "model": "text-embedding-v4", "type": "embedding", "label": "qw · text-embedding-v4"}]
    assert res["stt"] == [{"id": "whisper_stt", "model": "whisper-large-v3", "type": "stt", "label": "whisper_stt · whisper-large-v3"}]
    assert [p["id"] for p in res["all"]] == [
        "google_gemini/gemini-4-hydrogen",
        "cpa/grok-4.7-build-fast",
        "typesafe_decision",
        "qwr",
        "qw",
        "whisper_stt",
    ]
    assert list_host_providers(None) == {"chat": [], "decision": [], "rerank": [], "embedding": [], "stt": [], "all": []}
