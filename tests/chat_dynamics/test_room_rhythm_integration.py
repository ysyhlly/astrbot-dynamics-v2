"""Exercise public-topic accounting and recipient gates through a real scheduler."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from test_rhythm_pacing_and_batch import _make_scheduler

from chat_dynamics.models import ParticipationDecision
from chat_dynamics.sdk import register_extension

ROOM = "qq:GroupMessage:42"
OTHER = "other:GroupMessage:42"
PUBLIC = "今天午饭大家吃火锅还是烤肉好呀？"


@asynccontextmanager
async def session(tmp_path):
    sent = []
    hub, scheduler, store = _make_scheduler(tmp_path, sent_records=sent)
    extension = register_extension("rhythm_tests", "1.0.0", title="Offline decider")
    scene = SimpleNamespace(scheduler=scheduler, sent=sent, inputs=[], reply=False)

    async def decide(inp):
        scene.inputs.append(inp)
        return ParticipationDecision(
            should_reply=scene.reply, action="reply" if scene.reply else "ignore", state="casual",
            length="brief", reason="custom_rule", confidence=1.0, join_probability=1.0,
            target_msg_id=inp.msg_id, backend="third_party",
        )

    extension.register_slot("chat.decider", "room_test", decide, label="Offline")
    hub.slots.set_active("chat.decider", "room_test")
    scheduler.debounce.configure(base_cooldown=5.0, extended_cooldown=10.0)
    scheduler.runtime_tuning["peer_bot_ids"] = ["peer-bot"]
    try:
        yield scene
    finally:
        extension.dispose()
        await scheduler.close()
        store.close()


async def message(scene, mid, text=PUBLIC, **overrides):
    data = dict(umo=ROOM, group_id="42", user_id="a", sender_name="甲", text=text, msg_id=mid,
                persona_id="p", bot_id="bot", immediate=True)
    data.update(overrides)
    assert await scene.scheduler.ingest_message(**data)


def turns(scene, room=ROOM):
    _, _, rhythm = scene.scheduler.room_budget.compute_homeostatic_adjustment(room)
    return rhythm["turns_since_bot_reply"]


@pytest.mark.parametrize("second", ["a", "b"])
def test_one_public_topic_per_flushed_batch(tmp_path, second):
    async def run():
        async with session(tmp_path) as scene:
            await message(scene, "one", immediate=False)
            await message(scene, "two", "楼下刚开了家新店，菜单看着很有意思。", immediate=False,
                          user_id=second, sender_name="乙" if second == "b" else "甲")
            await message(scene, "three", "要不要一起去试试？", immediate=False)
            assert await scene.scheduler.debounce.flush_session(ROOM) == 1
            assert len(scene.inputs) == 1
            assert turns(scene) == 1
            await message(scene, "four", "周末有没有人想一起去植物园看樱花？")
            assert turns(scene) == 2
            assert not scene.sent

    asyncio.run(run())


@pytest.mark.parametrize("options", [
    {"umo": "qq:FriendMessage:a", "group_id": "", "is_private": True},
    {"observe_only": True}, {"mentioned_users": ["bot"]}, {"mentioned_users": ["b"]},
    {"text": "安安，你觉得哪家好吃？"}, {"text": "哈哈"}, {"text": "[图片]"},
    {"user_id": "peer-bot"}, {"reply_to_id": "gone", "metadata": {"reply_to_sender_id": "b"}},
    {"reply_to_id": "bot-quote", "metadata": {"reply_to_sender_id": "bot"}},
], ids=["private", "observe", "mention-bot", "mention-peer", "name", "trivial", "media", "peer-bot",
        "quote-peer", "quote-bot"])
def test_non_public_turn_does_not_advance_silence_relaxation(tmp_path, options):
    async def run():
        async with session(tmp_path) as scene:
            await message(scene, "incoming", **options)
            room = options.get("umo", ROOM)
            assert scene.scheduler.vibe.get_telemetrics(room).sample_size == 1
            assert turns(scene, room) == 0
            assert not scene.sent

    asyncio.run(run())


@pytest.mark.parametrize("profile", [{"presence_knob": "ghost"}, {"shadow_mode": True}])
def test_effective_room_profile_excludes_ghost_and_shadow(tmp_path, profile):
    async def run():
        async with session(tmp_path) as scene:
            scene.scheduler.store.set_kv("group_profiles", {ROOM: profile})
            await message(scene, "quiet")
            assert turns(scene) == 0
            await message(scene, "public", umo=OTHER)
            assert turns(scene, OTHER) == 1

    asyncio.run(run())


def test_recipient_continuation_is_not_another_open_topic(tmp_path):
    async def run():
        async with session(tmp_path) as scene:
            scene.reply = True
            await message(scene, "first")
            assert len(scene.sent) == 1 and turns(scene) == 0
            scene.reply = False
            await message(scene, "follow", "那我也去试试看吧")
            assert scene.inputs[-1].msg_id == "follow" and scene.inputs[-1].routing.ongoing_bot_thread
            assert turns(scene) == 0

    asyncio.run(run())


@pytest.mark.parametrize("changes", [{"persona_id": "new-persona"}, {"bot_id": "new-account"}])
def test_identity_change_resets_only_its_own_budget_and_vibe(tmp_path, changes):
    async def run():
        async with session(tmp_path) as scene:
            for room in (ROOM, OTHER):
                await message(scene, "first", umo=room)
                await message(scene, "second", "明天的天气看起来适合出去骑车。", umo=room)
                assert turns(scene, room) == 2
                assert scene.scheduler.vibe.get_telemetrics(room).sample_size == 2
            await message(scene, "new", **changes)
            assert turns(scene) == 1 and turns(scene, OTHER) == 2
            assert scene.scheduler.vibe.get_telemetrics(ROOM).sample_size == 1
            assert scene.scheduler.vibe.get_telemetrics(OTHER).sample_size == 2

    asyncio.run(run())


@pytest.mark.parametrize("other", [
    {"mentioned_users": ["b"]},
    {"reply_to_id": "prior", "metadata": {"reply_to_sender_id": "b"}},
])
def test_custom_decider_cannot_override_peer_recipient(tmp_path, other):
    async def run():
        async with session(tmp_path) as scene:
            scene.reply = True
            await message(scene, "peer", "你选的那家店在哪里？", **other)
            assert not scene.sent
            assert not scene.scheduler.store.recent_decisions(umo=ROOM, limit=1)[0]["should_reply"]

    asyncio.run(run())


def test_custom_decider_can_reply_to_joint_audience(tmp_path):
    async def run():
        async with session(tmp_path) as scene:
            scene.reply = True
            await message(scene, "both", "你们两个一起帮我选一家吧", mentioned_users=["b", "bot"])
            joint = scene.inputs[-1]
            assert joint.msg_id == "both" and joint.routing.bot_is_addressee
            assert set(joint.routing.addressee_ids) == {"b", "bot"}
            assert len(scene.sent) == 1 and scene.sent[0][0] == ROOM

    asyncio.run(run())


def test_open_group_topic_counts_once_even_if_platform_replays_it(tmp_path):
    async def run():
        async with session(tmp_path) as scene:
            await message(scene, "same")
            await message(scene, "same")
            assert len(scene.inputs) == 1
            assert turns(scene) == 1
            assert scene.scheduler.vibe.get_telemetrics(ROOM).sample_size == 1

    asyncio.run(run())
