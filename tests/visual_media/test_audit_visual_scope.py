"""V11–V13. Exercise session policy with a real store and an isolated SDK hub."""

import asyncio
from types import SimpleNamespace

import pytest

from chat_dynamics.sdk import ReplyContext, ReplyDraft, reset_hub
from visual_media.models import StickerEntry
from visual_media.runtime import VisualMediaRuntime

GROUP = "qq:GroupMessage:123"
PRIVATE = "qq:FriendMessage:123"


@pytest.fixture
def media(tmp_path):
    reset_hub()
    rt = VisualMediaRuntime(tmp_path, {"enable_embedding_search": False, "image_provider": "mock"})
    rt.start()
    try:
        path = tmp_path / "cat.png"
        path.write_bytes(b"local sticker")
        rt.store.upsert_sticker(StickerEntry("cat", "cat-sha", str(path), description="开心 大笑 哈哈"))
        yield rt
    finally:
        rt.stop()
        reset_hub()


@pytest.mark.parametrize("mode", ["whitelist_first", "blacklist_first"])
@pytest.mark.parametrize("listed", ["123", GROUP, "other:GroupMessage:123"])
@pytest.mark.parametrize("allow", [True, False])
def test_send_filter_has_one_answer_for_preview_draft_and_explicit_tool(media, mode, listed, allow):
    media.config["send_target_filter_mode"] = mode
    media.config["send_target_whitelist" if allow else "send_target_blacklist"] = [listed]
    expected = allow == (listed in {"123", GROUP})

    async def run():
        ctx = ReplyContext(GROUP, "123", "anan", "哈哈开心", extra={"decision": {"action": "reply"}})
        await media.tools.before_reply_context(ctx)
        draft = ReplyDraft(GROUP, "123", "anan", "[MEME:s1]",
                           metadata={"visual_sticker_ids": ("cat",), "visual_sticker_aliases": {"s1": "cat"}})
        await media.tools.after_reply_draft(draft)
        explicit = await media.tools.tool_send_sticker("cat", scope_key=GROUP, persona_id="anan")
        assert bool(ctx.extra.get("visual_sticker_candidates")) == expected
        assert bool(draft.attachments) == expected
        assert explicit["ok"] == expected
        assert draft.text == ""

    asyncio.run(run())


@pytest.mark.parametrize("listed", ["123", "qq:GroupMessage:77_123"])
def test_bound_member_session_still_respects_group_and_full_umo(media, listed):
    media.config["send_target_whitelist"] = [listed]
    scope = "qq:GroupMessage:77_123"
    ctx = ReplyContext(scope, "123", "anan", "哈哈开心")
    asyncio.run(media.tools.before_reply_context(ctx))
    assert "cat" in ctx.extra["visual_sticker_candidates"]
    assert asyncio.run(media.tools.tool_send_sticker("cat", scope_key=scope))["ok"]
    media.config.update(send_target_whitelist=[], send_target_blacklist=[listed])
    draft = ReplyDraft(scope, "123", "anan", "[MEME:cat]")
    asyncio.run(media.tools.after_reply_draft(draft))
    assert draft.suppress and not draft.attachments
    assert not asyncio.run(media.tools.tool_send_sticker("cat", scope_key=scope))["ok"]


def test_recheck_full_umo_after_prefetch_and_before_attachment(media):
    async def run():
        ctx = ReplyContext(GROUP, "123", "anan", "哈哈开心", extra={"defer_reply_selection": True})
        await media.tools.before_reply_context(ctx)
        assert "_sticker_pool" in ctx.extra
        media.config["send_target_blacklist"] = [GROUP]
        await media.tools.finalize_reply_context(ctx)
        assert not ctx.extra.get("visual_sticker_candidates")
        draft = ReplyDraft(GROUP, "123", "anan", "哈哈[MEME:cat]", metadata={"visual_sticker_ids": ("cat",)})
        await media.tools.after_reply_draft(draft)
        assert draft.text == "哈哈" and not draft.attachments

    asyncio.run(run())


@pytest.mark.parametrize("attached", [[], [{"type": "image", "file_path": "earlier.png"}],
                                      [{"type": "sticker", "sticker_id": "cat", "file_path": "cat.png"}]])
def test_private_tag_preserves_any_existing_attachment(media, attached):
    draft = ReplyDraft(PRIVATE, "", "anan", "哈哈 [MEME:cat]", attachments=list(attached))
    asyncio.run(media.tools.after_reply_draft(draft))
    assert draft.text == "哈哈" and not draft.suppress
    if attached:
        assert draft.attachments == attached and "visual_sticker_staged" not in draft.metadata
    else:
        assert [att["sticker_id"] for att in draft.attachments] == ["cat"]


def test_default_rate_is_per_session_and_user_rule_is_still_global(media):
    media.config.update(default_rate_limit_enabled=True, default_rate_limit_period_seconds=60,
                        default_rate_limit_max_requests=1)

    async def run():
        for scope in (GROUP, PRIVATE, "bot2:GroupMessage:123"):
            event = SimpleNamespace(unified_msg_origin=scope, get_sender_id=lambda: "123")
            assert media.commands.precheck_generate(event, "a tree") is None
            job = await media.commands.cmd_generate(event, "a tree")
            assert job["ok"], job
            assert "当前会话" in media.commands.precheck_generate(event, "again")
        assert media.limits.check_allowed(group_id=GROUP, user_id="456")[0] is False
        assert media.gov_store.count_usage(scope_type="user", scope_id="123") == 3
        assert media.gov_store.count_usage() == 3
        media.limits.upsert_rule({"scope_type": "user", "scope_id": "123", "daily_limit": 3})
        allowed, reason = media.limits.check_allowed(group_id="qq:GroupMessage:999", user_id="123")
        assert not allowed and reason.startswith("daily_quota_exceeded")
        assert media.limits.check_allowed(group_id="qq:GroupMessage:999", user_id="456")[0]

    asyncio.run(run())


@pytest.mark.parametrize("job_id", ["group", ""])
def test_user_only_requests_have_independent_session_window(media, job_id):
    media.config.update(default_rate_limit_enabled=True, default_rate_limit_max_requests=1)
    media.limits.record_job(group_id=GROUP, user_id="1", job_id=job_id)
    assert media.limits.check_allowed(user_id="1")[0]
    media.limits.record_job(user_id="1", job_id="user-only")
    assert not media.limits.check_allowed(user_id="1")[0]
    assert media.limits.check_allowed(group_id="qq:FriendMessage:1", user_id="1")[0]
    assert media.gov_store.count_usage(scope_type="user", scope_id="1") == 2
