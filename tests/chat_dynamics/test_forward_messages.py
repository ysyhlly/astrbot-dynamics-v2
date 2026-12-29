import asyncio
from types import SimpleNamespace as NS

from chat_dynamics.services import media_parts as mp


class Bot:
    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.calls = []

    async def call_action(self, action, **params):
        self.calls.append((action, params))
        if self.error:
            raise self.error
        return self.result


def event(bot):
    return NS(bot=bot)


def segment(message_id="42"):
    return {"type": "forward", "data": {"id": message_id}}


def payload(*rows):
    return {"data": {"messages": list(rows)}}


def node(name, text):
    return {"name": name, "content": [{"type": "text", "data": {"text": text}}]}


def test_forward_text_fetches_one_explicit_id_and_keeps_order():
    bot = Bot(payload(node("甲", "第一句"), node("乙", "第二句")))
    text = asyncio.run(mp.forward_text(event(bot), segment()))
    assert text == "甲: 第一句 ｜ 乙: 第二句"
    assert bot.calls == [("get_forward_msg", {"message_id": "42"})]


def test_forward_text_accepts_napcat_template_node_message_field():
    result = {"data": {"messages": [{"nickname": "甲", "message": [{"type": "text", "data": {"text": "模板正文"}}]}]}}
    assert asyncio.run(mp.forward_text(event(Bot(result)), segment())) == "甲: 模板正文"


def test_forward_text_does_not_turn_plain_text_into_action():
    bot = Bot(payload(node("甲", "正文含 43，但不应再次读取")))
    text = asyncio.run(mp.forward_text(event(bot), {"type": "forward", "data": {"text": "正文含 43"}}))
    assert text == "正文含 43"
    assert bot.calls == []


def test_forward_text_supports_expanded_nodes_and_nested_placeholder():
    expanded = {"type": "nodes", "data": {"nodes": [node("甲", "展开"), {"type": "forward", "data": {"id": "nested"}}]}}
    assert mp.forward(expanded) == "甲: 展开 ｜ [合并转发]"


def test_forward_text_failure_keeps_placeholder():
    bot = Bot(error=TimeoutError())
    assert asyncio.run(mp.forward_text(event(bot), segment())) == "[合并转发]"
    assert len(bot.calls) == 1


def test_forward_text_allows_long_records_with_explicit_cap():
    rows = [node("甲", "x" * 1000) for _ in range(100)]
    text = asyncio.run(mp.forward_text(event(Bot(payload(*rows))), segment()))
    assert len(text) <= mp.FORWARD_MAX_CHARS + len(" [合并转发内容已截断]")
    assert "[合并转发内容已截断]" in text


def test_onebot_id_compatibility_and_quote_cache():
    calls = []

    async def call_action(action, **params):
        calls.append((action, params))
        if "id" not in params:
            return {"status": "failed", "retcode": 1400}
        return {"messages": [{"sender": {"nickname": "小雨"}, "message": "末条内容"}]}

    async def run():
        ev = NS(bot=NS(api=NS(call_action=call_action)), get_self_id=lambda: "10")
        parts = [mp.parts(NS(type="Reply", id="98", chain=[NS(type="Forward", id="file-x")]))]
        (kind, part), = mp.reply_forwards(parts)
        assert kind == "forward" and not calls
        cache = {}
        for _ in range(2):
            assert await mp.forward_text(ev, part, cache=cache) == "小雨: 末条内容"
        assert calls == [("get_forward_msg", {"self_id": "10", key: "file-x"}) for key in ("message_id", "id")]

    asyncio.run(run())


def test_inline_forward_keeps_long_text_and_does_not_fetch_again():
    bot = Bot()
    part = dict(segment()["data"], messages=[node("甲", "前" * 5000 + "收尾")])
    assert asyncio.run(mp.forward_text(event(bot), part)).endswith("收尾")
    assert not bot.calls
