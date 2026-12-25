"""Use the real panel, in-memory sender and isolated world DB. No network access."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from test_autonomy_live_regressions import PID, UMO, Scene

from chat_dynamics.models import PacedPlan, PacedSegment
from chat_dynamics.services.autonomy_decision import build_speak_prompt, clean_draft
from chat_dynamics.services.autonomy_gate import local_day
from chat_dynamics.services.budget import BackgroundPreemptedError, BudgetBusyError
from dynamics_world.models import ReadingNote

TOPIC = "踏实的定义"
QUESTION = "你们心里那种吃着特别踏实的饭，是哪种馆子或哪道菜？"
BROKEN = "踏实这词说得真准，喝着热茶感觉现在这种馆子真难找。"
GOOD = "我就喜欢那种开在街角的小面馆，一进门老板就知道我要加两个煎蛋。你们也有常去的小店吗？"
NOTE = {"watch_mode": "metadata_only", "source_kind": "bilibili", "title": "这个视频标题很有趣",
        "digest": "某段未经证实的具体画面", "reflection": "我认为饭菜的最高境界就是看一眼就胃口大开"}
INTENT = {"source": "reading", "topic": TOPIC, "draft_text": QUESTION, "reading": NOTE}


def clean(text: str, *, intent: dict | None = None, prior: list[str] | None = None) -> tuple[str, str]:
    return clean_draft(text, intent=intent or INTENT, prior=prior or [], context=[])


@pytest.mark.parametrize("text", [
    "踏实这词说得真准——不摆盘、味道对胃、分量实在，吃完不惦记也不后悔。\n我早上喝口热茶就能满足半天，但这种馆子现在是真的难找。",
    "踏实这词说得真准——不摆盘、味道对胃、分量实在，吃完不惦记也不后悔。",
    "我早上喝口热茶就能满足半天，但这种馆子现在是真的难找。",
    "你们怎么看？", "你们更喜欢哪种啊", "有人看过吗", "大家呢？",
    BROKEN, "“踏实”这个词用得好准", "这种馆子真难找。", "这家店我也想去。", "确实，我也这么想。",
    "那段演示真的很绝", "角色歌你们给还原度打几分？", "你们刚才说的那家店在哪？", "我也这么觉得，店里真安静。",
    "对啊，这个我也很喜欢。", "你们觉得这段好看吗？", "这个视频主要介绍了角色的来历。",
    "一边喝着热茶一边想，现在这种馆子真难找。", "这种馆子你们平时去哪找啊？", "你们觉得这家店怎么样？",
    "你们给这首歌的还原度打几分？", "这个看得我好饿。", "这词儿用得真准。",
])
def test_reference_needs_context(text: str) -> None:
    assert clean(text) == ("", "missing_context")


@pytest.mark.parametrize("text", [
    "刚才看完了正片，好笑。", "刚看到视频里那段打戏，绝了", "我刚点进去看了下，挺好玩。",
    "我已经从头看到尾了。", "我刚刷到个探店视频，菜单都是手写的。", "我只看了战斗演示，其他不懂。",
    "弹幕都在刷同一个梗。", "我昨天去过一家小饭馆，葱油面特别好吃。", "刚听完一首角色曲，哭死。",
    "昨晚刷完一整部动画，好想去看线下演出。", "我才看完那段配音。", "我刚看见视频里的招牌了。",
])
def test_partial_evidence_does_not_support_experience(text: str) -> None:
    assert not clean(text)[0]


@pytest.mark.parametrize("text", [
    GOOD, "我就喜欢番茄炒蛋盖饭，汤多一点的。", "你们有没有那种，菜单都不用看，坐下就知道要吃啥的小店？",
    "我觉得模拟经营最好玩的是铺路，钱少点无所谓。", "要是群里每人只能说一个字，你们能聊几轮？",
    "有人听过把两个角色的旋律揉进一首歌的混音吗？", "我还没看过超英电影，你们最喜欢哪部？",
    "想去吃一碗撒了很多葱花的小面", "电影预告把好看的镜头全放了，我反而不想看正片。",
    "我觉得那种能自己加葱花的小店就很贴心", "看到个标题在问什么饭最踏实，我第一反应是蛋炒饭。",
    "模拟经营里我只管铺路。\n赚钱排后面。", "我想听听你们玩过哪些经营游戏。", "你们刚才吃的早饭是啥？",
    "我喜欢拐角卖热汤面的小店，这种馆子现在不多了。", "你们最喜欢哪种面条？",
    "一碗热汤面配个煎蛋，这种时候真的很治愈。", "这种天气我就想窝在家里拼图。", "你们有觉得比正片还好看的预告吗？",
])
def test_standalone_questions_or_statements_are_kept(text: str) -> None:
    assert clean(text) == (text.replace("\n", " "), "")


def test_boundaries_do_not_conflate_reading_with_followups_or_memory() -> None:
    assert clean("你们喜欢甜粽子吗？还是咸粽子？")[1] == "opening_length"
    assert clean("我想吃" + "面" * 54)[1] == "opening_length"
    assert clean(NOTE["reflection"])[1] == "reading_copy"
    assert clean(BROKEN, prior=[BROKEN])[1] == "duplicate_text"
    assert clean("我刚看完了正片，剧情挺有趣", intent={**INTENT, "reading": {"watch_mode": "full_video"}})[0]
    assert clean("我刚看完了正片，剧情挺有趣", intent={**INTENT, "reading": {"watch_mode": "full_text", "source_kind": "bilibili"}})[1]
    assert clean("确实，我也这么想", intent={"source": "spontaneous"})[1] == "missing_context"
    assert clean("想养一盆薄荷", intent={"source": "spontaneous"})[0]
    for source in ("memory", "postscript", "goal"):
        assert clean("确实，电脑修好了吗", intent={"source": source, "draft_text": "电脑修理进度"})[0]


def test_only_the_useful_angle_reaches_the_opener() -> None:
    kwargs = dict(state={}, clock={"activity_label": "喝热茶"}, character={"name": "示例角色", "personality": "喜欢留白"},
                  thought="额外念头", group_id="101", recent_lines=["另外一件事"], idle_minutes=49, prior_openers=["无关旧话"])
    _, prompt = build_speak_prompt(**kwargs, intent={**INTENT, "draft_text": QUESTION + "给表演打几分？"})
    assert QUESTION in prompt and "喜欢留白" in prompt and "没看" in prompt
    for absent in [TOPIC, "喝热茶", "额外念头", "另外一件事", "无关旧话", "打几分", NOTE["reflection"], NOTE["digest"]]:
        assert absent not in prompt
    _, retry = build_speak_prompt(**kwargs, intent=INTENT, retry=True)
    assert "重写" in retry and retry != prompt and BROKEN not in retry
    _, full = build_speak_prompt(**kwargs, intent={**INTENT, "reading": {**NOTE, "watch_mode": "full_video"}})
    assert NOTE["digest"] in full and NOTE["reflection"] not in full
    _, spontaneous = build_speak_prompt(**kwargs, intent={"source": "spontaneous", "draft_text": "想吃面条"})
    assert "想吃面条" in spontaneous and "另外一件事" not in spontaneous
    _, post = build_speak_prompt(**kwargs, intent={"source": "postscript", "draft_text": "自己说过的话"})
    assert "另外一件事" in post and "自己说过的话" in post


def prepare(s: Scene) -> ReadingNote:
    note = ReadingNote(persona_id=PID, review_state="approved", **NOTE)
    s.world.store.save_note(note)
    target = s.ledger.create(PID, source="reading", kind="discussion", source_ref=note.note_id,
                             target_umos=[UMO], topic=TOPIC, draft_text=QUESTION)
    s.decision = {"action": "speak", "group_id": "101", "intent_id": target["intent_id"]}
    return note


@pytest.mark.parametrize("first,second,reason,calls", [
    (GOOD, "", "sent", 2),
    (BROKEN, GOOD, "sent", 3),
    ("我刚看完正片了", GOOD, "sent", 3),
    ("面" * 60, GOOD, "sent", 3),
    (NOTE["reflection"], GOOD, "sent", 3),
    (BROKEN, BROKEN, "missing_context", 3),
    (BROKEN, "[SKIP]", "generation_skipped", 3),
    ("[SKIP]", GOOD, "generation_skipped", 2),
    ("[CQ:at,qq=123]", GOOD, "invalid_draft", 2),
    ("分享这个网址 https://example.org/", GOOD, "invalid_draft", 2),
])
def test_reading_end_to_end(tmp_path: Path, first: str, second: str, reason: str, calls: int) -> None:
    async def run() -> None:
        s = Scene(tmp_path)
        try:
            prepare(s)
            drafts = iter([first, second])

            def next_draft() -> None:
                s.draft = next(drafts)

            s.on_draft = next_draft
            result = await s.run()
            assert result["reason"] == reason, result
            assert result["llm_calls"] == len(s.prompts) == calls
            assert result["tokens_in"] > 0 and result["tokens_out"] > 0
            assert "喜欢留白" in s.prompts[1][1]
            if calls == 3:
                assert "重写" in s.prompts[-1][1] and first not in s.prompts[-1][1]
            status = s.ledger.get(result["intent_id"])["status"]
            outcomes = s.svc.repo.pending_outcomes_for_umo(UMO)
            if reason == "sent":
                assert len(s.captured) == 1
                assert s.captured[0]["text"] == GOOD and s.captured[0]["umo"] == UMO
                assert s.captured[0]["meta"]["reading_opener"]
                assert status == "sent" and len(outcomes) == 1
                assert json.loads(outcomes[0]["detail_json"])["platform_msg_ids"] == ["platform-1"]
                assert s.svc.repo.quota(UMO, local_day("Asia/Shanghai", outcomes[0]["sent_at"]))["sent"] == 1
            else:
                assert not s.captured and not outcomes and status == "pending"
        finally:
            await s.close()
    asyncio.run(run())


@pytest.mark.parametrize("event,reason,calls", [
    ("activity", "context_changed", 2), ("revoked", "source_changed", 2), ("edited", "source_changed", 2),
    ("changed_on_retry", "context_changed", 3), ("revoked_on_retry", "claim_failed", 3),
    ("preempted", "foreground_preempted", 3), ("busy", "budget_busy", 2), ("error", "provider_error", 3),
])
def test_retry_rechecks_room_evidence_and_budget(tmp_path: Path, event: str, reason: str, calls: int) -> None:
    async def run() -> None:
        s = Scene(tmp_path)
        try:
            note = prepare(s)
            initial: list[str] = []

            def draft() -> None:
                first = not initial
                initial.append("draft")
                s.draft = BROKEN if first else GOOD
                if (event == "activity" and first) or (event == "changed_on_retry" and not first):
                    s.seed(UMO, "101", s.now + 1)
                if (event == "revoked" and first) or (event == "revoked_on_retry" and not first):
                    note.review_state = "revoked"
                    s.world.store.save_note(note)
                if event == "edited" and first:
                    note.title = "新标题"
                    s.world.store.save_note(note)
                if not first:
                    for kind, exc in (("preempted", BackgroundPreemptedError), ("busy", BudgetBusyError), ("error", RuntimeError)):
                        if kind == event:
                            raise exc("simulated")

            s.on_draft = draft
            result = await s.run()
            assert result["reason"] == reason and result["llm_calls"] == calls, result
            assert not s.captured and not s.svc.repo.pending_outcomes_for_umo(UMO)
            expected = "cancelled" if event in {"revoked", "edited", "revoked_on_retry"} else "pending"
            assert s.ledger.get(result["intent_id"])["status"] == expected
        finally:
            await s.close()
    asyncio.run(run())


def test_custom_pacing_is_one_whole_reading_opener_only(tmp_path: Path) -> None:
    async def run() -> None:
        s = Scene(tmp_path)
        try:
            prepare(s)
            s.draft = GOOD
            parts = ["我喜欢热汤面。", "加个蛋更好。"]
            caps = []

            async def split(**kw: object) -> PacedPlan:
                caps.append(kw.get("max_fragments"))
                return PacedPlan([PacedSegment(x) for x in parts], backend="custom")

            s.sched._invoke_pacer = split
            result = await s.run()
            assert result["action"] == "speak" and caps == [1]
            assert [item["text"] for item in s.captured] == [" ".join(parts)]
            other = await s.sched.send_proactive_outreach(umo="demo:GroupMessage:102", group_id="102", persona_id=PID,
                                                          text="测试常规推送", reason="notice")
            assert other["sent"] and caps == [1, None]
            assert [item["text"] for item in s.captured[1:]] == parts
        finally:
            await s.close()
    asyncio.run(run())


@pytest.mark.parametrize("generate", [True, False])
def test_reading_shadow_never_claims_or_dispatches(tmp_path: Path, generate: bool) -> None:
    async def run() -> None:
        s = Scene(tmp_path, mode="shadow")
        try:
            prepare(s)
            s.sched.runtime_tuning["autonomy_shadow_generate_text"] = generate
            s.draft = GOOD
            result = await s.run()
            assert result["reason"] == "shadow_candidate"
            assert result["llm_calls"] == (2 if generate else 1)
            assert not s.captured and not s.svc.repo.pending_outcomes_for_umo(UMO)
            assert s.ledger.get(result["intent_id"])["status"] == "pending"
        finally:
            await s.close()
    asyncio.run(run())


@pytest.mark.parametrize("text", [
    "神明随手捏个角色扔进故事里就不管了，这种设定我觉着挺浪漫的，有人吃吗",
    "把魔王写成路边摊摊主，这种设定我很喜欢。",
    "我特别喜欢模拟经营里铺路的细节，这种游戏一玩就停不下来。",
    "每人只能说一个字，这种做法你们能坚持几轮？",
    "这种天气真的好适合躺着看电影。", "这段时间真的好想去看海。",
    "这家伙要是只会用一个字聊天会怎么样？", "这部小说要是让你来写，第一句话会是什么？",
    "我觉得我得看完预告再说", "我得先看完简介才知道想不想看。",
    "假如你们昨天看了一部电影，会想把结局告诉别人吗？",
    "如果我刚看完悬疑片，可不想有人立刻讨论结局。",
    "我觉得要是能把一首歌听完再起床就好了", "你们看过哪部电影的预告片比正片精彩？",
    "奶奶开的小面馆只卖三种面，这种小店就很合我胃口。",
])
def test_context_can_be_inside_the_opener(text: str) -> None:
    assert clean(text) == (text, "")


@pytest.mark.parametrize("text", [
    "这家店你们觉得怎么样？", "那家馆子你们去过吗？", "这段视频大家都看过吗？",
    "我觉得这种游戏太好玩了", "但这种设定我挺喜欢的", "你们吃过那家店吗？",
    "我去喝口水，这种做法你们觉得合适吗？", "我吃了一碗面，但这种馆子真不好找。",
    "我得承认我看完了这部电影。", "刚看到视频里那段好精彩。",
    "如果我有空就去，我昨天看完了那个演示。", "我刚刚看完一部片子，想再点开一次。",
    "你们看过预告吗？我昨晚把正片看完了。", "我没看过海报，可是我昨晚刷完了正片。",
])
def test_missing_or_misrepresented_context_still_fails(text: str) -> None:
    assert not clean(text)[0]
