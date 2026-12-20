import asyncio
import time
from types import SimpleNamespace

import pytest

from chat_dynamics.api import CoreWebHost
from chat_dynamics.main import ChatDynamicsPlugin
from chat_dynamics.models import CoreConfig
from chat_dynamics.sdk import reset_hub
from chat_dynamics.services.admin_ops import copy_group_profile, save_group_profile, toggle_group_scope
from chat_dynamics.services.autonomy_gate import candidate_groups, choice_id, group_for_intent, select_group
from chat_dynamics.services.commands import handle_dynamics_admin
from chat_dynamics.services.console_ops import build_group_matrix
from chat_dynamics.store.autonomy_store import AutonomyRepository

A, B = "A:GroupMessage:123", "B:GroupMessage:123"


@pytest.fixture
def scheduler(tmp_path):
    reset_hub()
    plugin = ChatDynamicsPlugin(object(), config={"takeover_groups": ["123"]}, data_dir=tmp_path)
    try:
        for umo in (A, B):
            plugin.scheduler._get_or_create_session(umo, group_id="123")
        yield plugin.scheduler
    finally:
        asyncio.run(plugin.terminate())
        reset_hub()


def test_same_group_two_bots(scheduler):
    rows = build_group_matrix(scheduler)["items"]
    assert {row["umo"] for row in rows} == {A, B}
    toggle_group_scope(scheduler, "123", False, umo=A)
    save_group_profile(scheduler, "123", umo=A, shadow_mode=True)
    asyncio.run(scheduler.set_cooldown(A, 60))
    rows = {row["umo"]: row for row in build_group_matrix(scheduler)["items"]}
    assert not rows[A]["takeover_enabled"] and rows[B]["takeover_enabled"]
    assert rows[A]["shadow_mode"] and not rows[B]["shadow_mode"]
    assert rows[A]["cooldown_remaining_s"] > 0 == rows[B]["cooldown_remaining_s"]


def test_nested_sources_persist_and_clear(scheduler):
    session = "A:GroupMessage:77_123"
    scheduler._get_or_create_session(session, group_id="123")
    save_group_profile(scheduler, "A:GroupMessage:*", presence_knob="lively", debounce_seconds=5)
    save_group_profile(scheduler, "123", debounce_seconds=4)
    save_group_profile(scheduler, A, shadow_mode=True)
    save_group_profile(scheduler, session, presence_knob="ghost", clear_keys=["shadow_mode"])
    asyncio.run(scheduler.set_cooldown(session, 30))
    scheduler._sessions.pop(session)
    rows = {r["umo"]: r for r in build_group_matrix(scheduler)["items"]}
    assert set(rows) == {A, B, session}
    row = rows[session]
    assert not row["live"] and row["cooldown_remaining_s"] > 0
    assert row["group_id"] == "123" and row["shadow_mode"]
    assert row["presence_knob"] == "ghost" and row["debounce_seconds"] == 4
    assert row["sources"] == {"shadow_mode": A, "debounce_seconds": "123",
                             "presence_knob": session, "takeover": "takeover_groups / 123"}
    assert rows[A]["presence_knob"] == "lively" and rows[B]["presence_knob"] == "sensible"
    save_group_profile(scheduler, session, shadow_mode=False)
    assert not scheduler.is_shadow_mode_for("123", umo=session)
    save_group_profile(scheduler, session, clear_keys=["shadow_mode"])
    assert scheduler.is_shadow_mode_for("123", umo=session)


def test_exclusion_wins_over_all_levels(scheduler):
    sub = "A:GroupMessage:77_123"
    cfg = CoreConfig(takeover_groups=["A:GroupMessage:*"])
    assert cfg.is_scope_enabled("123", umo=sub) and not cfg.is_scope_enabled("123", umo=B)
    cfg.takeover_all = True
    for rule in ["123", "A:GroupMessage:*", A, sub]:
        cfg.exclude_groups = [rule]
        assert not cfg.is_scope_enabled("123", umo=sub)
        assert cfg.is_scope_enabled("123", umo=B) == (rule != "123")
    scheduler.config.exclude_groups = ["123"]
    assert not toggle_group_scope(scheduler, "123", True, umo=A)["enabled"]
    assert scheduler.config.exclude_groups == ["123"]


def test_command_and_web_actions(scheduler):
    ev = SimpleNamespace(unified_msg_origin=A, get_group_id=lambda: "123",
                         get_sender_id=lambda: "1", is_admin=lambda: True)
    asyncio.run(handle_dynamics_admin(scheduler, None, ev, "off"))
    assert scheduler.config.exclude_groups == [A]
    asyncio.run(handle_dynamics_admin(scheduler, None, ev, "shadow", "on"))
    assert scheduler.is_shadow_mode_for("123", umo=A)
    assert not scheduler.is_shadow_mode_for("123", umo=B)
    web = SimpleNamespace(scheduler=scheduler, record_audit=lambda *args: None)
    res = CoreWebHost.post_session_toggle(web, {"umo": A, "group_id": "123", "enabled": True})
    assert res["enabled"] and not scheduler.config.exclude_groups
    CoreWebHost.post_group_profile(web, {"umo": B, "group_id": "123", "presence_knob": "ghost"})
    assert "presence_knob" not in scheduler.get_group_profiles()[A]
    assert scheduler.get_group_profiles()[B]["presence_knob"] == "ghost"
    with pytest.raises(ValueError):
        CoreWebHost.post_session_toggle(web, {"umo": A, "group_id": "999", "enabled": False})


def test_no_private_or_spoofed_group_outreach(scheduler):
    private = "A:FriendMessage:123"
    scheduler.config.private_chat_enabled = True
    scheduler.config.exclude_groups = [A]
    assert scheduler.config.is_scope_enabled("", is_private=True, umo=private)
    assert not scheduler.config.is_scope_enabled("123", umo=private)
    save_group_profile(scheduler, B, shadow_mode=True)
    with pytest.raises(ValueError):
        copy_group_profile(scheduler, B, [A, private])
    assert A not in scheduler.get_group_profiles()
    with pytest.raises(ValueError):
        save_group_profile(scheduler, "123", umo=private, shadow_mode=False)
    for umo, gid, reason in [(private, "123", "scope_mismatch"), (B, "123", "shadow_mode"),
                             ("A:GroupMessage:77_123", "", "scope_disabled"), (A, "456", "scope_mismatch")]:
        result = asyncio.run(scheduler.send_proactive_outreach(umo=umo, group_id=gid, text="test"))
        assert result == {"sent": False, "reason": reason}


def test_candidate_choice_never_falls_back_to_other_bot(scheduler):
    repo = AutonomyRepository(scheduler.store)

    def candidates(allowed):
        return candidate_groups(scheduler, repo, "default", tuning={"autonomy_groups": allowed},
                                now=time.time(), allow_active=True)

    groups = candidates(["123"])
    assert {choice_id(row, groups) for row in groups} == {A, B}
    assert select_group(groups, "123") is None
    assert select_group(groups, B)["umo"] == B
    assert group_for_intent({"target_umos": [B]}, groups) == B
    assert [r["umo"] for r in candidates([A])] == [A]
    assert [r["umo"] for r in candidates(["B:GroupMessage:*"])] == [B]
    save_group_profile(scheduler, B, shadow_mode=True)
    assert group_for_intent({"target_umos": [B]}, candidates([])) == ""
    assert not candidates([B])


def test_outreach_rechecks_at_send_time(scheduler):
    sent = []

    async def send(*args):
        sent.append(args)

    async def change_scope():
        save_group_profile(scheduler, A, shadow_mode=True)
        return True

    scheduler._segment_sender = send
    scheduler._sleep = lambda seconds: asyncio.sleep(0)
    scheduler.runtime_tuning["autonomy_groups"] = [B]
    result = asyncio.run(scheduler.send_proactive_outreach(umo=A, text="test", metadata={"autonomy": True}))
    assert result == {"sent": False, "reason": "scope_disabled"}
    result = asyncio.run(scheduler.send_proactive_outreach(umo=A, text="test", before_segment=change_scope))
    assert not result["sent"] and result["reason"] == "delivery_interrupted"
    assert not sent


def test_config_only_rows_and_inherited_deny(scheduler):
    scheduler._sessions.clear()
    scheduler.config.exclude_groups = ["A:GroupMessage:*"]
    save_group_profile(scheduler, A, presence_knob="ghost")
    save_group_profile(scheduler, B, shadow_mode=True)
    rows = {r["umo"]: r for r in build_group_matrix(scheduler)["items"]}
    assert set(rows) == {A, B}
    assert not rows[A]["bound"] and not rows[A]["takeover_enabled"]
    assert rows[B]["takeover_enabled"] and rows[B]["shadow_mode"]
    assert not toggle_group_scope(scheduler, "123", True, umo=A)["enabled"]
    assert scheduler.config.takeover_groups == ["123"]
    assert scheduler.config.exclude_groups == ["A:GroupMessage:*"]
