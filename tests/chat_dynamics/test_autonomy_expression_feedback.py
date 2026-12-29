"""Exercise confirmed local Core deliveries, outcome settlement and subsequent drafting."""

import asyncio
import json

import pytest
from test_autonomy_life_link import Living
from test_autonomy_live_regressions import OTHER, PID, UMO, Scene

from chat_dynamics.sdk import TurnEvent
from chat_dynamics.sdk.member_preferences import MemberControls
from chat_dynamics.services import autonomy_feedback as feedback
from chat_dynamics.services import autonomy_life
from chat_dynamics.services.autonomy_decision import build_speak_prompt


def response(scene, row, text, *, uid="reader", offset=5, **kwargs):
    values = dict(umo=UMO, user_id=uid, sender_name="群友", created_at=row["sent_at"] + offset,
                  msg_id=f"r{offset}", reply_to_id="platform-1", trigger_text=text,
                  decision_json={"graph": {"persona_id": PID}})
    scene.core.record_decision_snapshot(**{**values, **kwargs})


@pytest.mark.parametrize(("reply", "kind", "strategy", "hint"), [
    ("我也懒得打卡，一天一遍好累", "followup", "share_detail", "具体的小细节"),
    ("你这样问好烦啊", "pushback", "reduce_pressure", "这次不要提问"),
    ("帮我查一下天气", "insufficient", "", ""),
    ("哈哈哈哈", "insufficient", "", ""),
    ("", "insufficient", "", ""),
])
def test_receipt_guides_only_the_next_same_room_persona_and_source(tmp_path, monkeypatch, reply, kind, strategy, hint):
    async def run():
        s = Scene(tmp_path)
        try:
            first = await s.run()
            row = s.svc.repo.pending_outcomes_for_umo(UMO)[0]
            assert not feedback.expression_strategy(s.core, PID, UMO, "spontaneous", s.now)
            if reply:
                response(s, row, reply)
            s.now = row["window_ends_at"] + 7200
            # Advance both Core's simulated heartbeat and World's lease clock together.
            monkeypatch.setattr("time.time", lambda: s.now)
            await s.svc._resolve_due_outcomes(s.now - 1)
            await s.svc._resolve_due_outcomes(s.now)
            result = s.svc.repo.get_cycle(first["cycle_id"])["feedback"]
            assert result["reaction"] == kind
            detail = s.core.fetchone("SELECT detail_json FROM autonomy_outcomes")["detail_json"]
            assert "reader" not in detail and (not reply or reply not in detail)
            if kind == "pushback":
                assert result["outcome"] == "ignored"
                assert s.svc.repo.quota(UMO, json.loads(detail)["day"])["ignore_streak"] == 1
            assert not feedback.expression_strategy(s.core, PID, OTHER, "spontaneous", s.now)
            assert not feedback.expression_strategy(s.core, "another", UMO, "spontaneous", s.now)
            assert not feedback.expression_strategy(s.core, PID, UMO, "reading", s.now)
            assert not feedback.expression_strategy(s.core, PID, UMO, "spontaneous", s.now + 15 * 86400)
            s.decision["new_thought"] = "咖啡加椰奶会不会太甜"
            s.draft = "咖啡里加椰奶，总觉得会甜过头"
            second = await s.run()
            assert second["action"] == "speak", second["reason"]
            assert second["decision"].get("expression_strategy", "") == strategy
            assert len(s.captured) == 2 and len(s.prompts) == 4
            assert not reply or all(reply not in text for _, text in s.prompts)
            if hint:
                assert hint in s.prompts[-1][1] and hint not in s.prompts[-2][1]
        finally:
            await s.close()

    asyncio.run(run())


def test_weak_misses_require_two_people_and_repeat_before_changing_angle(tmp_path):
    async def run():
        s = Scene(tmp_path)
        try:
            members = MemberControls(s.sched.handle, s.core)
            members.update(UMO, "hidden", {"remember": False})
            s.sched.runtime_tuning["peer_bot_ids"] = ["peer"]
            first = await s.run()
            row = s.svc.repo.pending_outcomes_for_umo(UMO)[0]
            response(s, row, "别发了", uid="peer")
            response(s, row, "我也懒得打卡", uid="hidden")
            response(s, row, "我也懒得打卡", decision_json={"graph": {"persona_id": "other"}})
            response(s, row, "我也懒得打卡", mentioned_ids=["third"])
            response(s, row, "我也懒得打卡", decision_json={"graph": {"at_all": True}})
            response(s, row, "地铁停运了", reply_to_id="", offset=30)
            response(s, row, "哪一站啊", reply_to_id="", offset=32)
            observed = feedback.attribute(s.core, row, first, peer_bots={"peer"}, hidden={"hidden"})
            assert observed["reaction"] == "insufficient"
            response(s, row, "通知说是全线", uid="second", reply_to_id="", offset=40)
            now = row["window_ends_at"] + 1
            await s.svc._resolve_due_outcomes(now)
            await s.svc._resolve_due_outcomes(now + 1)
            assert s.svc.repo.get_cycle(row["cycle_id"])["feedback"]["reaction"] == "cold"
            assert not feedback.expression_strategy(s.core, PID, UMO, "spontaneous", now)
            detail = json.loads(row["detail_json"])
            detail["platform_msg_ids"] = ["different"]
            s.svc.repo.add_outcome("earlier", UMO, "another", now - 90000, now - 89000, detail=detail)
            s.svc.repo.finish_outcome("earlier", "ignored", now=now - 89000, detail={"reaction": "cold"})
            assert feedback.expression_strategy(s.core, PID, UMO, "spontaneous", now) == "change_angle"
            response(s, row, "这个游戏不用打卡", uid="third", reply_to_id="", offset=60)
            observed = feedback.attribute(s.core, row, first, peer_bots={"peer"}, hidden={"hidden"})
            assert observed["reaction"] == "insufficient"
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("legacy", [True, False])
def test_late_stop_after_cycle_pruning_keeps_only_the_room_and_life_theme(tmp_path, legacy):
    async def run():
        s = Living(tmp_path)
        try:
            first = await s.run()
            ref = first["decision"]["action_result"]["intent_id"]
            s.decision = {"action": "speak", "group_id": "101", "intent_id": ref}
            s.draft = "花圃和菜畦都浇了水，感觉自己也该喝一口了。"
            s.now += 60
            await s.run()
            row = s.svc.repo.pending_outcomes_for_umo(UMO)[0]
            at = row["sent_at"] + 3 * 86400
            await s.svc._resolve_due_outcomes(at - 1)
            if legacy:
                s.core.execute("UPDATE autonomy_outcomes SET detail_json=json_remove(detail_json,'$.life_operation')")
            s.svc.repo.prune_cycles(now=at, retention_days=1)
            assert not s.svc.repo.get_cycle(row["cycle_id"])
            stop = TurnEvent(UMO, "101", "reader", "群友", "别再提这个了", persona_id=PID,
                             timestamp=at, metadata={"reply_to_id": "platform-1"})
            await feedback.stop_on_quote(s.svc, stop)
            await feedback.stop_on_quote(s.svc, stop)
            saved = s.core.fetchone("SELECT outcome,detail_json FROM autonomy_outcomes")
            assert saved["outcome"] == "negative" and json.loads(saved["detail_json"])["reaction"] == "pushback"
            assert autonomy_life.excluded(s.svc, PID, "life_water", at + 29 * 86400) == {UMO}
            assert not autonomy_life.excluded(s.svc, PID, "life_water", at + 31 * 86400)
            assert not autonomy_life.excluded(s.svc, "other", "life_water", at)
            assert not autonomy_life.excluded(s.svc, PID, "life_cook", at)
        finally:
            await s.close()

    asyncio.run(run())


def test_memory_date_and_last_visibility_check_after_world_refresh(tmp_path):
    intent = {"source": "memory", "cue_facts": {"source_day": "2026-12-22", "source_at": 3600}}
    _, prompt = build_speak_prompt(state={}, clock={}, intent=intent, thought="", recent_lines=[], group_id="101")
    assert "原发言日期 2026-12-22" in prompt

    async def run():
        s = Scene(tmp_path)
        try:
            cid = s.cue()
            s.decision = {"action": "speak", "group_id": "101", "intent_id": "pick"}
            s.draft = "上次那台电脑修好了吗"
            old_get = s.svc._get_world_state

            async def refresh(pid):
                result = await old_get(pid)
                if s.world.store.fetchone("SELECT 1 FROM outreach_intents WHERE status='claimed'"):
                    s.mem.followup_queue.mark_consumed(cid)
                return result

            s.svc._get_world_state = refresh
            result = await s.run()
            assert result["reason"] == "send_blocked:delivery_interrupted", result
            assert not s.captured and not s.svc.repo.pending_outcomes_for_umo(UMO)
        finally:
            await s.close()

    asyncio.run(run())
