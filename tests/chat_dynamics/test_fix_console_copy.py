"""Profile preview and compare-and-set with two accounts managing the same group."""

import pytest
from test_scope_instances import A, B, scheduler  # noqa: F401

from chat_dynamics.services.admin_ops import save_group_profile
from chat_dynamics.services.profile_copy import plan


def draft(**values):
    return {"source_group_id": A, "target_group_ids": [B], "source_baseline": {"shadow_mode": False},
            "source_draft": {"shadow_mode": True}, **values}


def test_u03_preview_cancel_commit_and_concurrent_target(scheduler):  # noqa: F811
    s = scheduler
    save_group_profile(s, A, shadow_mode=False)
    preview = plan(s, draft())
    assert preview["rows"][-1]["after"]["shadow_mode"] is True
    assert not s.is_shadow_mode_for("123", umo=A) and not s.is_shadow_mode_for("123", umo=B)
    save_group_profile(s, B, debounce_seconds=7)
    with pytest.raises(ValueError, match="已变化"):
        plan(s, draft(expected=preview["expected"]), apply=True)
    assert s.get_group_profiles()[B]["debounce_seconds"] == 7 and not s.is_shadow_mode_for("123", umo=A)
    result = plan(s, draft(expected=plan(s, draft())["expected"]), apply=True)
    assert result["copied_to"] == [B] and result["saved_source"]
    assert all(s.is_shadow_mode_for("123", umo=key) for key in (A, B))


def test_u03_stored_version_rejects_implicit_go_live(scheduler):  # noqa: F811
    s = scheduler
    save_group_profile(s, "123", shadow_mode=True)
    save_group_profile(s, A, shadow_mode=False)
    payload = {"source_group_id": A, "target_group_ids": [B]}
    preview = plan(s, payload)
    assert preview["rows"][0]["go_live"] and not preview["draft"]
    payload["expected"] = preview["expected"]
    with pytest.raises(ValueError, match="正式发言"):
        plan(s, payload, apply=True)
    assert s.is_shadow_mode_for("123", umo=B)
    plan(s, {**payload, "allow_live": True}, apply=True)
    assert not s.is_shadow_mode_for("123", umo=B)


def test_u03_invalid_draft_no_write_and_rollback_on_error(scheduler, monkeypatch):  # noqa: F811
    save_group_profile(scheduler, A, shadow_mode=False)
    with pytest.raises(ValueError):
        plan(scheduler, draft(source_draft={"debounce_seconds": 19}))
    commit = scheduler.store.set_kv

    def fail(k, v):
        commit(k, v)
        raise RuntimeError("simulated commit error")

    monkeypatch.setattr(scheduler.store, "set_kv", fail)
    with pytest.raises(RuntimeError, match="simulated"):
        plan(scheduler, draft(expected=plan(scheduler, draft())["expected"]), apply=True)
    saved = scheduler.store.get_kv("group_profiles")
    assert B not in saved and not saved[A]["shadow_mode"]
