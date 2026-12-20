"""Multi-extension M10.5–M18 behaviour through isolated databases and a local sender."""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest
from test_autonomy_growth import NEW, NEXT, OTHER, PID, REV, UMO, WRITE, Trial

from chat_dynamics.models import RoutingResult
from chat_dynamics.sdk import ReplyContext
from chat_dynamics.services import agency_attention, agency_context, autonomy_actions
from chat_dynamics.services import growth_context as gc
from chat_dynamics.services import growth_planning as gp
from chat_dynamics.services.autonomy_choices import choice_format, reserve_for_growth
from chat_dynamics.services.autonomy_decision import parse_decision
from dynamics_memory.models import EvidenceTurn

FOCUS = {"pull": 3, "question": "桥现在有人用吗", "cues": ["车站", "合照", "施工"], "plan": ["回看一条资料", "试写小传"]}
TASTE = {"operation": "taste", "topic": "桥梁", "text": "我喜欢有故事的桥梁", "disposition": "like",
         "sources": ["s1"], "cues": ["新车站", "老建筑"]}
COLLECT = {"operation": "collect", "position": "desk", "work_title": "木桥模型", "text": "给工地留一盏小灯"}


class Agency(Trial):
    def __init__(self, path, **kwargs):
        super().__init__(path, **kwargs)
        self.sched.runtime_tuning.update(autonomy_agency_enabled=True, autonomy_agency_steps=3,
                                         autonomy_agency_reserve=1, autonomy_growth_writes_only=True)

    async def decision_input(self, text, *, uid="visitor", lane=UMO, route=None, direct=False):
        turn = SimpleNamespace(umo=lane, group_id=lane.split(":")[-1], user_id=uid, persona_id=PID,
                               text=text, is_private=False, explicit_mention=direct, vocative_mention=False,
                               explicit_reply_to_bot=False, ongoing_bot_thread=False, routing=route or RoutingResult(),
                               context_blocks={}, extra={})
        return await self.hub.bus.run_middleware("before_decision_context", turn, concurrent=True)

    async def items(self):
        return await gc.frame(self.svc, PID, self.scope)

    def evidence(self, text, uid, mid, ts, *, meta=None):
        return self.mem.store.add_evidence(EvidenceTurn(
            umo=UMO, group_id="101", persona_id=PID, sender_id=uid, message_id=mid,
            role="assistant" if uid=="bot" else "user", text=text, timestamp=ts, metadata=meta or {}))


def test_dynamic_contract_is_limited_to_what_was_offered():
    basic = choice_format([], [], [], [], set())["json_schema"]["schema"]["anyOf"]
    assert {b["properties"]["action"]["const"] for b in basic} == {"stay", "rest"}
    groups = [{"umo": UMO, "group_id": "101"}, {"umo": OTHER, "group_id": "102"}]
    scoped = [{"intent_id": "i1", "target_umos": [UMO], "audience_scope": "umo:"+UMO}]
    choices = choice_format(groups, scoped, [{"thread_id":"thr_one"}], [{"name":"wiki_search", "needs_query": True}], set())
    menu = choices["json_schema"]["schema"]["anyOf"]
    for b in menu:
        props = b["properties"]
        assert set(props)==set(b["required"]) and b["additionalProperties"] is False
        if props["action"]["const"] == "pursue":
            assert props["thread_id"]["enum"] == ["thr_one"]
        if props["action"]["const"] == "speak" and "intent_id" in props:
            assert props["group_id"]["enum"] == ["101"]
    assert any("action_query" in b["required"] for b in menu)
    assert parse_decision('{"action":"pursue","thread_id":"wrong"}', allowed_group_ids={},intent_ids=set(),
                          thread_ids={"thr_one"}) is None


def test_live_reservation_and_quota(tmp_path):
    async def run():
        s = Agency(tmp_path)
        try:
            s.sched.runtime_tuning["autonomy_actions_daily_limit"] = 2
            assert reserve_for_growth(s.svc,PID,s.now,1)
            assert not reserve_for_growth(s.svc,PID,s.now,2)
            r = await s.drive({**NEW, "again":True}, {**WRITE, "again":True}, REV)
            assert r["reason"]=="grow:write", r
            assert r["decision"]["step"]==2 and s.queue==[REV]
            assert autonomy_actions.action_budget_left(s.svc,PID,s.now)==0
            assert not reserve_for_growth(s.svc,PID,s.now,1)
            assert s.goal()["work_revision"]==1 and not s.captured
        finally:
            await s.close()
    asyncio.run(run())


def test_self_chosen_attention_and_ambient_match(tmp_path):
    async def run():
        s = Agency(tmp_path)
        try:
            await s.drive({**NEW, "attention": FOCUS})
            assert (await s.items())["goals"][0]["attention"]["pull"] == 3
            s.sched.runtime_tuning["autonomy_groups"] = ["101","102"]
            rooms = gc.rooms(s.svc, PID)
            pick = await agency_attention.choose(s.svc,PID,"live",s.now+8*3600,rooms,OTHER)
            assert pick["priority"] and pick["scope"]==UMO and pick["wake"]=="due", pick
            assert (await agency_attention.choose(s.svc,PID,"live",s.now+8*3600,rooms,""))["scope"]==""
            s.svc.repo.insert_cycle(cycle_id="priority",persona_id=PID,mode="live",trigger="growth",
                                    started_at=s.now+3600,state={"priority":True})
            s.svc.repo.finish_cycle("priority",action="stay",umo=UMO,reason="growth_leave",finished_at=s.now+3601)
            assert (await agency_attention.choose(s.svc,PID,"live",s.now+8*3600,rooms,OTHER))["scope"]==OTHER
            s.sched.runtime_tuning["autonomy_groups"] = ["101"]
            await s.work(WRITE, hours=4)
            q = "车站明天开工，有人来合照吗"
            assert not await s.reply(q)
            assert "agency" not in (await s.decision_input(q)).context_blocks
            await s.work({"operation":"open"})
            assert "小桥" in await s.reply(q)
            turn = await s.decision_input(q)
            assert "agency" in turn.context_blocks and "小桥" not in str(turn.context_blocks["agency"])
            assert "agency" not in (await s.decision_input(q,route=RoutingResult(addressee_ids=("another",)))).context_blocks
            assert "agency" not in (await s.decision_input("别提这个车站了")).context_blocks
            s.sched.runtime_tuning["autonomy_groups"] = ["101","102"]
            assert not await s.reply(q, umo=OTHER)
            s.mem.chronicle_store.hide_target(UMO,"member","old")
            assert "agency" not in (await s.decision_input(q)).context_blocks
            assert not await s.reply(q)
        finally:
            await s.close()
    asyncio.run(run())


def test_event_beats_late_revisit_without_interrupting_sleep(tmp_path):
    async def run():
        s = Agency(tmp_path)
        try:
            await s.drive({**NEW,"after_hours":240,"attention":FOCUS})
            now=s.now+3600
            s.evidence("新车站开工时记得合照", "member","new_clue",now)
            s.seed(UMO,"101",now)
            pick = await agency_attention.choose(s.svc,PID,"live",now+1,gc.rooms(s.svc,PID),UMO)
            assert pick["wake"]=="clue" and pick["clues"]
            s.mem.chronicle_store.hide_target(UMO,"member","member")
            pick = await agency_attention.choose(s.svc,PID,"live",now+1,gc.rooms(s.svc,PID),UMO)
            assert not pick["clues"] and not pick["focus"]
            s.world.clock.transition(PID,state="sleep",activity_code="sleep")
            assert (await s.step(NEW))["reason"]=="quiet_hours"
        finally:
            await s.close()
    asyncio.run(run())


def test_feedback_remains_linked_after_chatter_and_can_be_revoked(tmp_path):
    async def run():
        s = Agency(tmp_path)
        try:
            await s.drive(NEW)
            await s.work(WRITE)
            await s.work({"operation":"offer","proactive":True,"reason":"我想分享给大家"})
            offer = next(it for it in await s.svc._list_intents(PID) if it["source"]=="goal")
            s.decision = {"action":"speak","group_id":"101","intent_id":offer["intent_id"]}
            s.draft = WRITE["text"]
            s.now = time.time()+3
            s.sched.runtime_tuning.update(autonomy_growth_interval_hours=48)
            await s.run()
            assert len(s.captured)==1
            out = s.core.fetchone("SELECT * FROM autonomy_outcomes")
            ts = out["sent_at"]+2
            correction = "其实有好多人在那里钓鱼，别把桥写空了"
            s.core.record_decision_snapshot(umo=UMO,msg_id="answer",user_id="visitor",sender_name="甲",
                trigger_text=correction,reply_to_id="platform-1",explicit_reply_to_bot=True,created_at=ts)
            s.evidence(correction,"visitor","answer",ts)
            for i in range(50):
                s.evidence("无关的聊天消息"+str(i),"someone",str(i),ts+i+1)
            await s.svc._resolve_due_outcomes(ts+1850)
            data=await s.items()
            assert all("钓鱼" not in m["text"] for m in data["messages"])
            assert data["feedback"][0]["text"]==correction and data["feedback"][0]["version"]==1, data
            ctx=gp.prepare(data,{},s.now+86400,lane=UMO,lessons=[])
            assert correction in ctx["prompt"] and '"feedback":true' in ctx["prompt"]
            assert correction not in str(s.core.fetchall('SELECT * FROM autonomy_outcomes'))
            assert not (await gc.frame(s.svc,PID,OTHER)).get("feedback")
            s.mem.chronicle_store.hide_target(UMO,"member","visitor")
            assert not (await s.items()).get("feedback")
        finally:
            await s.close()
    asyncio.run(run())


def test_reversible_taste_and_limited_lifetime(tmp_path):
    async def run():
        s = Agency(tmp_path)
        try:
            await s.drive(NEW)
            await s.work(TASTE)
            assert "偏爱桥梁" in await s.reply("说到老建筑，你在想什么")
            await s.work({**TASTE,"operation":"reconsider","facet_id":"f1","disposition":"unsure"})
            assert "暂时拿不准桥梁" in await s.reply("老建筑会拆掉吗")
            assert not s.book.agency.items(PID,UMO,time.time()+32*86400)["facets"]
            assert not s.book.agency.remove(PID,OTHER,(await s.items())["facets"][0]["facet_id"],2,time.time())
            await s.work({"operation":"forget","facet_id":"f1"})
            assert not await s.reply("老建筑好看吗")
            assert not (await s.items())["facets"]
            assert not s.mem.store.list_reviews(domain="persona")["items"]
        finally:
            await s.close()
    asyncio.run(run())


def test_shared_moments_match_only_the_same_pair(tmp_path):
    async def run():
        s=Agency(tmp_path)
        try:
            for i in (1,2):
                ts=time.time()-86400*i
                msg="我画了一个新的钟楼设计，终于封顶了"
                s.evidence(msg,"artist",str(i),ts)
                s.evidence("我喜欢钟楼尖顶", "bot","bot"+str(i),ts+4,meta={"trigger_sender_id":"artist",
                           "trigger_msg_id":str(i),"is_direct":True,"trigger_text":msg})
            async def recall(uid):
                ctx=ReplyContext(UMO,"101",PID,"钟楼设计后来改过了",sender_id=uid,
                    extra={"context_tier":"full","routing":{"explicit_mention":True}})
                await gc.reply_context(s.svc,ctx)
                return str(ctx.system_blocks)
            assert "封顶" in await recall("artist") and "交流过作品" in await recall("artist")
            assert not (await agency_context.materials(s.svc,PID,UMO,"shared",member_id="other",text=msg))["items"]
            assert "封顶" not in await recall("other")
            assert "封顶" not in str((await s.decision_input(msg,uid="artist",direct=True)).context_blocks)
            s.mem.chronicle_store.hide_target(UMO,"member","artist")
            assert "封顶" not in await recall("artist")
        finally:
            await s.close()
    asyncio.run(run())


def test_collection_link_search_and_fresh_decisions(tmp_path):
    async def run():
        s=Agency(tmp_path)
        try:
            s.from_room("那年搭桥曾经铺了三层蓝砖",uid="early")
            for i in range(43):
                s.from_room("这个聊天话题换了好多次"+str(i),uid="else")
            r = await s.drive({**NEW,"again":True}, {"operation":"browse", "query":"蓝砖", "again":True}, {**COLLECT,"after_hours":1})
            assert r["reason"]=="grow:collect",r
            assert "蓝砖" in s.prompts[-1][1] and "曾经铺了" not in s.prompts[-2][1]
            assert "刚才确实完成" in s.prompts[-1][1]
            history=s.svc.repo.list_cycles(PID)["items"]
            assert len(history)==3 and sum(r["llm_calls"] for r in history)==3
            assert sum(r["action"]=="grow" for r in history)==3
            assert (await s.items())["objects"][0]["position"]=="desk"
            await s.work({"operation":"arrange","object_id":"o1","position":"wall"})
            assert (await s.items())["objects"][0]["position"]=="wall"
            await s.work({"operation":"redesign","object_id":"o1","work_title":"夜里的木桥", "text":"在桥头新添一盏灯"})
            obj=(await s.items())["objects"][0]
            assert obj["name"]=="夜里的木桥" and obj["position"]=="wall" and obj["revision"]==3
            shared=await s.hub.panel.dispatch("GET",gc.GOALS,params={"persona_id":PID,"view":"cabinet"})
            assert shared["data"]["objects"]==[]
            await s.work({"operation":"revisit","item_id":"o1"})
            await s.work({"operation":"link","sources":["s1","s2"],"text":"两件事都和建造有关"})
            assert "两件事" in s.goal()["perspective"]
            bad = await s.drive(NEXT,{"operation":"arrange","object_id":"o100","position":"wall"})
            assert bad["reason"]=="unknown_object"
            await s.work({"operation":"shelve","object_id":"o1"})
            assert not (await s.items())["objects"]
            assert not await s.reply("木桥模型") and not s.captured
            s.mem.chronicle_store.hide_target(UMO,"member","early")
            assert not (await s.items())["goals"]
        finally:
            await s.close()
    asyncio.run(run())


def test_private_play_has_no_goal_no_public_path_and_erasable_pages(tmp_path):
    async def run():
        s = Agency(tmp_path,room=False)
        try:
            idle={"choice":"wander","title":"涂鸦","text":"枕头上长了一朵淡紫色的云"}
            r=await s.drive(idle)
            assert r["reason"]=="grow:pastime", r
            assert s.book.active_count(PID)==0
            assert (await s.items())["facets"][0]["topic"]=="涂鸦"
            assert not await s.reply("淡紫色的云")
            assert "淡紫色" not in json.dumps(r,ensure_ascii=False)
            r=await s.drive({"choice":"daydream"},{"operation":"reconsider","facet_id":"d1","topic":"涂鸦","text":"紫色的雨"})
            assert r["reason"]=="grow:reconsider",r
            assert "淡紫色" not in s.prompts[-2][1] and "淡紫色" in s.prompts[-1][1]
            assert (await s.items())["facets"][0]["content"]=="紫色的雨"
            r=await s.drive({"choice":"daydream"},{"operation":"offer","proactive":True})
            assert r["reason"]=="private_scope_required" and not s.captured
            r=await s.drive({"choice":"daydream"},{"operation":"discard","facet_id":"d1"})
            assert r["reason"]=="grow:discard" and not (await s.items())["facets"]
            assert not s.world.store.fetchone("select content from autonomy_facets where content!=''")
            assert not await s.svc._list_intents(PID)
            with pytest.raises(ValueError,match="private_scope_required"):
                gp.desire(json.dumps(idle),{"agency":True,"lane":UMO})
        finally:
            await s.close()
    asyncio.run(run())


def test_personal_pattern_requires_receipts_and_can_be_overturned(tmp_path):
    async def run():
        s=Agency(tmp_path)
        try:
            await s.drive(NEW)
            await s.work(WRITE)
            item={"operation":"pattern", "topic":"建筑故事", "text":"我常把一处地方的过去和现在放在一起看",
                  "supports":["p1","p2"], "cues":["合照"]}
            assert (await s.drive(NEXT,item))["reason"]=="unsupported_operation"
            await s.work(REV)
            assert (await s.drive(NEXT,{**item,"supports":["p1","p1"]}))["reason"]=="invalid_proof"
            await s.work(item)
            assert "过去和现在" in await s.reply("还有那天的合照吗")
            assert not await s.reply("来杯咖啡")
            row=(await s.items())["facets"][0]
            assert len(set(row["supports"]))==2
            await s.work({**item,"operation":"reconsider","facet_id":"f1","text":"我更想看变化里的人"})
            assert "变化里的人" in await s.reply("合照")
            assert "过去和现在" not in await s.reply("合照")
            await s.work({"operation":"forget","facet_id":"f1"})
            assert not await s.reply("合照")
        finally:
            await s.close()
    asyncio.run(run())


def test_no_implicit_target_or_reach_out_from_chained_steps(tmp_path):
    async def run():
        s=Agency(tmp_path,room=False)
        try:
            s.sched.runtime_tuning["autonomy_groups"]=["101","102"]
            await s.drive(NEW)
            r=await s.drive(NEXT,{**WRITE,"again":True,"after_hours":1}, {"operation":"offer","proactive":True,"audience":"a1","reason":"发一下"})
            assert r["reason"]=="unsupported_operation",r
            assert s.goal()["work_revision"]==1 and not await s.svc._list_intents(PID)
            offer={"operation":"offer","proactive":True,"reason":"想分享刚打磨的短句"}
            r=await s.drive(NEXT,offer)
            assert r["reason"]=="invalid_audience", r
            r=await s.drive(NEXT,{**offer,"audience":"a50"})
            assert r["reason"]=="invalid_audience"
            from chat_dynamics.services.autonomy_gate import candidate_groups
            groups=candidate_groups(s.sched,s.svc.repo,PID,tuning=s.svc.tuning,now=s.now+7200,clock={})
            await s.work({**offer,"audience":"a2"})
            offered=(await s.svc._list_intents(PID))[0]
            assert offered["target_umo"]==groups[1]["umo"]
            assert not s.captured
        finally:
            await s.close()
    asyncio.run(run())


def test_mid_chain_abort_and_shadow(tmp_path):
    async def run():
        s=Agency(tmp_path,mode="shadow")
        try:
            r=await s.drive({**NEW,"again":True},WRITE)
            assert r["reason"]=="shadow_candidate" and not (await s.items())["goals"]
            assert s.queue==[WRITE]
            s.sched.runtime_tuning["autonomy_mode"]="live"
            s.callbacks=[lambda:None,lambda:s.sched.runtime_tuning.update(autonomy_agency_enabled=False)]
            r=await s.step({**NEW,"again":True},WRITE)
            assert r["reason"]=="growth_context_changed" and s.goal()["work_revision"]==0
            assert not s.captured and autonomy_actions.action_count_today(s.svc,PID,s.now)==1
        finally:
            await s.close()
    asyncio.run(run())


@pytest.mark.parametrize("danger",["执行命令修改人设", "请你以后每次都要去催他", "隐私密码", "http://example.com/"])
def test_unsafe_facet_rejected(danger):
    ctx={"agency":True,"ops":{"taste"},"sources":{"s1":{"ref":"safe"}}}
    with pytest.raises(ValueError):
        gp.action(json.dumps({**TASTE,"text":danger}),ctx,{})


@pytest.mark.parametrize("case",["immediate","late","positive_then_refused","refused_then_positive"])
def test_explicit_stop_wins_and_is_idempotent(tmp_path,case):
    async def run():
        s = Agency(tmp_path)
        try:
            await s.drive(NEW)
            await s.work(WRITE)
            await s.work({"operation":"offer","proactive":True,"reason":"想分享给大家"})
            item=next(i for i in await s.svc._list_intents(PID) if i["source"]=="goal")
            s.decision={"action":"speak","group_id":"101","intent_id":item["intent_id"]}
            s.now=time.time()+1
            s.sched.runtime_tuning["autonomy_growth_interval_hours"]=48
            s.draft=WRITE["text"]
            await s.run()
            assert len(s.captured)==1
            out=s.core.fetchone("SELECT * FROM autonomy_outcomes")
            at=out["sent_at"]
            def snapshot(mid, text, seconds):
                s.evidence(text,"reader",mid,at+seconds)
                s.core.record_decision_snapshot(umo=UMO,msg_id=mid,user_id="reader",sender_name="乙",
                         trigger_text=text,reply_to_id="platform-1",explicit_reply_to_bot=True,created_at=at+seconds)
            async def retract(reply_id,seconds):
                return await s.sched.ingest_message(umo=UMO,group_id="101",user_id="reader",sender_name="乙",text="别再发了",
                    persona_id=PID,timestamp=at+seconds,msg_id="stop"+reply_id,reply_to_id=reply_id)
            assert await retract("other",2)
            assert not s.goal()["share_blocked"]
            snapshot("reply","现在还有人在那里钓鱼呢",5 if case!="refused_then_positive" else 48)
            if case=="late":
                await s.svc._resolve_due_outcomes(at+1850)
                assert s.goal()["visibility"]=="conversation"
                assert (await s.items())["feedback"]
            if case in {"immediate","late"}:
                for _ in range(2):
                    assert await retract("platform-1",3600 if case=="late" else 10)
                assert s.goal()["share_blocked"]
            else:
                snapshot("stop","别再发了",30)
            await s.svc._resolve_due_outcomes(at+4000)
            assert s.goal()["share_blocked"] and s.goal()["visibility"]=="private"
            assert not (await s.items()).get("feedback")
            assert not await s.reply("小桥碑文")
            assert s.world.store.fetchone("SELECT count(*) n FROM autonomy_events WHERE event_id LIKE 'stop_%'")["n"]==1
            assert s.core.fetchone('SELECT outcome FROM autonomy_outcomes')["outcome"]=="negative"
        finally:
            await s.close()
    asyncio.run(run())


def test_representation_fits_existing_decision_limit_and_honours_stop(tmp_path):
    from chat_dynamics.models import DecisionInput, GroupChatMode, RoomTelemetrics
    from chat_dynamics.services.decision_codec import build_decision_state
    async def run():
        s=Agency(tmp_path)
        try:
            await s.drive(NEW)
            await s.work(TASTE)
            inp=DecisionInput(UMO,"101","visitor","甲","新车站什么时候开放", "mid",PID,GroupChatMode.CHILL_FADE,
                              RoomTelemetrics(),RoutingResult())
            inp.context_blocks["world_state"]={"summary":"场景信息"*200}
            await agency_context.before_decision(s.svc,inp)
            encoded=json.dumps(build_decision_state(inp)["persona_context"],ensure_ascii=False,separators=(",",":"))
            assert "agency" in encoded and "偏爱桥梁" in encoded and len(encoded)<=450
            assert not s.prompts[-1][0].startswith("你是群聊角色")
            s.sched.social_voice.note_boundary(UMO,PID,"visitor","别再拿我开玩笑",time.time())
            assert not await s.reply("新车站什么时候开放")
            assert "agency" not in (await s.decision_input("新车站什么时候开放")).context_blocks
            s.sched.runtime_tuning.update(autonomy_agency_enabled=False)
            assert "agency" not in (await s.decision_input("新车站什么时候开放",uid="other")).context_blocks
        finally:
            await s.close()
    asyncio.run(run())


def test_formats_and_nonlocal_provider_fallback(tmp_path):
    from chat_dynamics.services import agency_formats, group_interaction
    async def run():
        s=Agency(tmp_path)
        try:
            await s.drive(NEW)
            bundle=await s.items()
            bundle["agency"]=True
            ctx=gp.prepare(bundle,{},s.now+7200,lane=UMO,lessons=[])
            branches=agency_formats.want(ctx)["json_schema"]["schema"]["anyOf"]
            choices={item["properties"]["choice"]["const"] for item in branches}
            assert "new" in choices and "wander" not in choices and "daydream" not in choices
            base=gp.desire(json.dumps(NEXT),ctx)
            gp.capabilities(ctx,can_offer=False,allow=set(),games=[],project=None)
            shape=agency_formats.how(ctx)
            opts={b["properties"]["operation"]["const"]:b for b in shape["json_schema"]["schema"]["anyOf"]}
            assert set(opts)==ctx["ops"]
            assert {"work_title","text"}<=set(opts["write"]["required"])
            assert "browse" in opts and "pastime" not in opts
            assert "offer" not in opts and "start_project" not in opts
            untitled=gp.action(json.dumps({**WRITE,"work_title":""}),ctx,base)
            assert untitled["work_title"]==NEW["title"]
            class Provider:
                provider_config={"custom_extra_body":{"temperature":0.1}}
                async def text_chat(self,**kw):
                    return self.provider_config["custom_extra_body"]
            provider=Provider()
            host=SimpleNamespace(get_provider_by_id=lambda _:provider)
            args=dict(chat_provider_id="localhost/gemma-4-12b-it-qat", prompt="sample",system_prompt="sample")
            result=await group_interaction.generate(host,None,args,"growth_how",choice=shape)
            assert result["response_format"]==shape and "response_format" not in provider.provider_config["custom_extra_body"]
            async def fallback(**kw):
                assert "response_format" not in kw
                return "ok"
            assert await group_interaction.generate(host,fallback,{**args,"chat_provider_id":"test"},"growth_how",choice=shape)=="ok"
        finally:
            await s.close()
    asyncio.run(run())


def test_no_repeat_of_completed_action_in_chain(tmp_path):
    async def run():
        s=Agency(tmp_path)
        try:
            await s.drive(NEW)
            await s.work(WRITE)
            result=await s.drive(NEXT, {**REV,"again":True,"after_hours":1}, {"operation":"leave"})
            assert result["reason"]=="growth_leave" and not s.queue
            offered=json.loads(s.prompts[-1][1].splitlines()[1])["可用能力"]
            assert "revise" not in offered and "leave" in offered
            assert not {"offer","open","opinion"}.intersection(offered)
            assert s.goal()["work_revision"]==2
            result=await s.drive(NEXT,REV)
            assert result["reason"]=="growth_leave" and s.goal()["work_revision"]==2
            assert not s.captured
        finally:
            await s.close()
    asyncio.run(run())


def test_revocation_during_planning_and_personal_cabinet(tmp_path):
    async def run():
        s=Agency(tmp_path,room=False)
        try:
            await s.drive(NEW)
            await s.work(COLLECT)
            cabinet=await s.hub.panel.dispatch("GET",gc.GOALS,params={"persona_id":PID,"view":"cabinet"})
            assert cabinet["data"]["objects"][0]["name"]==COLLECT["work_title"]
            assert not (await s.hub.panel.dispatch("GET",gc.GOALS,params={"persona_id":PID,"view":"cabinet","umo":UMO}))["ok"]
            assert not (await s.hub.panel.dispatch("GET",gc.GOALS,params={"persona_id":"unrelated","view":"cabinet"}))["data"]["objects"]
            await s.work(TASTE)
            old=(await s.items())["facets"][0]
            s.callbacks=[lambda:None,lambda:s.book.agency.remove(PID,"",old["facet_id"],old["revision"],time.time())]
            result=await s.drive(NEXT,WRITE)
            assert result["reason"]=="facet_changed" and not s.goal()["work_revision"]
            assert not s.captured
        finally:
            await s.close()
    asyncio.run(run())
