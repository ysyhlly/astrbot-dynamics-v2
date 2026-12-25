"""Cross-path cases for broadcast, explicit recipients, early stops and replayed turns."""

import asyncio

import pytest
from test_audit_core_lifecycle import ROOM, scene

from chat_dynamics.models import DebounceItem, DebounceResult
from chat_dynamics.services.conversation_dag import ConversationDAG
from chat_dynamics.services.room_rhythm import plan_batch_turns
from dynamics_memory.main import DynamicsMemoryPlugin


@pytest.mark.parametrize("sender", ["a", "b"])
@pytest.mark.parametrize("order", ["before", "after"])
@pytest.mark.parametrize("recipient", ["all", "bot", "someone"])
def test_l04_c05_l01_only_the_addressed_question_owns_the_batch(sender, order, recipient):
    dag = ConversationDAG(ROOM)
    items = []
    rows = [
        ("question", "a", "周三几点开会？", ["bot"], {}),
        ("notice", sender, "安安，明天停电通知", [] if recipient == "all" else [recipient], {"at_all": True}),
    ]
    for i, (mid, uid, text, mentioned, meta) in enumerate(rows if order == "after" else reversed(rows)):
        dag.add_message(msg_id=mid, user_id=uid, sender_name=uid, text=text, timestamp=i + 1,
                        mentioned_users=mentioned, is_bot=False, metadata=meta)
        items.append(DebounceItem(text, None, i + 1, mid, user_id=uid, sender_name=uid, mentioned_users=mentioned))
    batch = DebounceResult(ROOM, "a", "\n".join(t.text for t in items), items, {})
    plans = plan_batch_turns(batch, bot_id="bot", bot_names=("安安",), dag=dag)
    ids = sorted(item.msg_id for plan in plans for item in plan.target_items)
    assert ids == (["notice", "question"] if recipient == "bot" else ["question"])
    if recipient != "bot":
        assert plans[0].primary_item.msg_id == "question"
        assert plans[0].consolidated_text == "周三几点开会？"
        assert [it.msg_id for it in plans[0].background_items] == ["notice"]


@pytest.mark.parametrize("at_all", [False, True])
def test_c01_c03_l04_m10_replayed_stop_uses_original_recipient_once(tmp_path, at_all):
    async def run():
        async with scene(tmp_path) as s:
            memory = DynamicsMemoryPlugin(hub=s.core.hub, data_dir=tmp_path / "memory")
            memory.config.update(enable_vectors=False, enable_rerank=False, followup_queue_enabled=False)
            try:
                await s.enter("question", immediate=False)
                await asyncio.gather(*(
                    s.enter("stop", "别回了", at=False, immediate=False, metadata={"at_all": at_all})
                    for _ in range(6)
                ))
                await s.core.debounce.flush_session(ROOM)
                assert [row[2] for row in s.sent] == (["question"] if at_all else [])
                assert [ev.message_id for ev in s.ingested] == ["question", "stop"]
                assert s.ingested[-1].metadata.get("at_all", False) == at_all
                # The next request belongs to the new turn. A late redelivery cannot cancel it.
                await s.enter("next", "周五呢？", immediate=False)
                await s.enter("stop", "别回了", at=False, immediate=False)
                await s.core.debounce.flush_session(ROOM)
                assert s.sent[-1][2] == "next"
                rows = memory.store.fetchall("SELECT message_id FROM evidence WHERE role='user' ORDER BY id")
                assert [r["message_id"] for r in rows] == ["question", "stop", "next"]
            finally:
                memory.dispose()

    asyncio.run(run())
