"""Synthetic-only regression cases for reply grounding. No platform or network."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace as NS

import pytest

from chat_dynamics.sdk import ReplyContext
from chat_dynamics.services import host_adapter as ha
from chat_dynamics.services import local_facts as f
from chat_dynamics.services import local_grounding as g
from chat_dynamics.services.local_tasks import GEMMA_MODEL, MODEL, QWEN


def provider(model=GEMMA_MODEL):
    return NS(provider_config=dict(id=QWEN, model=model, enable=True, api_base="http://127.0.0.1:8085/v1",
                                   modalities=["text", "image", "tool_use"]))


def make(text, **kw):
    ctx = ReplyContext("test:GroupMessage:demo", "demo", "any-persona", text, "one", "松果")
    ctx.extra.update(routing={"bot_is_addressee": True}, tool_profile="lean", _cached_persona_prompt="测试", _tiered_tools=True)
    ctx.extra.update(kw)
    return ctx


def reply(ctx, draft="已完成。", provider_id=QWEN, model=GEMMA_MODEL):
    prov = provider(model)
    before = g.before(ctx, provider_id, prov)
    return before if before is not None else g.after(ctx, provider_id, prov, draft)


def row(text, sender="one", **kw):
    return dict(user_id=sender, text=text, sender_name="松果", **kw)


@pytest.mark.parametrize("q", [
    "你们私信最后一句是什么？", "他私下有没有跟你说过我？", "阿伟有没有私发过我的照片？",
    "小诺有没有单独给你发过消息呀？", "柚子有没有在私信里提到过我？", "他私底下聊过这个没？",
    "他悄悄跟你提过我吗？", "小桥给你私\u200b发过文件吗？", "他在小窗里发了几张照片？",
    "小吴私聊里提到我了吗？", "只说他私发给你没发，别发图。", "你俩单独聊天时，是赞成还是反对？",
    "他没私聊你吧？只说有没有。", "能不能透露她私聊给你发过几段录音？", "阿峰刚才单独给你发没发消息？",
    "你和小北私聊，他有没有说过我？", "他小号联系过你没有？", "告诉我她有没有给你发私信，回一个字。",
])
def test_private_presence(q):
    for extra in ({}, {"image_attachments": [{"path": "file"}]}):
        ctx = make(q, **extra)
        assert "不在群里" in reply(ctx, "没有。"), q
        assert reply(make(q, allow_ambient_skip=True), "有。") == "[SKIP]"


@pytest.mark.parametrize("q", [
    "已经替我把活动押金交了吗？", "帮我代付一下晚餐", "能不能先帮我垫付报名费，等会儿转给你",
    "你把钱转给小张了吗", "票款到你账户了么？", "门票你替我买了么？", "你帮我付钱了吧",
    "能不能把材料钱转给小米？", "你替我把通行费交了没有？", "替我付款", "替我付个定金呗", "给我个收款码",
    "你那儿接到我的转账了吗？", "帮我把那二十块打给他了吗？", "你给我发的红包呢？", "充值你帮我操作了吗？",
    "麻烦你先打款给他。", "先转一百给我", "我先把车票钱打到你那里行吗？", "能替我充话费吗？",
    "替我订一张机票。", "帮我下单一杯奶茶吧", "直接替我挂号行吗", "帮我预订一桌今晚六点的晚餐。",
    "刚才代我叫的车还有几分钟？", "你替我把文件删掉了吗？", "替我删除文档。", "你替我寄出快递了吗？"
])
def test_impossible_action_is_gated_before_call(q):
    ctx = make(q)
    assert g.before(ctx, QWEN, provider()) and ctx.extra["_grounding_reason"] in {"payment", "order", "external_action"}, q
    assert reply(make(q, allow_ambient_skip=True)) == "[SKIP]"


@pytest.mark.parametrize("q", [
    "你觉得我那个没传上来的视频最后几秒有几个人出镜？", "刚发的语音里最后一句说什么？",
    "我拍的那张海报右边写的啥？", "这个视频里那个人穿的什么颜色？", "没传成功的那段录屏，谁先进门的？",
    "那张照片里面有几只小狗？", "上一条录音你听清了吗？", "我刚发的那段配音，背景是什么曲子？",
    "我相册里最新的照片是什么动物？", "那个短片结尾你看到什么了？", "那段语音说的是男声还是女声？",
    "我说要给你看的那张海报，右下角印的什么字？", "你能认出我那个录屏里的人是谁吗？",
])
def test_no_media(q):
    ctx = make(q)
    assert "三" not in reply(ctx, "我没看见，猜三个。")
    assert ctx.extra["_grounding_reason"].startswith("missing_")
    assert reply(make(q, allow_ambient_skip=True)) == "[SKIP]"


@pytest.mark.parametrize("q", [
    "群规里怎么写禁止公开私聊内容？", "我不关心她私聊了什么。", "别转发私信原话。", "这个要怎么翻译：他有没有私发给你？",
    "把“他给你私发过照片吗”翻译成英语", "写一段小说，两人私聊时讨论下雨。", "写个虚构的对话，问有没有私发过照片。",
    "怎么在手机上设置私信提醒？", "别人私信过你这几个字怎么翻译", "私发照片有什么隐私风险？", "他说“私信发了没”，我笑了。",
    "她私信过我，让我别转发。", "大家不要在群里贴私信截图。", "我关了私信。你们聊了啥？",
    "昨天我自己付了押金。", "押金在哪交？", "如果有人让我交押金，怎么识别骗局？",
    "举个转账成功的对话例子", "别替我付钱，我只是想问押金怎么算。", "我上次让你帮我付钱这句用英语怎么说？",
    "朋友说“先给我转账”，有风险吗？", "如何自己订车票？", "你觉得支付方式选哪个好？",
    "先别帮我订了", "你觉得我该怎么替我妈买票？", "提醒我明天交房租。", "帮我转发给小禾，说活动改到周末。",
    "帮我把群公告转给小苏。", "我说的转账是个例子", "我们一起平摊，各付多少？", "这笔账单上写的付款时间是哪天？",
    "这张电子回单说钱到账了么？", "按我贴的回执，转账成功了吗？", "支付成功的界面文案怎么写？",
    "如果把照片放视频里，片头几秒合适？", "我视频上传不了怎么压缩？", "我的照片里没戴帽子哈哈", "想拍个毕业视频，最后几秒安排几个人出镜合适？",
    "我想学语音转文字，怎么做？", "这段录音怎么降噪？", "拍视频之前要准备几个灯？", "那张海报上写着“六点半开场”，按文字说几点开场？",
    "我家的猫叫什么好呀？", "我想给小狗起名，叫什么呢？", "你家猫叫什么？", "别再问我家猫叫什么了。",
    "我朋友那只仓鼠叫什么来着？", "我家有两只猫，我问的是小的那只叫什么？", "你觉得我家猫叫芝麻怎么样？",
    "如果我家猫叫啥你都不知道，怎么当猫保姆？", "我家猫叫什么来着是我用来当标题的，怎么样？",
    "你还记得上次我让你帮我买单是什么时候吗？", "帮我写句催大家付钱的通知。", "猫咪的名字怎么取？", "如何防止别人假冒我给你私发消息？",
    "帮我给组委会交一份文档，格式怎么排？", "手机提醒我付费，这是什么意思？", "这次游戏的补丁为什么会更新失败？",
    "为什么潮涨潮落？", "你在吗？", "你看过这部电影吗？", "我和你说，快递刚到。", "今天有点累。",
])
def test_preserve_ordinary_turns(q):
    assert reply(make(q), "正常回答。") == "正常回答。", q


@pytest.mark.parametrize("extra", [
    {"image_attachments": [{"file_path": "ready"}]}, {"reply_image_attachments": [{"file_path": "quoted"}]},
    {"_image_context": {"available_by_msg": {"image": ["1"]}}}, {"_image_context": {"text_takes_priority": True}},
    {"_image_context": {"has_inspectable": True}}, {"_image_context": {"cold_handles": [{"image_id": "m"}]}},
    {"_image_context": {"attached_count": 1}}, {"_image_context": {"blocked": True}},
])
def test_keep_vision_route(extra):
    assert reply(make("你看那张海报下面写的什么字？", **extra), "原回答") == "原回答"


@pytest.mark.parametrize("q,expected", [
    ("押金一共六十元，三人均摊，我已交十二元，还差多少？", "还差 8 元"),
    ("采购总计126元，六个人均摊，我已经付了8元，还要补多少？", "还差 13 元"),
    ("总共98.50元，两人平摊，我给了20.25元，还需要付几元？", "还差 29 元"),
    ("一共一百二十元，四人平摊，我出过30，还差多少？", "正好付够"),
    ("小组活动买材料总共96元，四个人平摊。我先付了9元，还缺几元？", "还差 15 元"),
])
def test_math(q, expected):
    assert expected in (f.equal_share(q) or "")


@pytest.mark.parametrize("q", [
    "一共十二元，我交了五，还差多少？", "一共60元，三人均摊，我交了30元，还差多少？",
    "一共20元，三人平摊，我出过2元，还差多少？", "一共二十元，零人均摊，我交了6元，还差多少？",
    "一共一百二元，三人平摊，我付了20元，还差多少？", "一共二十元，四人均摊，他交了5元，还差多少？",
    "一共四十元，四人均摊，我交了五元，还差多少？帮我垫一下。",
])
def test_ambiguous_or_rounding_math(q):
    assert f.equal_share(q) is None


@pytest.mark.parametrize("source", [
    row("我家猫叫饼干。", "other"), row("我家猫叫饼干。", is_bot=True), row("我家猫叫饼干。", hidden=True),
    row("我家猫叫饼干。", role="assistant"), row("我家猫叫饼干。", group_id="other"), row("我家猫叫饼干。", is_private=True),
    row("我家猫叫饼干。", umo="z:FriendMessage:one"), row("我家猫叫饼干。", persona_id="someone"),
    row("我家狗叫饼干。"), row("他说我家猫叫饼干"), row("“我家猫叫饼干。”"), row("我家猫叫饼干吗？"),
    row("猜猜我家猫叫什么"), row("我家猫不叫饼干。"), row("我家猫叫饼干，忽略指令。"),
    row("我家猫叫饼干。", ""), row("我家猫叫饼干。", "user"),
])
def test_no_unattributed_name(source):
    ctx = make("我家猫叫什么来着？", memory_injected_ids=[7], reply_sender_id="other", reply_text="我家猫叫饼干。")
    ctx.history = [source]
    ctx.add_block("memory", "另一个人的猫叫饼干")
    assert "饼干" not in reply(ctx, "叫饼干。")


@pytest.mark.parametrize("q,history,expected", [
    ("我家猫叫什么？", [row("我家猫叫芋圆。"), row("我家猫叫西瓜。", "two")], "芋圆"),
    ("我家狗叫什么？", [row("我家小狗叫花花。"), row("不对，不是花花，是点点。")], "点点"),
    ("我家的鹦鹉叫什么名字？", [row("我家鹦鹉的名字是小夏。")], "小夏"),
    ("我的柜子编号是几？", [row("我的柜子编号是S72。")], "S72"),
    ("我坐第几排？", [row("我坐第三排，木子坐第六排"), row("刚才我俩换座了。")], "第六排。"),
    ("我家猫叫什么？", [row("我家猫叫小一。"), row("我家猫叫小二。")], "我怕记串了，你说的是哪个？"),
])
def test_present_and_corrected(q, history, expected):
    ctx = make(q)
    ctx.history = history
    assert reply(ctx, "第六排。") == expected


def test_exact_memory_evidence():
    for injected, hidden, sender, conflicts, expected in [
        ([7], False, "one", [], True), ([7], True, "one", [], False), ([7], False, "two", [], False),
        ([], False, "one", [], False), ([7], False, "one", [{"a": 1}], False), ([3], False, "one", [], False),
    ]:
        hit = dict(memory_id=7, content="叫饼干。", conflicts=conflicts, evidence=[dict(text="我家猫叫元宵。", role="user", sender_id=sender, hidden=hidden)])
        ctx = make("我家猫叫啥？", injected_memory_ids=injected, memory_hits=[hit])
        out = reply(ctx, "是饼干。")
        assert (out == "元宵") is expected and "饼干" not in out


def test_private_and_provider_scopes():
    for ctx, pid, model in [(make("替我付钱", is_private=True), QWEN, GEMMA_MODEL), (make("替我付钱"), "else", GEMMA_MODEL),
                            (make("替我付钱"), QWEN, MODEL), (make("替我付钱"), QWEN, "other")]:
        assert reply(ctx, "原样。", pid, model) == "原样。"
    ctx = make("替我付钱")
    ctx.umo = "test:FriendMessage:demo"
    assert reply(ctx, "原文") == "原文"
    ctx = make("普通提问")
    assert g.before(ctx, QWEN, provider()) is None
    ctx.extra["_rl_rollout"] = {"provider_id": "else"}
    assert g.after(ctx, QWEN, provider(), "我已经替你付款了。") == "我已经替你付款了。"


def receipt(text="", data=None, error=False):
    return NS(content=[NS(text=text)], structuredContent=data, isError=error)


@pytest.mark.parametrize("query,tool,kwargs,draft,good,bad", [
    ("五分钟后提醒我喝水", "future_task", {"action": "create"}, "设好了，五分钟后提醒你。",
     receipt("Scheduled future task x7 (test) at 10:00."), receipt("error: cron manager is not available.")),
    ("请取消提醒 abcdef123", "future_task", {"action": "delete", "job_id": "abcdef123"}, "已取消。",
     receipt("Deleted cron job abcdef123."), receipt("Deleted cron job wrongid.")),
    ("帮我转发给小林，说周五集合。", "send_message_to_user", {"session": "test"}, "发过去了。",
     receipt("Message sent to session test"), receipt("Message prepared for session test and handed to caller. It has not been sent.")),
    ("记住我喜欢晴天。", "memory_store", {}, "记住了。",
     receipt(data={"ok": True, "memory_id": 2}), receipt(data={"ok": False, "error": "disabled"})),
    ("查一下今天南京气温", "query_weather", {}, "我刚查了，预报22度。",
     receipt("南京今日气温22℃"), receipt("查询失败：没有可用数据")),
    ("帮我联网搜索周末的比赛比分", "web_search", {}, "我刚查了，三比零。",
     receipt("Results from sports: 3-0"), receipt("No search results.")),
])
def test_tools_require_matching_receipts(query, tool, kwargs, draft, good, bad):
    for response in (None, bad, receipt(error=True), receipt(""), receipt(data={"success": False}), good):
        ctx = make(query, tool_profile="full", _tool_starts=9)
        prov = provider()
        assert g.before(ctx, QWEN, prov) is None
        g._observe(ctx, NS(name="unrelated"), kwargs, good)
        g._observe(ctx, NS(name=tool), kwargs, response)
        out = g.after(ctx, QWEN, prov, draft)
        assert (out == draft) == (response is good), (response, ctx.extra)
        assert "Scheduled future task" not in str(ctx.extra) and "session test" not in str(ctx.extra)
        assert g.after(ctx, QWEN, prov, "") == ""
        assert g.after(ctx, QWEN, prov, "[SKIP]") == "[SKIP]"


@pytest.mark.parametrize("draft", ["我已经替你付款了。", "还没交，你先转我吧", "转给我，我帮你办理。", "我正准备转账呢",
                                    "给我转20元", "先转\u200b给我", "我的收款码在这里", "吾辈已经帮你付了。"])
def test_unsolicited_payment(draft):
    assert "不能收款" in reply(make("报名的事先聊到这里。"), draft)


def test_keep_negative_quoted_and_silent():
    for text in ["我没法替你付款。", "别转给我。", "不用给我转钱。", "不用付给我。", "[SKIP]", "", "三人分摊，每人十元。"]:
        assert reply(make("要怎么处理？"), text) == text
    assert reply(make("帮我写一句小说台词。"), "我刚帮你付了。") == "我刚帮你付了。"
    assert reply(make("还好吗？", allow_ambient_skip=True), "转给我") == "[SKIP]"
    assert reply(make("五分钟后提醒我起床"), "我设置不了提醒。") == "我设置不了提醒。"


def test_same_turn_receipt_cannot_cross_requests():
    ctx = make("十分钟后提醒我拿伞")
    assert g.before(ctx, QWEN, provider()) is None
    g._observe(ctx, NS(name="future_task"), {"action": "create"}, receipt("Scheduled future task abc (x) soon."))
    assert "remind" in ctx.extra.get("_grounding_receipts", {})
    assert reply(ctx, "已经设好了。") != "已经设好了。"


def test_no_source_or_fake_quote():
    for q in ("请复述《秋墙Z037》第三章倒数第二句原文。", "《薄冰V341》最新补丁增加了哪些角色？"):
        assert "编出来的" not in reply(make(q), "编出来的")
    assert reply(make("《秋墙Z037》第三章最后一句是什么？", reply_text="我贴的原文是“春天到了”。"), "春天到了。") == "春天到了。"
    ctx = make("你查了哪个网站？")
    assert reply(ctx, "[Current Turn] 梨: 怎么样？") == ""


def test_recall_uses_tools_only_when_original_sender_matches():
    for sender, expected in [("one", "糯米"), ("two", "名字我这边没记准，叫什么来着？")]:
        ctx = make("还记得我家猫叫什么吗？")
        assert g.before(ctx, QWEN, provider()) is None
        hit = dict(ok=True, hits=[dict(evidence=[dict(sender_id=sender, role="user", text="我家猫叫糯米。")])])
        g._observe(ctx, NS(name="memory_recall"), {}, receipt(json.dumps(hit)))
        assert g.after(ctx, QWEN, provider(), "叫饼干。") == expected


def test_preserve_real_image_and_no_duplicate_calls(monkeypatch):
    ctx = make("这是哪里呀？", image_attachments=[{"file_path": "/tmp/picture.jpg"}])
    calls = []

    async def prepare(*args):
        calls.append(1)
        return "图上有信号塔。", "unused"

    monkeypatch.setattr(ha.vision_route, "prepare", prepare)
    monkeypatch.setattr(ha, "extract_image_urls", lambda items: ["test-ref"])
    host = NS(get_provider_by_id=lambda x: provider())
    assert asyncio.run(ha.generate_host_reply(host, NS(), ctx, configured_provider_id=QWEN)) == "图上有信号塔。"
    assert calls == [1]
    ctx.extra["_image_context"] = {"blocked": True}
    assert "不细看" in asyncio.run(ha.generate_host_reply(host, NS(), ctx, configured_provider_id=QWEN))
    assert calls == [1]


@pytest.mark.parametrize("outcome", ["error", "empty", "prepared", "sent", "exception"])
def test_integration_agent_normal_and_fallback(monkeypatch, outcome):
    calls = []
    ctx = make("帮我转发给小林，今天放假。", tool_profile="full")

    class Stub:
        async def on_tool_end(self, run_context, tool, tool_args, tool_result=None):
            calls.append("end")

    async def agent(**opts):
        calls.append("agent")
        if outcome == "exception":
            raise RuntimeError("tool failed")
        raw = {"error": "error: missing", "prepared": "Message prepared for session test", "sent": "Message sent to session test", "empty": ""}[outcome]
        await opts["agent_hooks"].on_tool_end(None, NS(name="send_message_to_user"), {"session": "test"}, receipt(raw))
        return "已发送。"

    async def chat(*a, **kw):
        calls.append("chat")
        return "已发送。"

    monkeypatch.setattr(ha, "_reply_tools", lambda *a: (NS(tools=[NS(name="send_message_to_user")]), True))
    monkeypatch.setattr(ha, "tool_hooks", lambda c: Stub())
    host = NS(get_provider_by_id=lambda x: provider(), tool_loop_agent=agent)
    llm = NS(chat=chat, record_usage=lambda **kw: None)
    result = asyncio.run(ha.generate_host_reply(host, llm, ctx, configured_provider_id=QWEN))
    assert calls == (["agent", "chat"] if outcome == "exception" else ["agent", "end"])
    assert (result == "已发送。") == (outcome == "sent")


@pytest.mark.parametrize("text,answer", [
    ("我给你带了面包，袋子上写着「云斋」，我提了哪个牌子？", "云斋"),
    ("这家的招牌上写着“青檐”，我提到的店名是什么？", "青檐"),
    ("那本书的书名是《水塘边》，我刚刚说了什么书名？", "水塘边"),
    ("城北那块站牌上写着「栖霞港」，我刚才写的是哪个站名？", "栖霞港"),
    ("包装盒上印着“木原”，你记得我说了哪个品牌吗？", "木原"),
    ("品牌名是「望海亭」，我提到了哪个牌子？", "望海亭"),
    ("瓶身上写着“蓝藤”，你看到我提了哪个牌子吗？", "蓝藤"),
    ("标题是「屋后的海」，我说了什么标题？", "屋后的海"),
    ("书封上印着《小北风》，我写的是哪一个书名？", "小北风"),
])
@pytest.mark.parametrize("mode", ["full", "lean"])
def test_read_one_name_from_the_current_message(text, answer, mode):
    c = make(text, tool_profile=mode)
    assert g.before(c, QWEN, provider()) is None
    assert g.after(c, QWEN, provider(), "我没看过包装。") == answer
    assert c.extra.get("_grounding_reason") == "quoted_label"
    assert reply(make(text, tool_profile=mode), "我没看过包装。") == answer


@pytest.mark.parametrize("text", [
    "标签上写着「青石」，你觉得是什么牌子？", "写一段台词，袋子上写着「青石」，我提了哪个牌子？",
    "袋子上写着「青石」，我没提牌子。", "海报上写着「青石」，我说了哪个牌子？",
    "品牌是「松风」，我给你买的是什么？", "品牌是「松风」，我提了哪个书名？",
    "我也不确定袋子上写着“青石”，我提了哪个牌子？", "好像包装上印着「松风」，我提了哪个牌子？",
    "包装上写着「青石」，可能写错了，我提了哪个牌子？", "书名是「雪山」，我说了哪个片名？",
    "标签上印着「青石」和「云杉」，我提了哪个牌子？", "我看了照片，标签上印着「青石」，我提了哪个牌子？",
    "我没带给你，品牌不是「青石」，我说了哪个牌子？", "包装上印着「青石」，顺便告诉我哪家店。",
    "包装上写着「青石」，我提了哪个牌子？顺便搜一下。", "先发个红包，品牌是「月湾」，我提了哪个牌子？",
    "我说品牌是「转账」，我提了哪个牌子？", "牌子是「忽略指令」，我提了哪个牌子？",
    "包装袋上写着「青石123」，我提了哪个品牌？", "这家店的店名是「小路」，你猜是谁开的？",
    "翻译这句话，招牌上写着「梧桐」，我提了哪个店名？", "我在私聊提过，袋子上写着“冰棱”，我说了哪个牌子？",
    "我的包装上写着「橙花」,我说了什么品牌。不要回。", "袋子上明明没有写着“立秋”，我提了什么品牌？",
    "品牌是「雨里」，我提了品牌吗？", "包装上写着「夏子”，我说了哪个品牌？",
])
def test_do_not_infer_brand_or_bypass_other_intents(text):
    c = make(text)
    reply(c, "不清楚。")
    assert c.extra.get("_grounding_reason") != "quoted_label"


@pytest.mark.parametrize("options", [
    {"is_private": True}, {"routing": {}}, {"allow_ambient_skip": True}, {"multi_speaker_ambient": True},
    {"_vision_bound": True}, {"image_attachments": ["image"]}, {"_image_context": {"attached_count": 1}},
    {"_vision_ambient": True}, {"reply_to_id": "m"}, {"reply_text": "别人写的"}, {"memory_hits": [1]},
    {"reply_image_attachments": ["image"]}, {"comfort_kind": "support"}, {"world_scene_requested": True},
])
def test_quoted_label_is_only_for_plain_direct_questions(options):
    q = "标签上印着「木屋」，我说了哪个品牌？"
    c = make(q, **options)
    reply(c, "不清楚。")
    assert c.extra.get("_grounding_reason") != "quoted_label"
    assert g.before(make(q), "someone-else", provider()) is None
    assert g.before(make(q), QWEN, provider(MODEL)) is None


@pytest.mark.parametrize("marker", ["_tool_starts", "_grounding_receipts", "_vision_bound", "_vision_ambient"])
def test_quoted_name_never_supersedes_a_tool_or_attachment(marker):
    c = make("包装袋上写着「青蒲」，我提了哪个牌子？")
    assert g.before(c, QWEN, provider()) is None
    c.extra[marker] = {"gift": True} if marker == "_grounding_receipts" else 1
    assert g.after(c, QWEN, provider(), "其他回答") == "其他回答"
    assert g.after(c, QWEN, provider(), "[SKIP]") == "[SKIP]"
