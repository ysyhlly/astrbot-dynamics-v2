import asyncio
import json
import time

import pytest

from chat_dynamics.sdk import ReplyContext, get_hub, reset_hub
from chat_dynamics.sdk.project_progress import grounded_progress
from chat_dynamics.services.graph import ConversationDAG, ConversationRouter
from chat_dynamics.services.graph_identity import match_bot_call
from chat_dynamics.services.tool_profiles import predict_prefetch_tier, select_context_tier
from dynamics_world.models import CreativeProject
from dynamics_world.runtime import DynamicsWorldRuntime

ROOM = "qq:GroupMessage:123"
QUESTION = "安安写小说写完了吗"
NAMES = ("夏目安安", "安安")


def test_named_question_matches_but_report_and_wrong_recipient_do_not():
    assert match_bot_call(QUESTION, NAMES) == "安安"
    assert match_bot_call("安安小说写到哪了？", NAMES) == "安安"
    assert not match_bot_call("听说安安小说写完了", NAMES)
    assert not match_bot_call("安安说过她在写小说", NAMES)
    assert not match_bot_call("安安写小说写完了", NAMES)
    assert not match_bot_call("「安安写小说写完了吗」", NAMES)
    dag = ConversationDAG(ROOM)
    n = dag.add_message(msg_id="1", user_id="u", sender_name="u", timestamp=1, text=QUESTION, mentioned_users=["other"])
    route = ConversationRouter().route_deterministic(dag, n, bot_id="b", bot_names=NAMES)[0]
    assert not route.bot_is_addressee
    args = {"is_private": False, "trigger_text": QUESTION}
    assert predict_prefetch_tier(is_direct=True, **args) == select_context_tier(
        action="reply", state="casual", length="normal", **args) == "standard"


@pytest.mark.parametrize("case", ["usable", "old", "hidden", "wrong_room", "other_persona", "commitment", "not_direct", "optout"])
def test_final_recipient_only_public_project_facts(tmp_path, case):
    reset_hub()
    world = DynamicsWorldRuntime(db_path=tmp_path / "world.db", config={"enable_idle_reading": False})
    try:
        work = CreativeProject(persona_id="other" if case == "other_persona" else "p",
            kind="commitment" if case == "commitment" else "story", stage="revision",
            title="不应公开标题", outline="不应公开大纲", parts=[{"text": "不应公开章节内容"}])
        world.store.save_project(work)
        raw = work.to_dict()
        if case == "hidden":
            raw["visibility"] = "private"
        if case == "wrong_room":
            raw["umo"] = "qq:GroupMessage:999"
        if case == "optout":
            world.horizons.horizons_sessions = {"qq:GroupMessage:999"}
        world.store.execute("UPDATE creative_projects SET project_json=?, updated_at=?",
                            (json.dumps(raw), time.time() - (17*86400 if case == "old" else 10)))
        ctx = ReplyContext(ROOM, "123", "p", QUESTION, sender_id="u",
                           extra={"routing": {"bot_is_addressee": case != "not_direct", "vocative_mention": True}})
        asyncio.run(get_hub().bus.run_middleware("finalize_reply_context", ctx))
        assert "不应公开" not in str(ctx.system_blocks) + str(ctx.extra)
        unsafe = "吾辈写到第三章中段了，伏笔马上揭晓。"
        reply = grounded_progress(ctx, unsafe)
        if case == "not_direct":
            assert reply == unsafe and not ctx.system_blocks
        else:
            assert "第三章" not in reply and "伏笔" not in reply
            assert ("修稿" in reply) == (case in {"usable", "old"})
            assert ("上次" in reply) == (case == "old")
            assert grounded_progress(ctx, "[SKIP]") == "[SKIP]"
            assert grounded_progress(ctx, "得翻翻稿子确认一下。") == "得翻翻稿子确认一下。"
    finally:
        world.dispose()
        reset_hub()
