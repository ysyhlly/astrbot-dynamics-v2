"""Exercise the exact host serializer boundary with independent synthetic transports."""
import asyncio
from types import SimpleNamespace as NS

import pytest

from chat_dynamics.services import platform_send as ps


@pytest.mark.parametrize(("receipt", "result"), [
    (True, []), (False, ps.DeliveryRejected), ({"status": "queued"}, ps.DeliveryUncertain),
    (TimeoutError(), ps.DeliveryUncertain), ({"status": "failed"}, ps.DeliveryRejected),
    ({"message_id": "opaque.timestamp:abc"}, ["opaque.timestamp:abc"]),
])
def test_standard_host_delivery_preserves_origin_without_retry(receipt, result):
    calls = []
    origin = "other:GroupMessage:91234"

    async def send(umo, chain):
        calls.append(umo)
        if isinstance(receipt, Exception):
            raise receipt
        return receipt

    ctx = NS(send_message=send, get_platform_inst=lambda _: NS(meta=lambda: NS(name="telegram", id="other")))
    before = ps.receipt_health()
    if isinstance(result, list):
        assert asyncio.run(ps.send_chain_with_receipt(ctx, origin, ["text"])) == result
    else:
        with pytest.raises(result):
            asyncio.run(ps.send_chain_with_receipt(ctx, origin, ["text"]))
    assert calls == [origin] and ps.receipt_health() == before


class Transport:
    def __init__(self):
        self.calls = []

    async def send_group_msg(self, group_id, message):
        self.calls.append((group_id, message))
        await asyncio.sleep(0)
        return {"data": {"message_id": -group_id}}

    async def send_private_msg(self, user_id, message):
        self.calls.append((user_id, message))
        return {"message_id": user_id}


def context(bot):
    async def unexpected(*args, **kwargs):
        raise AssertionError("a dispatched send cannot be retried through the host")

    platform = NS(meta=lambda: NS(id="test", name="aiocqhttp"), get_client=lambda: bot)
    return NS(get_platform_inst=lambda pid: platform if pid == "test" else None, send_message=unexpected)


@pytest.mark.parametrize("forward", [False, True])
def test_host_receipt_captured_even_when_astrbot_returns_none(monkeypatch, forward):
    bot = Transport()
    ctx = context(bot)

    async def dispatch(bot, message_chain, event, is_group, session_id):
        if is_group:
            result = await bot.send_group_msg(group_id=int(session_id), message=message_chain)
        else:
            result = await bot.send_private_msg(user_id=int(session_id), message=message_chain)
        return result if forward else None

    monkeypatch.setattr(ps, "_import_aiocqhttp_message_event", lambda: NS(send_message=dispatch))

    async def run():
        values = await asyncio.gather(*(
            ps.send_chain_with_receipt(ctx, f"test:GroupMessage:98_{i}", ["text"]) for i in range(12, 20)
        ))
        assert values == [[str(-i)] for i in range(12, 20)]
        assert await ps.send_chain_with_receipt(ctx, "test:FriendMessage:42", ["image"]) == ["42"]
        assert len(bot.calls) == 9
        assert "send_group_msg" not in vars(bot)

    asyncio.run(run())


def test_onebot_missing_receipt_and_timeout_do_not_retry(monkeypatch):
    client = Transport()

    async def dispatch(bot, **kwargs):
        return await bot.send_group_msg(group_id=10, message=[])

    monkeypatch.setattr(ps, "_import_aiocqhttp_message_event", lambda: NS(send_message=dispatch))

    async def test():
        for reply in (None, TimeoutError("unconfirmed")):
            async def uncertain(*args, result=reply, **kwargs):
                client.calls.append(kwargs)
                if isinstance(result, Exception):
                    raise result
                return result
            client.send_group_msg = uncertain
            with pytest.raises(ps.DeliveryUncertain):
                await ps.send_chain_with_receipt(context(client), "test:GroupMessage:10", [])
        assert len(client.calls) == 2
        client.call_action = uncertain
        with pytest.raises(ps.DeliveryUncertain):
            await ps.try_send_qq_sticker_with_receipt(context(client), "test:GroupMessage:10", {"url": "https://example.test/i.png"})
        assert len(client.calls) == 3

    asyncio.run(test())


def test_declined_and_non_receipts_are_not_ids():
    assert ps.extract_receipt_msg_ids({"status": "failed", "message_id": 123}) == []
    assert ps.extract_receipt_msg_ids({"retcode": 100, "data": {"message_id": 123}}) == []
    assert ps.extract_receipt_msg_ids({"data": {"message_id": False}}) == []
    assert ps.extract_receipt_msg_ids({"message_id": -100}) == ["-100"]


@pytest.mark.parametrize("receipt", [
    "ok", "unknown", "00", "-0", "１２", {"message_id": "b_local"},
    {"status": "async", "message_id": 11}, {"msg_id": 12, "message_id": 11},
    {"retcode": 1, "status": "async"}, {"retcode": "1", "data": None},
    {"message_id": [7]}, {"message_id": {"msg_id": "42"}},
    {"data": {"message_id": "pending"}}, {"message_id": "wrong", "data": {"message_id": 11}},
    {"parts": [(0, {"message_id": 11}), (1, {})]},
])
def test_onebot_ambiguous_receipt_does_not_count_as_success_or_repeat(monkeypatch, receipt):
    async def dispatch(bot, **kwargs):
        return await bot.send_group_msg(group_id=10, message=[])

    monkeypatch.setattr(ps, "_import_aiocqhttp_message_event", lambda: NS(send_message=dispatch))
    bot = Transport()

    async def respond(*args, **kwargs):
        bot.calls.append(kwargs)
        return receipt

    bot.send_group_msg = bot.call_action = respond
    ctx = context(bot)
    before = ps.receipt_health()

    async def run():
        with pytest.raises(ps.DeliveryUncertain):
            await ps.send_chain_with_receipt(ctx, "test:GroupMessage:10", [])
        with pytest.raises(ps.DeliveryUncertain):
            await ps.try_send_qq_sticker_with_receipt(ctx, "test:GroupMessage:10", {"url": "https://example.test/s.png"})

    asyncio.run(run())
    assert len(bot.calls) == 2
    after = ps.receipt_health()
    assert after.get("confirmed", 0) == before.get("confirmed", 0)
    assert after.get("uncertain", 0) == before.get("uncertain", 0) + 2


def test_onebot_parts_and_signed_ids_are_distinct_from_generic_transport():
    assert ps.extract_receipt_msg_ids({"message_id": "chat:opaque-id"}) == ["chat:opaque-id"]
    parts = {"parts": [(0, {"message_id": -23}), (1, {"message_id": " 42 "})]}
    assert ps._confirmed_ids(parts, captured=[{"message_id": -23}, {"data": {"message_id": "42"}}]) == ["-23", "42"]
    assert ps._confirmed_ids(None, captured=[{"status": "ok", "retcode": 0, "data": {"message_id": "7"}}]) == ["7"]
    assert ps._confirmed_ids({"msg_id": 7, "message_id": "7"}) == ["7"]
    with pytest.raises(ps.DeliveryUncertain):
        ps._confirmed_ids({"message_id": 7}, captured=[{"message_id": 7}, None])
    with pytest.raises(ps.DeliveryUncertain):
        ps._confirmed_ids({"message_id": 7}, captured=[{"message_id": 8}])
    with pytest.raises(ps.DeliveryUncertain):
        ps._confirmed_ids(None, captured=[{"message_id": 7}, {"message_id": 7}])
    with pytest.raises(ps.DeliveryRejected):
        ps._confirmed_ids({"status": " FAILED ", "message_id": 7})
