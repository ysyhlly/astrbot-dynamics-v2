from __future__ import annotations

import asyncio

from chat_dynamics.sdk.gateway import LLMGateway
from chat_dynamics.sdk.types import ReplyContext
from chat_dynamics.services.budget import AgentBudgetScheduler
from chat_dynamics.services.debounce import DebounceBuffer
from chat_dynamics.services.host_adapter import build_reply_inputs


def test_build_reply_inputs_splits_static_system_and_dynamic_user_blocks() -> None:
    ctx1 = ReplyContext(umo="u1", group_id="g1", persona_id="p1", trigger_text="你好", sender_name="Alice")
    ctx1.add_block("dynamics_goal", "turn1 goal: brief")
    ctx1.add_block("dynamics_style", "固定群聊风格")
    ctx1.add_block("world_card", "固定角色卡")
    ctx1.add_block("visual_stickers", "动态候选表情包 A")
    ctx1.add_block("memory", "turn1 recalled memory A")
    ctx1.add_block("worldbook", "turn1 matched lore A")
    ctx1.system_blocks.append("untagged dynamic hint A")

    ctx2 = ReplyContext(umo="u1", group_id="g1", persona_id="p1", trigger_text="晚饭吃啥", sender_name="Bob")
    ctx2.add_block("dynamics_goal", "turn2 goal: playful")
    ctx2.add_block("dynamics_style", "固定群聊风格")
    ctx2.add_block("world_card", "固定角色卡")
    ctx2.add_block("visual_stickers", "动态候选表情包 B")
    ctx2.add_block("memory", "turn2 recalled memory B")
    ctx2.add_block("member_impression", "Bob likes BBQ")
    ctx2.system_blocks.append("untagged dynamic hint B")

    sys1, user1 = build_reply_inputs(ctx1, persona_prompt="基础人设")
    sys2, user2 = build_reply_inputs(ctx2, persona_prompt="基础人设")

    assert sys1 == sys2
    assert "基础人设" in sys1
    assert "[dynamics_style]" in sys1
    assert "[world_card]" in sys1
    assert "[visual_stickers]" not in sys1
    assert "untagged dynamic hint" not in sys1
    assert "[dynamics_goal]" not in sys1
    assert "[memory]" not in sys1
    assert "[visual_stickers]" in user1
    assert "untagged dynamic hint A" in user1
    assert "[dynamics_goal]" in user1
    assert "[memory]" in user1
    assert "[worldbook]" in user1
    assert "[member_impression]" in user2


def test_gateway_background_respects_budget_reply_reserve() -> None:
    async def _run() -> None:
        budget = AgentBudgetScheduler(capacity=1, reply_reserve=1)
        budget.configure(capacity=2)
        assert budget.reply_reserve == 1
        assert budget.background_capacity == 1

        gw = LLMGateway(concurrency_limit=2)
        gw.bind_budget(budget)
        assert gw.stats()["bg_workers"] == 1

        bg_started = asyncio.Event()
        bg_release = asyncio.Event()

        async def slow_bg() -> None:
            bg_started.set()
            await bg_release.wait()

        assert gw.submit_background(slow_bg, name="memory:extract", plugin_id="dynamics_memory")
        await asyncio.wait_for(bg_started.wait(), timeout=2.0)

        reply_ran = False

        async def fast_reply() -> str:
            nonlocal reply_ran
            reply_ran = True
            return "ok"

        res = await budget.run("reply", fast_reply, provider_id="openai/Qwen4-35B-A3B", acquire_timeout=1.0)
        assert res == "ok" and reply_ran

        bg_release.set()
        await gw.shutdown()

    asyncio.run(_run())


def test_debounce_followup_message_never_cancels_inflight_reply() -> None:
    async def _run() -> None:
        buf = DebounceBuffer(base_cooldown=0.05, extended_cooldown=0.1, max_cap=0.5, direct_tail_seconds=0.05)
        turn1_started = asyncio.Event()
        turn1_release = asyncio.Event()
        turn2_done = asyncio.Event()
        completed: list[str] = []
        cancelled = False

        async def on_flush(res) -> None:
            nonlocal cancelled
            await buf.set_umo_busy(res.umo, True)
            try:
                if res.consolidated_text == "第一条消息":
                    turn1_started.set()
                    try:
                        await asyncio.wait_for(turn1_release.wait(), timeout=2.0)
                    except asyncio.CancelledError:
                        cancelled = True
                        raise
                    completed.append(res.consolidated_text)
                else:
                    completed.append(res.consolidated_text)
                    turn2_done.set()
            finally:
                await buf.set_umo_busy(res.umo, False)

        await buf.ingest(umo="u1", user_id="a", text="第一条消息", event=None, on_flush=on_flush, room_batch=True)
        await asyncio.wait_for(turn1_started.wait(), timeout=1.0)

        # Follow-up message arrives while Turn 1 is actively generating a reply.
        await buf.ingest(umo="u1", user_id="a", text="[图片]", event=None, on_flush=on_flush, room_batch=True)
        await asyncio.sleep(0.05)
        turn1_release.set()

        await asyncio.wait_for(turn2_done.wait(), timeout=1.0)
        assert not cancelled
        assert completed == ["第一条消息", "[图片]"]
        await buf.close()

    asyncio.run(_run())


def test_single_concurrency_preempts_background_and_requeues_for_foreground() -> None:
    async def _run() -> None:
        budget = AgentBudgetScheduler(capacity=1, bg_idle_grace_seconds=0.08)
        gw = LLMGateway(concurrency_limit=1)
        gw.bind_budget(budget)

        bg_started = asyncio.Event()
        bg_completed = asyncio.Event()
        attempts = 0

        async def slow_bg() -> None:
            nonlocal attempts
            attempts += 1
            bg_started.set()
            if attempts == 1:
                await asyncio.sleep(5.0)
            bg_completed.set()

        assert gw.submit_background(slow_bg, name="memory-extract:u1", plugin_id="dynamics_memory")
        await asyncio.wait_for(bg_started.wait(), timeout=2.0)

        # Foreground reply arrives under capacity=1: must preempt background immediately.
        async def fast_reply() -> str:
            return "foreground-ok"

        res = await budget.run("reply", fast_reply, provider_id="openai/Qwen4-35B-A3B", acquire_timeout=1.0)
        assert res == "foreground-ok"
        assert budget.snapshot()["preempted"] == 1
        assert gw.stats()["errors"] == 0

        # Background task must be re-queued and complete once foreground idle grace elapses.
        await asyncio.wait_for(bg_completed.wait(), timeout=2.0)
        assert attempts == 2
        await gw.shutdown()

    asyncio.run(_run())
