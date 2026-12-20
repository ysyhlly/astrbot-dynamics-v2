"""Contract and unit tests for AstrBot Dynamics SDK v2."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from chat_dynamics.sdk import (
    BUILTIN_PROVIDER_ID,
    OFFICIAL_SLOTS,
    SDK_API_VERSION,
    SECRET_MASK,
    ConfigSchemaManager,
    DynamicsHub,
    IdleTickEvent,
    LLMGateway,
    PersonaChangedEvent,
    ReplyContext,
    ReplyDraft,
    ReplySentEvent,
    SQLiteStore,
    TokenUsageRecord,
    TurnEvent,
    estimate_tokens,
    extract_or_estimate_usage,
    get_hub,
    register_extension,
    reset_hub,
)


class _DemoStore(SQLiteStore):
    def _apply_schema(self, conn: sqlite3.Connection, current_version: int) -> None:
        conn.execute("CREATE TABLE IF NOT EXISTS items (id INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT NOT NULL)")


def test_sdk_version_and_six_official_slots() -> None:
    assert SDK_API_VERSION == "2.0"
    assert set(OFFICIAL_SLOTS) == {
        "chat.decider",
        "chat.pacer",
        "memory.retriever",
        "memory.reranker",
        "world.horizon_source",
        "visual.image_backend",
    }
    assert OFFICIAL_SLOTS["world.horizon_source"].mode == "multi"
    assert OFFICIAL_SLOTS["chat.decider"].mode == "single"


def test_event_bus_ordering_and_fail_open() -> None:
    hub = DynamicsHub()
    order: list[str] = []

    h1 = hub.register_extension("plugin_a", "1.0.0")
    h2 = hub.register_extension("plugin_b", "1.0.0")

    async def slow_or_broken(_ev: TurnEvent) -> None:
        order.append("broken")
        raise RuntimeError("boom")

    h2.on("on_turn_ingested", lambda ev: order.append(f"p2:{ev.text}"), priority=20)
    h1.on("on_turn_ingested", slow_or_broken, priority=10)
    h1.on("on_turn_ingested", lambda ev: order.append(f"p1:{ev.text}"), priority=30)

    ev = TurnEvent(umo="qq:group:1", group_id="1", sender_id="u1", sender_name="Alice", text="hi")
    errors = asyncio.run(hub.bus.emit("on_turn_ingested", ev))

    assert order == ["broken", "p2:hi", "p1:hi"]
    assert len(errors) == 1 and errors[0][0] == "plugin_a"

    # Also verify all 4 event types exist and emit cleanly
    assert asyncio.run(hub.bus.emit("after_reply_sent", ReplySentEvent("qq:group:1", "1", "ok"))) == []
    assert asyncio.run(hub.bus.emit("on_idle_tick", IdleTickEvent("qq:group:1", "p1"))) == []
    assert asyncio.run(hub.bus.emit("on_persona_changed", PersonaChangedEvent("qq:group:1", "p1", "p2"))) == []


def test_middleware_pipeline_ordering_and_isolation() -> None:
    hub = DynamicsHub()
    h_mem = hub.register_extension("dynamics_memory", "2.0.0", official=True)
    h_bad = hub.register_extension("bad_third_party", "0.1.0")
    h_world = hub.register_extension("dynamics_world", "2.0.0", official=True)

    def add_mem(ctx: ReplyContext) -> ReplyContext:
        ctx.add_block("memory", "Alice likes green tea")
        return ctx

    def crash_mw(_ctx: ReplyContext) -> ReplyContext:
        raise ValueError("corrupted middleware")

    async def add_world(ctx: ReplyContext) -> None:
        ctx.add_block("world", "Currently sunny afternoon")

    h_mem.use("before_reply_context", add_mem, priority=10)
    h_bad.use("before_reply_context", crash_mw, priority=20)
    h_world.use("before_reply_context", add_world, priority=30)

    ctx = ReplyContext(umo="qq:group:1", group_id="1", persona_id="mika", trigger_text="tea?")
    out = asyncio.run(hub.bus.run_middleware("before_reply_context", ctx))
    assert out.system_blocks == [
        "[memory]\nAlice likes green tea",
        "[world]\nCurrently sunny afternoon",
    ]

    h_mem.use("after_reply_draft", lambda d: setattr(d, "text", d.text + "!") or d, priority=10)
    draft = ReplyDraft(umo="qq:group:1", group_id="1", persona_id="mika", text="Hello")
    out_draft = asyncio.run(hub.bus.run_middleware("after_reply_draft", draft))
    assert out_draft.text == "Hello!"


def test_slot_explicit_opt_in_circuit_breaker_and_dispose() -> None:
    hub = DynamicsHub()
    core = hub.register_extension("chat_dynamics", "2.0.0", official=True)
    third = hub.register_extension("third_party_decider", "1.0.0", title="Custom Decider")

    core.register_slot("chat.decider", BUILTIN_PROVIDER_ID, lambda text: f"builtin:{text}", label="Builtin Decider")
    third.register_slot("chat.decider", "custom_decider", lambda text: f"custom:{text}", label="Custom Decider")

    # 1. Explicit opt-in invariant: installing 3rd-party NEVER auto-hijacks "builtin".
    assert hub.slots.get_active("chat.decider") == BUILTIN_PROVIDER_ID
    assert asyncio.run(hub.slots.invoke("chat.decider", "hello")) == "builtin:hello"

    # 2. Explicit activation switches to 3rd-party provider.
    updated = hub.update_slot("chat.decider", "custom_decider")
    assert updated["slot"]["active"] == "custom_decider"
    assert asyncio.run(hub.slots.invoke("chat.decider", "hello")) == "custom:hello"

    # 3. Dispose hot-reload cleanup auto-falls back to "builtin" and removes candidate.
    third.dispose()
    assert third.disposed is True
    assert hub.slots.get_active("chat.decider") == BUILTIN_PROVIDER_ID
    assert asyncio.run(hub.slots.invoke("chat.decider", "hello")) == "builtin:hello"
    with pytest.raises(RuntimeError):
        third.register_api("GET", "/api/dynamics/custom/ping", lambda: {})


def test_slot_circuit_breaker_fallback_on_exception_and_timeout() -> None:
    hub = DynamicsHub()
    hub.slots = type(hub.slots)(max_failures=2, cooldown_seconds=30.0, default_timeout=0.05)

    core = hub.register_extension("chat_dynamics", "2.0.0", official=True)
    flaky = hub.register_extension("flaky_plugin", "0.1.0")
    calls = {"flaky": 0, "builtin": 0}

    def builtin_fn(x: str) -> str:
        calls["builtin"] += 1
        return f"safe:{x}"

    async def flaky_fn(x: str) -> str:
        calls["flaky"] += 1
        if calls["flaky"] == 1:
            raise RuntimeError("transient error")
        await asyncio.sleep(0.2)
        return f"never:{x}"

    core.register_slot("chat.decider", BUILTIN_PROVIDER_ID, builtin_fn)
    flaky.register_slot("chat.decider", "flaky_decider", flaky_fn)
    hub.update_slot("chat.decider", "flaky_decider")

    # Failure #1 (exception): fail-open immediately to builtin
    assert asyncio.run(hub.slots.invoke("chat.decider", "a")) == "safe:a"
    # Failure #2 (timeout): fail-open to builtin AND trip circuit breaker
    assert asyncio.run(hub.slots.invoke("chat.decider", "b")) == "safe:b"
    assert hub.slots.is_circuit_open("chat.decider", "flaky_decider") is True
    # Call #3: circuit is open, flaky is skipped completely
    assert asyncio.run(hub.slots.invoke("chat.decider", "c")) == "safe:c"
    assert calls == {"flaky": 2, "builtin": 3}

    snap = hub.get_slots_payload()
    decider_slot = next(s for s in snap["slots"] if s["slot_id"] == "chat.decider")
    flaky_cand = next(c for c in decider_slot["candidates"] if c["provider_id"] == "flaky_decider")
    assert flaky_cand["circuit_open"] is True
    assert flaky_cand["error_count"] == 2
    assert flaky_cand["healthy"] is False


def test_multi_select_horizon_source_slot() -> None:
    hub = DynamicsHub()
    world = hub.register_extension("dynamics_world", "2.0.0", official=True)
    third = hub.register_extension("hn_feed", "1.0.0")

    world.register_slot("world.horizon_source", "builtin:rss", lambda: ["rss-1"], label="RSS")
    third.register_slot("world.horizon_source", "hn:top", lambda: ["hn-1"], label="HackerNews")

    # Builtin source is active; 3rd-party requires explicit opt-in
    assert hub.slots.get_active("world.horizon_source") == ["builtin:rss"]
    assert asyncio.run(hub.slots.invoke_all("world.horizon_source")) == {"builtin:rss": ["rss-1"]}

    # User explicitly opts in to both
    hub.update_slot("world.horizon_source", ["builtin:rss", "hn:top"])
    assert asyncio.run(hub.slots.invoke_all("world.horizon_source")) == {
        "builtin:rss": ["rss-1"],
        "hn:top": ["hn-1"],
    }

    # Disposing 3rd-party removes only its source
    third.dispose()
    assert hub.slots.get_active("world.horizon_source") == ["builtin:rss"]


def test_slot_ownership_prevents_builtin_hijack_and_overwrite() -> None:
    hub = DynamicsHub()
    core = hub.register_extension("chat_dynamics", "2.0.0", official=True)
    ext_a = hub.register_extension("ext_a", "1.0.0")
    ext_b = hub.register_extension("ext_b", "1.0.0")

    core.register_slot("chat.decider", BUILTIN_PROVIDER_ID, lambda x: f"core:{x}")
    ext_a.register_slot("chat.decider", "ext_a:decider", lambda x: f"a:{x}")

    # 3rd party cannot overwrite builtin or another plugin's provider_id
    with pytest.raises(ValueError, match="already owned"):
        ext_b.register_slot("chat.decider", BUILTIN_PROVIDER_ID, lambda x: "hijack")
    with pytest.raises(ValueError, match="already owned"):
        ext_b.register_slot("chat.decider", "ext_a:decider", lambda x: "hijack")

    # 3rd party cannot spoof builtin on an empty slot or multi-select slot
    with pytest.raises(ValueError, match="Only slot owner"):
        ext_b.register_slot("chat.pacer", BUILTIN_PROVIDER_ID, lambda x: "hijack")
    with pytest.raises(ValueError, match="Only slot owner"):
        ext_b.register_slot("world.horizon_source", "builtin:spoof", lambda: ["bad"])
    with pytest.raises(ValueError, match="Only slot owner"):
        ext_b.register_slot("world.horizon_source", "ext_b:spoof", lambda: ["bad"], is_builtin=True)
    assert hub.slots.get_active("world.horizon_source") == []


def test_llm_gateway_background_across_multiple_event_loops() -> None:
    gw = LLMGateway(concurrency_limit=1, bg_queue_maxsize=4, default_timeout=0.5)
    ran: list[int] = []

    async def _phase(val: int) -> None:
        done = asyncio.Event()

        async def _work() -> None:
            ran.append(val)
            done.set()

        assert gw.submit_background(_work, name=f"p{val}") is True
        await asyncio.wait_for(done.wait(), timeout=0.5)

    asyncio.run(_phase(1))
    # Intentionally skip shutdown() to verify fresh loop re-initialization
    asyncio.run(_phase(2))
    assert ran == [1, 2]

    # Verify per-task timeout override works for long-running jobs
    async def _long_task_ok() -> None:
        short_gw = LLMGateway(concurrency_limit=1, bg_queue_maxsize=2, default_timeout=0.02)
        done = asyncio.Event()

        async def _slow() -> None:
            await asyncio.sleep(0.05)
            done.set()

        assert short_gw.submit_background(_slow, name="slow-image-gen", timeout=0.5) is True
        await asyncio.wait_for(done.wait(), timeout=0.5)
        await short_gw.shutdown()

    asyncio.run(_long_task_ok())


def test_llm_gateway_concurrent_bg_workers_and_per_plugin_fairness() -> None:
    async def _run() -> None:
        gw = LLMGateway(concurrency_limit=2, bg_queue_maxsize=8, bg_workers=2, bg_per_plugin_limit=2, default_timeout=2.0)
        slow_release = asyncio.Event()
        slow_started = asyncio.Event()
        fast_done = asyncio.Event()
        order: list[str] = []

        async def slow_world_job() -> None:
            slow_started.set()
            await slow_release.wait()
            order.append("world:slow")

        async def fast_memory_job() -> None:
            order.append("memory:fast")
            fast_done.set()

        # 1. Slow world job occupies worker #1; fast memory job still runs immediately on worker #2
        assert gw.submit_background(slow_world_job, name="world:read", plugin_id="dynamics_world") is True
        await asyncio.wait_for(slow_started.wait(), timeout=0.5)
        assert gw.submit_background(fast_memory_job, name="memory:extract", plugin_id="dynamics_memory") is True
        await asyncio.wait_for(fast_done.wait(), timeout=0.5)
        assert order == ["memory:fast"]

        # 2. Per-plugin fairness: noisy plugin hits bg_per_plugin_limit=2 without starving another plugin
        assert gw.submit_background(lambda: slow_release.wait(), name="world:extra1", plugin_id="dynamics_world") is True
        assert gw.submit_background(lambda: slow_release.wait(), name="world:extra2", plugin_id="dynamics_world") is False
        other_done = asyncio.Event()

        async def visual_job() -> None:
            other_done.set()

        assert gw.submit_background(visual_job, name="visual:thumb", plugin_id="visual_media") is True
        slow_release.set()
        await asyncio.wait_for(other_done.wait(), timeout=0.5)
        await gw.shutdown()

    asyncio.run(_run())


def test_sqlite_store_wal_version_pagination_and_async(tmp_path: Path) -> None:
    db_file = tmp_path / "test.db"
    store = _DemoStore(db_file, schema_version=2)
    store.init()
    try:
        mode = store.fetchone("PRAGMA journal_mode;")
        assert mode is not None and str(next(iter(mode.values()))).lower() == "wal"

        meta = store.fetchone("SELECT value FROM _sdk_schema_meta WHERE key = 'schema_version'")
        assert meta == {"value": "2"}

        store.executemany("INSERT INTO items(body) VALUES (?)", [(f"item-{i}",) for i in range(5)])
        page = store.paginate("items", order_by="id ASC", limit=2, offset=1)
        assert page["total"] == 5
        assert [row["body"] for row in page["items"]] == ["item-1", "item-2"]

        rows = asyncio.run(store.afetchall("SELECT body FROM items ORDER BY id ASC"))
        assert len(rows) == 5
        assert store.loads_json(store.dumps_json({"k": [1, 2]})) == {"k": [1, 2]}
    finally:
        store.close()


def test_llm_gateway_concurrency_timeout_and_bounded_bg_queue() -> None:
    async def _run() -> None:
        gw = LLMGateway(concurrency_limit=1, bg_queue_maxsize=2, default_timeout=0.5)
        active = 0
        max_seen = 0

        async def fake_chat(prompt: str, **_kw: Any) -> str:
            nonlocal active, max_seen
            active += 1
            max_seen = max(max_seen, active)
            await asyncio.sleep(0.02)
            active -= 1
            return f"echo:{prompt}"

        async def fake_rerank(query: str, docs: list[str], **_kw: Any) -> list[dict[str, Any]]:
            return [{"index": i, "score": 1.0 - i * 0.1, "text": d} for i, d in enumerate(docs)]

        gw.bind_chat(fake_chat)
        gw.bind_rerank(fake_rerank)

        r1, r2 = await asyncio.gather(gw.chat("a"), gw.chat("b"))
        assert (r1, r2) == ("echo:a", "echo:b")
        assert max_seen == 1

        ranked = await gw.rerank("tea", ["green tea", "coffee"])
        assert ranked[0]["text"] == "green tea"

        done: list[int] = []
        gate = asyncio.Event()

        async def slow_bg(i: int) -> None:
            await gate.wait()
            done.append(i)

        assert gw.submit_background(lambda: slow_bg(1), name="t1") is True
        assert gw.submit_background(lambda: slow_bg(2), name="t2") is True
        assert gw.submit_background(lambda: slow_bg(3), name="t3") is False  # queue full -> dropped cleanly
        assert gw.stats()["bg_dropped"] == 1

        gate.set()
        await asyncio.sleep(0.05)
        await gw.shutdown()
        assert done == [1, 2]

    asyncio.run(_run())


def test_mock_third_party_extension_panel_and_hot_reload(tmp_path: Path) -> None:
    reset_hub()
    ext = register_extension(
        "third_party_weather",
        "1.2.0",
        title="Custom Weather",
        description="3rd-party plugin using schema & iframe tabs",
        api_prefix="/api/dynamics/ext/weather",
    )
    ext.register_api("GET", "/api/dynamics/ext/weather/status", lambda: {"temp_c": 22})
    ext.register_schema_tab(
        "weather_schema",
        "Weather Settings",
        schema={"type": "object", "properties": {"city": {"type": "string"}}},
        api_prefix="/api/dynamics/ext/weather",
    )
    mount_url = ext.register_static_mount("widget", tmp_path)
    ext.register_iframe_tab("weather_iframe", "Weather Widget", iframe_url=f"{mount_url}/index.html")

    caps = get_hub().get_capabilities_payload()
    assert caps["sdk_version"] == "2.0"
    assert any(p["plugin_id"] == "third_party_weather" for p in caps["plugins"])
    assert {t["kind"] for t in caps["tabs"]} == {"schema", "iframe"}
    assert mount_url in caps["static_mounts"]
    assert asyncio.run(get_hub().panel.dispatch("GET", "/api/dynamics/ext/weather/status")) == {"temp_c": 22}

    # Hot-reload re-registration disposes old handle cleanly
    ext_v2 = register_extension("third_party_weather", "1.3.0", title="Custom Weather v2")
    assert ext.disposed is True
    assert ext_v2.disposed is False
    assert get_hub().panel.resolve_route("GET", "/api/dynamics/ext/weather/status") is None

    ext_v2.dispose()
    reset_hub()


def test_sdk_hot_reload_preserves_single_hub_and_submodule_aliases() -> None:
    import importlib.util
    import sys

    reset_hub()
    original_hub = get_hub()
    sdk_dir = Path(__file__).resolve().parents[2] / "packages" / "chat_dynamics" / "sdk"
    alt_pkg = "data_plugins_sim_astrbot_plugin_chat_dynamics_sdk"
    spec = importlib.util.spec_from_file_location(
        alt_pkg,
        sdk_dir / "__init__.py",
        submodule_search_locations=[str(sdk_dir)],
    )
    assert spec and spec.loader
    alt_mod = importlib.util.module_from_spec(spec)
    parent = sys.modules["chat_dynamics"]
    saved_sdk = parent.sdk
    saved = {key: mod for key, mod in sys.modules.items()
             if key == "chat_dynamics.sdk" or key.startswith("chat_dynamics.sdk.")}
    try:
        sys.modules[alt_pkg] = alt_mod
        spec.loader.exec_module(alt_mod)
        assert alt_mod.get_hub() is original_hub
        assert sys.modules["chat_dynamics.sdk"].get_hub() is original_hub
        assert sys.modules["chat_dynamics.sdk.hub"] is sys.modules[f"{alt_pkg}.hub"]
        assert sys.modules["chat_dynamics.sdk.types"] is sys.modules[f"{alt_pkg}.types"]
    finally:
        for key in list(sys.modules):
            if key == alt_pkg or key.startswith(f"{alt_pkg}."):
                sys.modules.pop(key, None)
        for key in list(sys.modules):
            if key.startswith("chat_dynamics.sdk.") and key not in saved:
                sys.modules.pop(key)
        sys.modules.update(saved)
        parent.sdk = saved_sdk


def test_panel_route_listener_replay_and_live_registration(tmp_path: Path) -> None:
    hub = DynamicsHub()
    core = hub.register_extension("chat_dynamics", "2.0.0", official=True)
    core.register_api("GET", "/api/dynamics/capabilities", hub.get_capabilities_payload)

    seen: list[tuple[str, str]] = []
    unsub = hub.panel.add_route_listener(lambda r: seen.append((r.method, r.path)))
    # Replays already-registered routes immediately
    assert seen == [("GET", "/api/dynamics/capabilities")]

    # Fires live when later extensions register routes
    mem = hub.register_extension("dynamics_memory", "2.0.0", official=True)
    mem.register_api("POST", "/api/dynamics/memory/recall", lambda: {"hits": []})
    assert seen == [
        ("GET", "/api/dynamics/capabilities"),
        ("POST", "/api/dynamics/memory/recall"),
    ]

    unsub()
    mem.register_api("GET", "/api/dynamics/memory/stats", lambda: {})
    assert len(seen) == 2

    # Custom static URL builder (e.g. AstrBot Plugin Pages URLs) — works even if set AFTER extension registers mounts!
    world = hub.register_extension("dynamics_world", "2.0.0", official=True)
    early_az = world.register_static_mount("azgaar", tmp_path)
    assert early_az == "/static/dynamics/dynamics_world/azgaar"
    world.register_official_tab("world", "World", static_mounts={"azgaar": early_az})

    ext = hub.register_extension("ext_ui", "1.0.0")
    early_w = ext.register_static_mount("widget", tmp_path)
    ext.register_iframe_tab("ext_frame", "Widget", iframe_url=f"{early_w}/index.html")

    # Core installs builder AFTER extensions loaded
    hub.panel.set_static_url_builder(lambda pid, name: f"plugin-page://astrbot_plugin_{pid}/{name}")
    caps = hub.get_capabilities_payload()
    assert "plugin-page://astrbot_plugin_dynamics_world/azgaar" in caps["static_mounts"]
    world_tab = next(t for t in caps["tabs"] if t["tab_id"] == "world")
    assert world_tab["static_mounts"]["azgaar"] == "plugin-page://astrbot_plugin_dynamics_world/azgaar"
    ext_tab = next(t for t in caps["tabs"] if t["tab_id"] == "ext_frame")
    assert ext_tab["iframe_url"] == "plugin-page://astrbot_plugin_ext_ui/widget/index.html"


def test_config_schema_manager_normalize_secrets_diff_reset_and_payload(tmp_path: Path) -> None:
    schema_data = {
        "version": "2.0",
        "groups": [
            {
                "id": "core",
                "title": "核心设置",
                "description": "基础参数",
                "icon": "sliders",
                "items": [
                    {"key": "enable", "type": "bool", "default": True, "label": "启用", "tier": "basic"},
                    {"key": "debounce_seconds", "type": "float", "default": 3.5, "label": "防抖", "tier": "basic", "min": 0.5, "max": 10.0, "step": 0.1},
                    {"key": "max_turns", "type": "int", "default": 12, "label": "轮次", "tier": "advanced", "min": 1, "max": 50},
                    {"key": "mode", "type": "string", "default": "sensible", "label": "模式", "tier": "basic", "options": ["quiet", "sensible", "lively"]},
                    {"key": "groups", "type": "list", "default": [], "label": "群列表", "tier": "basic"},
                ],
            },
            {
                "id": "auth",
                "title": "密钥与鉴权",
                "description": "敏感信息",
                "items": [
                    {"key": "api_key", "type": "string", "default": "", "label": "API Key", "tier": "basic", "secret": True},
                    {"key": "extra", "type": "object", "default": {}, "label": "扩展参数", "tier": "advanced"},
                ],
            },
        ],
    }
    schema_path = tmp_path / "config_schema.json"
    schema_path.write_text(__import__("json").dumps(schema_data, ensure_ascii=False), encoding="utf-8-sig")

    mgr = ConfigSchemaManager.from_file(schema_path)
    assert mgr.total_keys == 7
    assert mgr.secret_keys == frozenset({"api_key"})

    # 1. Normalize coerces types, clamps min/max, rejects invalid option, strips unknown keys
    cfg = mgr.normalize({
        "enable": "false",
        "debounce_seconds": 99.0,
        "max_turns": "0",
        "mode": "invalid_mode",
        "groups": "1001, 1002\n1003",
        "api_key": "sk-secret-123",
        "extra": '{"k": 1}',
        "unknown_junk": "drop_me",
    })
    assert cfg == {
        "enable": False,
        "debounce_seconds": 10.0,
        "max_turns": 1,
        "mode": "sensible",
        "groups": ["1001", "1002", "1003"],
        "api_key": "sk-secret-123",
        "extra": {"k": 1},
    }

    # 2. API payload masks secrets + includes <key>_set + modified_keys
    payload = mgr.to_api_payload(cfg)
    assert payload["total_keys"] == 7
    assert payload["config"]["api_key"] == SECRET_MASK
    assert payload["config"]["api_key_set"] is True
    assert "debounce_seconds" in payload["modified_keys"]
    assert "mode" not in payload["modified_keys"]

    # 3. Round-trip update with masked/blank secret preserves existing real secret!
    updated = mgr.merge_patch(cfg, {"debounce_seconds": 4.2, "api_key": SECRET_MASK, "api_key_set": True})
    assert updated["debounce_seconds"] == 4.2
    assert updated["api_key"] == "sk-secret-123"
    updated_blank = mgr.merge_patch(cfg, {"api_key": ""})
    assert updated_blank["api_key"] == "sk-secret-123"
    updated_new = mgr.merge_patch(cfg, {"api_key": "sk-new-999"})
    assert updated_new["api_key"] == "sk-new-999"

    # 4. Single-group reset preserves other groups; full reset restores all defaults
    reset_core = mgr.reset_group(updated_new, "core")
    assert reset_core["debounce_seconds"] == 3.5
    assert reset_core["api_key"] == "sk-new-999"
    reset_all = mgr.reset_group(updated_new, None)
    assert reset_all == mgr.defaults()
    with pytest.raises(KeyError):
        mgr.reset_group(updated_new, "no_such_group")


def test_llm_gateway_token_usage_tracking_and_scoped_attribution() -> None:
    from types import SimpleNamespace

    # 1. Real usage extraction from AstrBot LLMResponse.raw_completion.usage + dict + CJK/Latin fallback
    astrbot_resp = SimpleNamespace(
        completion_text="你好世界",
        raw_completion=SimpleNamespace(
            model="gpt-4o-mini",
            usage=SimpleNamespace(prompt_tokens=120, completion_tokens=45, total_tokens=165),
        ),
    )
    assert extract_or_estimate_usage(astrbot_resp, "in", "out") == (120, 45, 165, False, "gpt-4o-mini")
    assert extract_or_estimate_usage({"model": "qwen-plus", "usage": {"input_tokens": 50, "output_tokens": 20}}) == (
        50, 20, 70, False, "qwen-plus",
    )
    p, c, t, est, mod = extract_or_estimate_usage(None, "你好世界 hello world", "回复内容")
    assert est is True and mod == "" and p > 0 and c > 0 and t == p + c
    assert estimate_tokens("测试中文") >= 3

    # 2. Automatic per-plugin attribution via ExtensionHandle.llm + capture_raw_response + error + fail-open
    hub = DynamicsHub()
    mem = hub.register_extension("dynamics_memory", "2.0.0", official=True)
    world = hub.register_extension("dynamics_world", "2.0.0", official=True)
    records: list[TokenUsageRecord] = []
    hub.llm.set_usage_listener(records.append)

    async def fake_chat(prompt: str, *, system: str = "", provider_id: str = "", **_kw: Any) -> str:
        if prompt == "boom":
            raise RuntimeError("upstream 503")
        if prompt == "with-real-usage":
            hub.llm.capture_raw_response(astrbot_resp)
        return "ok reply"

    async def fake_rerank(query: str, docs: list[str], **_kw: Any) -> list[dict[str, Any]]:
        return [{"index": 0, "score": 0.9, "text": docs[0]}]

    async def fake_embed(texts: list[str], **_kw: Any) -> list[list[float]]:
        return [[0.1, 0.2] for _ in texts]

    hub.llm.bind_chat(fake_chat)
    hub.llm.bind_rerank(fake_rerank)
    hub.llm.bind_embed(fake_embed)

    async def _exercise() -> None:
        assert await mem.llm.chat("with-real-usage", provider_id="p_chat", umo="qq:group:1") == "ok reply"
        await mem.llm.rerank("tea", ["green tea"], provider_id="p_rr")
        await mem.llm.embed(["hello world"], provider_id="p_emb")
        assert await world.llm.chat("idle reading", provider_id="p_chat") == "ok reply"
        with pytest.raises(RuntimeError, match="upstream 503"):
            await world.llm.chat("boom", provider_id="p_chat")
        hub.llm.record_usage(plugin_id="chat_dynamics", call_type="chat", provider_id="p_main", raw_resp=astrbot_resp, latency_ms=320.5)

    asyncio.run(_exercise())

    assert len(records) == 6
    assert (records[0].plugin_id, records[0].call_type, records[0].total_tokens, records[0].estimated, records[0].model, records[0].umo) == (
        "dynamics_memory", "chat", 165, False, "gpt-4o-mini", "qq:group:1",
    )
    assert (records[1].plugin_id, records[1].call_type, records[1].estimated) == ("dynamics_memory", "rerank", True)
    assert (records[2].plugin_id, records[2].call_type, records[2].estimated) == ("dynamics_memory", "embed", True)
    assert (records[3].plugin_id, records[3].call_type, records[3].ok) == ("dynamics_world", "chat", True)
    assert (records[4].plugin_id, records[4].ok, "upstream 503" in records[4].error) == ("dynamics_world", False, True)
    assert (records[5].plugin_id, records[5].total_tokens, records[5].estimated, records[5].latency_ms) == (
        "chat_dynamics", 165, False, 320.5,
    )

    # 3. Broken listener fails open without crashing gateway calls
    hub.llm.set_usage_listener(lambda _rec: (_ for _ in ()).throw(RuntimeError("listener broken")))
    assert asyncio.run(world.llm.chat("still works")) == "ok reply"


def test_extract_usage_astrbot_token_usage_and_gemini_usage_metadata() -> None:
    from types import SimpleNamespace

    class _AstrBotTokenUsage:
        def __init__(self, input_other: int, input_cached: int, output: int) -> None:
            self.input_other = input_other
            self.input_cached = input_cached
            self.output = output

        @property
        def input(self) -> int:
            return self.input_other + self.input_cached

        @property
        def total(self) -> int:
            return self.input + self.output

    # 1. AstrBot v4.29.4 LLMResponse.usage -> TokenUsage(input_other, input_cached, output)
    astrbot_v4_resp = SimpleNamespace(
        completion_text="ok",
        usage=_AstrBotTokenUsage(input_other=310, input_cached=40, output=85),
        raw_completion=SimpleNamespace(model="deepseek-v4.1-flash"),
    )
    assert extract_or_estimate_usage(astrbot_v4_resp, "in", "out") == (
        350, 85, 435, False, "deepseek-v4.1-flash",
    )

    # 2. Google GenAI GenerateContentResponse (usage_metadata + model_version), even with zero outer usage
    gemini_resp = SimpleNamespace(
        completion_text="hello",
        usage=_AstrBotTokenUsage(0, 0, 0),
        raw_completion=SimpleNamespace(
            model_version="gemini-2.5-flash",
            usage_metadata=SimpleNamespace(
                prompt_token_count=210,
                candidates_token_count=64,
                total_token_count=274,
            ),
        ),
    )
    assert extract_or_estimate_usage(gemini_resp, "in", "out") == (
        210, 64, 274, False, "gemini-2.5-flash",
    )


def test_llm_gateway_background_timeout_and_exception_logging(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    async def _run() -> None:
        gw = LLMGateway(concurrency_limit=1, bg_queue_maxsize=4, bg_workers=1, default_timeout=0.02)

        async def _hang() -> None:
            await asyncio.sleep(0.5)

        async def _boom() -> None:
            raise ValueError("bad payload")

        gw.submit_background(_hang, name="memory-extract:slow", timeout=0.02)
        gw.submit_background(_boom, name="memory-extract:boom", timeout=0.5)
        await asyncio.sleep(0.12)
        await gw.shutdown()

    with caplog.at_level(logging.WARNING, logger="chat_dynamics.sdk.gateway"):
        asyncio.run(_run())

    messages = [rec.getMessage() for rec in caplog.records]
    assert any("memory-extract:slow" in m and "TimeoutError (timeout=0.02s)" in m for m in messages), messages
    assert any("memory-extract:boom" in m and "ValueError: bad payload" in m for m in messages), messages


def test_sdk_secret_clear_desired_slot_and_gateway_umo_redaction(tmp_path: Path) -> None:
    """Regression for XMOD-02 (__clear), CORE-11 (desired slot replay), CORE-09 (umo + configure), CORE-16 (redaction)."""
    # 1. ConfigSchemaManager <key>__clear: True explicitly clears secrets while blank/mask preserves them
    schema = {
        "version": "2.0",
        "groups": [
            {
                "id": "g",
                "title": "G",
                "items": [
                    {"key": "api_key", "type": "string", "default": "", "secret": True},
                    {"key": "enabled", "type": "bool", "default": True},
                ],
            }
        ],
    }
    mgr = ConfigSchemaManager(schema)
    cfg = mgr.normalize({"api_key": "sk-real-999", "enabled": False})
    assert mgr.merge_patch(cfg, {"api_key": ""})["api_key"] == "sk-real-999"
    cleared = mgr.merge_patch(cfg, {"api_key__clear": True})
    assert cleared["api_key"] == ""
    assert "api_key__clear" not in cleared
    assert mgr.diff_from_base(cleared) == {"enabled": False}

    # 2. SlotRegistry.set_desired_active replays selection when provider loads AFTER Core
    hub = DynamicsHub()
    core = hub.register_extension("chat_dynamics", "2.0.0", official=True)
    core.register_slot("chat.decider", BUILTIN_PROVIDER_ID, lambda x: f"builtin:{x}")
    assert hub.slots.set_desired_active("chat.decider", "late:decider") is False
    assert hub.slots.get_active("chat.decider") == BUILTIN_PROVIDER_ID
    late = hub.register_extension("late_plugin", "1.0.0")
    late.register_slot("chat.decider", "late:decider", lambda x: f"late:{x}")
    assert hub.slots.get_active("chat.decider") == "late:decider"

    # 3. LLMGateway.chat forwards umo, supports configure(concurrency_limit), and redacts secrets in recorded errors
    seen_umos: list[str] = []
    recs: list[TokenUsageRecord] = []
    gw = LLMGateway(concurrency_limit=1)
    gw.configure(concurrency_limit=4)
    assert gw.stats()["concurrency_limit"] == 4
    gw.set_usage_listener(recs.append)

    async def fake_chat(prompt: str, *, system: str = "", provider_id: str = "", umo: str = "") -> str:
        seen_umos.append(umo)
        if prompt == "fail":
            raise RuntimeError("401 Authorization: Bearer sk-secret-123456789 api_key=mysecret")
        return "ok"

    gw.bind_chat(fake_chat)

    async def _run() -> None:
        assert await gw.chat("hi", umo="qq:group:777") == "ok"
        with pytest.raises(RuntimeError):
            await gw.chat("fail", umo="qq:group:777")

    asyncio.run(_run())
    assert seen_umos == ["qq:group:777", "qq:group:777"]
    assert "sk-secret-123456789" not in recs[-1].error
    assert "mysecret" not in recs[-1].error
    assert "[REDACTED]" in recs[-1].error
