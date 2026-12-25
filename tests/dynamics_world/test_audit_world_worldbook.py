"""The preview and actual SDK context must account for every injected character."""

import asyncio

import pytest

from chat_dynamics.sdk import ReplyContext, get_hub, reset_hub
from dynamics_world.models import WorldBook, WorldEntry
from dynamics_world.runtime import DynamicsWorldRuntime

TAG = "[worldbook]\n"


@pytest.fixture
def rt(monkeypatch):
    reset_hub()
    runtime = DynamicsWorldRuntime(db_path=":memory:", config={
        "worldbook_max_chars": 500, "max_constant_entries": 1, "worldbook_max_entries": 1,
    })
    monkeypatch.setattr(runtime, "_schedule_weather_refresh", lambda *_: False)
    try:
        yield runtime
    finally:
        runtime.dispose()
        reset_hub()


def preview(rt, **draft):
    return asyncio.run(get_hub().panel.dispatch(
        "POST", "/api/dynamics/world/worldbooks",
        body={"action": "preview", "text": "灯塔", "draft_config": draft},
    ))["data"]


def injected(rt, tier="full"):
    ctx = ReplyContext(umo="group", group_id="1", persona_id="p", trigger_text="灯塔", extra={"context_tier": tier})
    asyncio.run(rt.before_reply_context(ctx))
    return "".join(block for block in ctx.system_blocks if block.startswith(TAG))


def test_w18_oversize_first_entry_is_skipped_and_does_not_consume_quota(rt):
    rt.store.save_worldbook(WorldBook(entries=[
        WorldEntry(uid="huge", name="背景", constant=True, priority=500, content="星" * 1500),
        WorldEntry(uid="short", name="常驻", constant=True, priority=400, content="港口"),
        WorldEntry(uid="long-key", keys=["灯塔"], priority=300, content="浪" * 600),
        WorldEntry(uid="hit", keys=["灯塔"], content="每晚亮灯", behavior="注意船只"),
    ]))
    data = preview(rt)
    assert data["matched_uids"] == ["short", "hit"]
    assert data["skipped_for_budget"] == 2
    assert data["constant_count"] == data["keyword_count"] == 1
    actual = injected(rt)
    assert "• 灯塔：每晚亮灯\n  行为指引：注意船只" in actual and "星" not in actual
    assert data["used_chars"] == len(actual) <= 500
    assert "每晚亮灯" in injected(rt, "standard")
    assert not injected(rt, "minimal")


def test_w18_exact_fit_counts_scenario_labels_behavior_and_sdk_marker(rt):
    entry = WorldEntry(uid="hit", keys=["灯塔", "海"], content="星", behavior="请靠岸", scenarios=["海港"])
    rt.store.save_worldbook(WorldBook(id="one", entries=[entry]))
    base = injected(rt)
    assert "海港" in base and "• 灯塔/海" in base
    entry.content += "月" * (500 - len(base))
    rt.store.save_worldbook(WorldBook(id="one", entries=[entry]))
    block = injected(rt)
    assert len(block) == 500 and block.endswith("保持人设一致。")
    assert preview(rt)["budget_pct"] == 100
    entry.content += "光"
    rt.store.save_worldbook(WorldBook(id="one", entries=[entry]))
    assert not injected(rt)
    empty = preview(rt)
    assert empty["matched_uids"] == [] and not empty["preview"]
    assert empty["used_chars"] == empty["budget_pct"] == 0


def test_w18_draft_templates_are_budgeted_without_altering_live_configuration(rt):
    rt.store.save_worldbook(WorldBook(entries=[
        WorldEntry(uid="small", keys=["灯塔"], content="不截断"),
    ]))
    before = injected(rt)
    data = preview(rt, inject_header="长" * 500, worldbook_max_chars=500)
    assert not data["preview"] and data["skipped_for_budget"] == 1
    assert not data["used_chars"]
    larger = preview(rt, inject_header="长" * 500, worldbook_max_chars=1000)
    assert larger["matched_uids"] == ["small"] and "长" * 500 in larger["preview"]
    assert 500 < larger["used_chars"] <= 1000
    assert injected(rt) == before and "不截断" in before


def test_w18_skipped_duplicates_and_separator_cost(rt):
    rt.store.save_worldbook(WorldBook(entries=[
        WorldEntry(uid="long-title", name="字" * 500, content="重复", priority=500, constant=True),
        WorldEntry(uid="fits", name="短", content="重复", priority=200, constant=True),
        WorldEntry(uid="later", name="次", content="重复", priority=100, constant=True),
        WorldEntry(uid="last", keys=["灯塔"], behavior="低声说"),
    ]))
    data = preview(rt, max_constant_entries=0)
    assert data["matched_uids"] == ["fits", "last"]
    assert "• 短：重复\n• 灯塔：行为指引：低声说" in data["preview"]
    assert data["used_chars"] == len(injected(rt))


def test_w18_standard_context_filters_irrelevant_constants_before_spending_the_budget(rt):
    rt.config_service.update({"worldbook_max_chars": 6000})
    rt.store.save_worldbook(WorldBook(entries=[
        WorldEntry(uid="unrelated", name="厨房", constant=True, content="菜" * 480),
        WorldEntry(uid="hit", keys=["灯塔"], content="白色灯塔" * 30),
    ]))
    short = injected(rt, "standard")
    assert "白色灯塔" in short and "厨房" not in short and len(short) <= 640
    assert "厨房" in injected(rt, "full")
