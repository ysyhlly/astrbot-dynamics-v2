"""L01 and L04. Exercise the actual feedback consumer using synthetic delivery receipts only."""

import asyncio
import time
from types import SimpleNamespace as NS

import pytest

from chat_dynamics.models import CoreConfig
from chat_dynamics.sdk import DynamicsHub, ReplySentEvent
from chat_dynamics.services import CoreDialogueScheduler
from chat_dynamics.services.graph_identity import bind_delivery
from chat_dynamics.store import CoreSessionStore
from visual_media.services.llm_tools import VisualToolSuite
from visual_media.store import StickerFeedbackStore, VisualStore

ROOM = "test:GroupMessage:42"


@pytest.mark.parametrize(("reaction", "at_all", "target", "kind", "positives"), [
    ("小明，哈哈你那张图笑死我了", False, ("peer",), "other", 0),
    ("大家，哈哈你们看这图", False, (), "other", 0),
    ("哈哈明天停电通知", True, (), "other", 0),
    ("哈哈", False, ("bot",), "target", 1),
])
def test_l01_receipt_positive_count_follows_the_current_recipient(tmp_path, reaction, at_all, target, kind, positives):
    async def run():
        hub = DynamicsHub()
        core, media = CoreSessionStore(tmp_path / "core.db"), VisualStore(tmp_path / "media.db")
        core.init()
        media.init()
        feedback = StickerFeedbackStore(media)
        feedback.ensure_tables()
        handle = hub.register_extension("visual_media", "2")
        suite = VisualToolSuite(handle, NS(data_dir=tmp_path / "media"), None, feedback_store=feedback)
        seen, routes = [], []
        handle.on("on_turn_ingested", suite.on_turn_ingested)
        handle.on("on_turn_ingested", seen.append)

        def capture(inp):
            routes.append(inp.routing)
            return inp

        handle.use("before_decision_context", capture)
        scheduler = CoreDialogueScheduler(
            handle=hub.register_extension("chat_dynamics", "2"),
            config=CoreConfig(bot_names=["安安"], takeover_all=True, shadow_mode=True),
            store=core,
        )
        scheduler.router.threadlm_enabled = False
        try:
            dag = scheduler._get_or_create_session(ROOM, group_id="42", persona_id="p", bot_id="bot").dag
            now = time.time()
            dag.add_message(msg_id="q", user_id="a", sender_name="甲", text="发张图", timestamp=now - 5)
            bot = dag.add_message(
                msg_id="sent", user_id="bot", sender_name="安安", text="[图片]", is_bot=True,
                timestamp=now - 4, reply_to_id="q",
            )
            attachment = {"type": "sticker", "sticker_id": "s", "platform_msg_ids": ["receipt"]}
            bind_delivery(dag, bot, ["receipt"], [], [attachment])
            await suite.after_reply_sent(ReplySentEvent(
                ROOM, "42", "", persona_id="p", timestamp=now - 4,
                metadata={
                    "bot_msg_id": "sent", "platform_msg_ids": ["receipt"], "staged_sticker_ids": ["s"],
                    "attachments": [attachment], "delivery_status": "sent",
                },
            ))
            dag.add_message(msg_id="peer-image", user_id="peer", sender_name="小明", text="[图片]", timestamp=now - 1)
            await scheduler.ingest_message(
                umo=ROOM, group_id="42", user_id="a", sender_name="甲", text=reaction, msg_id="m",
                persona_id="p", bot_id="bot", immediate=True, metadata={"at_all": at_all},
            )
            assert seen[0].metadata["feedback_target"]["kind"] == kind
            assert routes[0].addressee_ids == target
            score = feedback.get_sticker_effectiveness("s")
            assert score["confirmed_count"] == 1 and score["positive_count"] == positives
        finally:
            await scheduler.close()
            handle.dispose()
            core.close()
            media.close()

    asyncio.run(run())
