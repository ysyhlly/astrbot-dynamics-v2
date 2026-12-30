"""End-to-end & API contract tests for Chat Dynamics v2 Core and SDK v2 integration."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest

from chat_dynamics.api import CoreWebHost
from chat_dynamics.main import ChatDynamicsPlugin
from chat_dynamics.models import CoreConfig, ParticipationDecision
from chat_dynamics.sdk import (
    BUILTIN_PROVIDER_ID,
    SDK_API_VERSION,
    ReplyContext,
    ReplyDraft,
    register_extension,
    reset_hub,
)
from chat_dynamics.services import CoreDialogueScheduler
from chat_dynamics.store import CoreSessionStore


def _make_stack(tmp_path: Path, *, config: CoreConfig | None = None):
    hub = reset_hub()
    store = CoreSessionStore(tmp_path / "core.db")
    store.init()
    handle = register_extension(
        "chat_dynamics",
        "2.0.0",
        title="Chat Dynamics",
        description="Core",
        official=True,
        api_prefix="/api/dynamics/core",
    )
    cfg = config or CoreConfig(
        enable=True,
        takeover_all=True,
        debounce_seconds=0.05,
        participation_backend="llm",
        routing_backend="rerank",
    )
    sent: list[tuple[str, str, str]] = []
    seen_contexts: list[ReplyContext] = []

    async def fake_reply(ctx: ReplyContext, _dec: ParticipationDecision) -> str:
        seen_contexts.append(ctx)
        return "这是第一句回复。这是第二句补充内容给你参考。"

    async def fake_send(umo: str, group_id: str, text: str, _meta: dict) -> None:
        sent.append((umo, group_id, text))

    async def fast_sleep(_sec: float) -> None:
        return None

    scheduler = CoreDialogueScheduler(
        handle=handle,
        config=cfg,
        store=store,
        reply_generator=fake_reply,
        segment_sender=fake_send,
        sleep_fn=fast_sleep,
    )
    web_dist = tmp_path / "web_dist"
    web_dist.mkdir()
    (web_dist / "index.html").write_text("<html><body>Dynamics SPA</body></html>", encoding="utf-8")
    (web_dist / "app.js").write_text("console.log('ok');", encoding="utf-8")
    web_host = CoreWebHost(handle=handle, scheduler=scheduler, store=store, web_dist=web_dist)
    return hub, store, handle, scheduler, web_host, sent, seen_contexts


def test_e2e_umo_isolation_middleware_and_events(tmp_path: Path) -> None:
    async def run() -> None:
        hub, store, handle, scheduler, _web, sent, seen_ctx = _make_stack(tmp_path)
        events: list[str] = []

        ext = register_extension("ext_demo", "1.0.0", title="Demo Ext")
        ext.on("on_turn_ingested", lambda ev: events.append(f"turn:{ev.umo}:{ev.text}"))
        ext.on("after_reply_sent", lambda ev: events.append(f"sent:{ev.umo}:{len(ev.segments)}"))
        ext.on("on_persona_changed", lambda ev: events.append(f"persona:{ev.old_persona_id}->{ev.new_persona_id}"))
        ext.on("on_idle_tick", lambda ev: events.append(f"idle:{ev.umo}"))

        def add_mem(ctx: ReplyContext) -> ReplyContext:
            ctx.add_block("memory", "User likes tea")
            return ctx

        def tag_draft(draft: ReplyDraft) -> ReplyDraft:
            draft.text = f"{draft.text} [checked]"
            return draft

        ext.use("before_reply_context", add_mem, priority=10)
        ext.use("after_reply_draft", tag_draft, priority=10)

        try:
            # Ingest into two isolated UMOs.
            ok1 = await scheduler.ingest_message(
                umo="qq:group:100", group_id="100", user_id="u1", sender_name="Alice",
                text="你好呀，帮我看下这个问题？", mentioned_users=["bot"], persona_id="p_alpha", bot_id="bot",
            )
            ok2 = await scheduler.ingest_message(
                umo="qq:group:200", group_id="200", user_id="u2", sender_name="Bob",
                text="嗯嗯", persona_id="p_beta", bot_id="bot", immediate=True,
            )
            await asyncio.gather(*list(scheduler.debounce._background_tasks), return_exceptions=True)
            assert ok1 is True and ok2 is True
            assert len(sent) >= 1
            assert all(u == "qq:group:100" for u, _, _ in sent)
            assert any("[memory]\nUser likes tea" in b for b in seen_ctx[0].system_blocks)
            assert any("[checked]" in seg for _, _, seg in sent)

            # Persona change on group 100 emits PersonaChangedEvent without touching group 200.
            await scheduler.ingest_message(
                umo="qq:group:100", group_id="100", user_id="u1", sender_name="Alice",
                text="嗯", persona_id="p_gamma", bot_id="bot", immediate=True,
            )
            assert "persona:p_alpha->p_gamma" in events
            assert any(e.startswith("sent:qq:group:100:") for e in events)

            ticked = await scheduler.tick_idle()
            assert ticked == 2
            assert "idle:qq:group:100" in events
            assert "idle:qq:group:200" in events
        finally:
            ext.dispose()
            await scheduler.close()
            handle.dispose()
            store.close()

    asyncio.run(run())


def test_explicit_opt_in_slot_override_circuit_breaker_and_persistence(tmp_path: Path) -> None:
    async def run() -> None:
        hub, store, handle, scheduler, web, sent, _ctx = _make_stack(tmp_path)
        ext = register_extension("third_party", "1.0.0", title="3P Plugin")
        called = {"decider": 0, "pacer": 0}

        async def custom_decider(inp):
            called["decider"] += 1
            return ParticipationDecision(
                should_reply=True, action="reply", state="playful", reason="custom_rule",
                confidence=0.99, join_probability=0.99, target_msg_id=inp.msg_id, backend="3p:decider",
            )

        def failing_pacer(**_kw):
            called["pacer"] += 1
            raise RuntimeError("pacer exploded")

        # Registering 3rd-party slots MUST NOT auto-override builtin.
        ext.register_slot("chat.decider", "3p_decider", custom_decider, label="3P Decider")
        ext.register_slot("chat.pacer", "3p_pacer", failing_pacer, label="Broken 3P Pacer")
        assert hub.slots.get_active("chat.decider") == BUILTIN_PROVIDER_ID
        assert hub.slots.get_active("chat.pacer") == BUILTIN_PROVIDER_ID

        try:
            # Before opt-in: ambient chatter ignored by builtin fallback; 3p decider NOT called.
            await scheduler.ingest_message(
                umo="qq:g1", group_id="g1", user_id="u1", sender_name="A",
                text="今天天气真不错呀", bot_id="bot", immediate=True,
            )
            assert called["decider"] == 0

            # Explicit opt-in via POST /api/dynamics/slots activates 3p_decider and 3p_pacer.
            code1, res1 = await web.dispatch_http(
                "POST", "/api/dynamics/slots", body={"slot_id": "chat.decider", "active": "3p_decider"}
            )
            code2, res2 = await web.dispatch_http(
                "POST", "/api/dynamics/slots", body={"slot_id": "chat.pacer", "active": "3p_pacer"}
            )
            assert code1 == 200 and res1["slot"]["active"] == "3p_decider"
            assert code2 == 200 and res2["slot"]["active"] == "3p_pacer"
            assert store.load_slot_selections()["chat.decider"] == "3p_decider"

            # Now 3p_decider runs and approves reply; 3p_pacer raises -> fails open to builtin pacer!
            await scheduler.ingest_message(
                umo="qq:g1", group_id="g1", user_id="u1", sender_name="A",
                text="今天天气真不错呀", bot_id="bot", immediate=True,
            )
            assert called["decider"] == 1
            assert called["pacer"] == 1
            assert len(sent) >= 1  # Reply still delivered via builtin pacer fallback!

            # Disposing 3rd-party extension reverts active slots back to builtin cleanly.
            ext.dispose()
            assert hub.slots.get_active("chat.decider") == BUILTIN_PROVIDER_ID
            assert hub.slots.get_active("chat.pacer") == BUILTIN_PROVIDER_ID
        finally:
            await scheduler.close()
            handle.dispose()
            store.close()

    asyncio.run(run())


def test_core_web_api_and_static_asset_security(tmp_path: Path) -> None:
    async def run() -> None:
        hub, store, handle, scheduler, web, _sent, _ctx = _make_stack(tmp_path)
        ext = register_extension("dynamics_world", "2.0.0", title="World", official=True, api_prefix="/api/dynamics/world")
        asset_dir = tmp_path / "azgaar_assets"
        asset_dir.mkdir()
        (asset_dir / "map.html").write_text("<h1>Azgaar Map</h1>", encoding="utf-8")
        mount_url = ext.register_static_mount("azgaar", asset_dir)
        ext.register_official_tab("world", "World", order=30, api_prefix="/api/dynamics/world", static_mounts={"azgaar": mount_url})

        try:
            # Capabilities & Slots
            st, caps = await web.dispatch_http("GET", "/api/dynamics/capabilities")
            assert st == 200 and caps["sdk_version"] == SDK_API_VERSION
            assert [t["tab_id"] for t in caps["tabs"]] == ["core", "autonomy", "world"]

            st, slots = await web.dispatch_http("GET", "/api/dynamics/slots")
            assert st == 200 and len(slots["slots"]) == 6

            # Error status codes for invalid slot update
            st_bad, _ = await web.dispatch_http("POST", "/api/dynamics/slots", body={"slot_id": "chat.decider", "active": 123})
            assert st_bad == 400
            st_nf, _ = await web.dispatch_http("POST", "/api/dynamics/slots", body={"slot_id": "chat.decider", "active": "nope"})
            assert st_nf == 404

            # Core overview, sessions, cooldown, reset, config
            await scheduler.ingest_message(
                umo="qq:g9", group_id="g9", user_id="u1", sender_name="A", text="hello", immediate=True
            )
            st, overview = await web.dispatch_http("GET", "/api/dynamics/core/overview")
            assert st == 200 and overview["active_sessions"] == 1

            st, sessions = await web.dispatch_http("GET", "/api/dynamics/core/sessions")
            assert st == 200 and sessions["total"] == 1

            st, detail = await web.dispatch_http("GET", "/api/dynamics/core/session", query={"umo": "qq:g9"})
            assert st == 200 and detail["umo"] == "qq:g9" and len(detail["recent_nodes"]) == 1

            st, cooled = await web.dispatch_http("POST", "/api/dynamics/core/session/cooldown", body={"umo": "qq:g9", "seconds": 120})
            assert st == 200 and cooled["session"]["cooldown_remaining"] > 0

            st, cfg_res = await web.dispatch_http("POST", "/api/dynamics/core/config", body={"presence_knob": "lively", "debounce_seconds": 2.0})
            assert st == 200 and cfg_res["config"]["presence_knob"] == "lively"
            assert scheduler.config.debounce_seconds == 2.0

            st, reset_res = await web.dispatch_http("POST", "/api/dynamics/core/session/reset", body={"umo": "qq:g9"})
            assert st == 200 and reset_res["ok"] is True

            # Static SPA serving + SPA history fallback + plugin mount + traversal guard
            spa_idx = web.resolve_static_asset("/")
            assert spa_idx is not None and spa_idx[0].name == "index.html"
            spa_route = web.resolve_static_asset("/settings/slots")
            assert spa_route is not None and spa_route[0].name == "index.html"
            mount_hit = web.resolve_static_asset("/static/dynamics/dynamics_world/azgaar/map.html")
            assert mount_hit is not None and mount_hit[0].name == "map.html"
            assert web.resolve_static_asset("/static/dynamics/dynamics_world/azgaar/../../core.db") is None
            assert web.resolve_static_asset("/../core.db") is None
        finally:
            ext.dispose()
            await scheduler.close()
            handle.dispose()
            store.close()

    asyncio.run(run())


def test_plugin_entrypoint_lifecycle_and_filter_first(tmp_path: Path) -> None:
    async def run() -> None:
        reset_hub()
        sent: list[tuple[str, str]] = []

        class FakeContext:
            async def llm_generate(self, **_kw):
                return type("Resp", (), {"completion_text": "你好呀，我在呢！"})()

            async def send_message(self, umo: str, msg: str):
                sent.append((umo, str(msg)))

        plugin = ChatDynamicsPlugin(
            FakeContext(),
            config={"enable": True, "takeover_all": True, "debounce_seconds": 0.05},
            data_dir=tmp_path,
        )
        # Override sleep to avoid real wait in test
        plugin.scheduler._sleep = lambda _s: asyncio.sleep(0)  # type: ignore[assignment]

        class FakeEvent:
            message_str = "你好机器人"
            unified_msg_origin = "qq:group:42"

            def get_group_id(self) -> str:
                return "42"

            def get_sender_id(self) -> str:
                return "user_1"

            def get_sender_name(self) -> str:
                return "Tester"

            def get_self_id(self) -> str:
                return "bot"

            is_at_or_wake_command = True

        await plugin.on_message(FakeEvent())
        await asyncio.gather(*list(plugin.scheduler.debounce._background_tasks), return_exceptions=True)
        assert len(sent) == 1
        assert sent[0][0] == "qq:group:42"

        await plugin.terminate()
        assert plugin.handle.disposed is True

    asyncio.run(run())


def test_real_astrbot_context_contract_routes_static_persona_and_attachments(tmp_path: Path, monkeypatch) -> None:
    """Contract test mirroring real AstrBot srv_plug_route exact matching, JWT auth, Plugin Pages, and should_call_llm."""
    # This simulated dashboard and sender require tuple responses and str/dict bubbles.
    monkeypatch.setitem(sys.modules, "astrbot.api.web", None)
    monkeypatch.setitem(sys.modules, "astrbot.api.event", None)

    async def run() -> None:
        hub = reset_hub()
        registered_web_apis: list[tuple[str, object, list[str], str]] = []
        llm_calls: list[dict] = []
        sent_messages: list[tuple[str, object]] = []
        ingested_events: list = []
        idle_events: list = []

        class FakeConvMgr:
            async def get_curr_conversation_id(self, _umo: str) -> str:
                return "conv_1"

            async def get_conversation(self, _umo: str, _cid: str):
                return type("Conv", (), {"persona_id": "persona_kiki"})()

        class FakePersonaMgr:
            async def get_persona(self, pid: str):
                return {"name": pid, "prompt": "You are Kiki, a warm tea-loving companion."}

        class FakeEmbedProvider:
            async def get_embeddings(self, texts: list[str]) -> list[list[float]]:
                return [[0.5, 0.5] for _ in texts]

        class RealAstrBotContext:
            conversation_manager = FakeConvMgr()
            persona_manager = FakePersonaMgr()

            # Exact 4-arg AstrBot signature; rejects path placeholders (<...>) and missing plugin-name prefix.
            def register_web_api(self, route: str, view_handler, methods: list[str], desc: str) -> None:
                assert "<" not in route and ">" not in route, f"AstrBot srv_plug_route uses exact match only: {route}"
                assert route.startswith("/astrbot_plugin_chat_dynamics/"), f"Missing plugin prefix: {route}"
                registered_web_apis.append((route, view_handler, [m.upper() for m in methods], desc))

            async def srv_plug_route(
                self, subpath: str, method: str = "GET", *, auth_header: str = "", body: dict | None = None, query: dict | None = None
            ) -> tuple[int, dict]:
                """Simulate the dashboard's JWT check and exact route matching."""
                if auth_header != "Bearer valid-dashboard-jwt":
                    return 401, {"error": "Unauthorized"}
                target = "/" + subpath.lstrip("/")
                m = method.upper()
                for route, handler, methods, _desc in registered_web_apis:
                    if route == target and m in methods:
                        return await handler(body=body, query=query or {})
                return 404, {"error": f"Not found: {m} {target}"}

            def get_all_embedding_providers(self) -> list:
                return [FakeEmbedProvider()]

            async def get_current_chat_provider_id(self, umo: str) -> str:
                return f"umo_provider:{umo}"

            async def llm_generate(self, *, chat_provider_id: str, prompt: str, system_prompt: str = ""):
                llm_calls.append({"provider_id": chat_provider_id, "prompt": prompt, "system_prompt": system_prompt})
                return type("Resp", (), {"completion_text": "好呀，喝茶去！"})()

            async def send_message(self, umo: str, msg) -> None:
                sent_messages.append((umo, msg))

        ctx = RealAstrBotContext()
        plugin = ChatDynamicsPlugin(
            ctx,
            config={"enable": True, "takeover_all": True, "debounce_seconds": 0.05,
                    "media_understand_reply_enabled": True, "media_privacy_strict": False},
            data_dir=tmp_path,
        )
        plugin.scheduler._sleep = lambda _s: asyncio.sleep(0)  # type: ignore[assignment]
        jwt = "Bearer valid-dashboard-jwt"

        # 1. Exact Core routes are mounted with plugin-name prefix and require JWT under /api/plug/.
        st_unauth, _ = await ctx.srv_plug_route("astrbot_plugin_chat_dynamics/dynamics/capabilities", "GET")
        assert st_unauth == 401
        st_caps, caps = await ctx.srv_plug_route("astrbot_plugin_chat_dynamics/dynamics/capabilities", "GET", auth_header=jwt)
        assert st_caps == 200 and caps["sdk_version"] == SDK_API_VERSION

        # 2. Extension routes & static mounts registered AFTER Core init are automatically mounted via add_route_listener!
        ext = register_extension("dynamics_world", "2.0.0", title="World", official=True, api_prefix="/api/dynamics/world")
        ext.register_api("GET", "/api/dynamics/world/ping", lambda **_kw: {"pong": True})
        ext.on("on_turn_ingested", lambda ev: ingested_events.append(ev))
        ext.on("on_idle_tick", lambda ev: idle_events.append(ev))
        ext.use(
            "after_reply_draft",
            lambda d: (d.attachments.append({"type": "sticker", "file_path": "/tmp/tea.png"}), d)[1],
        )
        azgaar_dir = tmp_path / "azgaar"
        azgaar_dir.mkdir()
        (azgaar_dir / "index.html").write_text("<h1>Azgaar</h1>", encoding="utf-8")
        mount_url = ext.register_static_mount("azgaar", azgaar_dir)
        assert mount_url == "plugin-page://astrbot_plugin_dynamics_world/azgaar"

        st_late, data_late = await ctx.srv_plug_route(
            "astrbot_plugin_chat_dynamics/dynamics/world/ping", "GET", auth_header=jwt
        )
        assert st_late == 200 and data_late == {"pong": True}

        # Default host embedding provider fallback works when provider_id is omitted.
        assert await hub.llm.embed(["hello world"]) == [[0.5, 0.5]]

        # 3. Filter-First ingress: suppresses only default LLM via should_call_llm(True) WITHOUT stopping sibling plugins!
        class Reply:
            id = "prev_msg_1"

        class Image:
            file = "/tmp/incoming.png"

        class FakeMsgEvent:
            def __init__(self, text: str, *, wake: bool, comps: list, msg_id: str):
                self.message_str = text
                self.unified_msg_origin = "qq:group:99"
                self.message_obj = type("Obj", (), {"message_id": msg_id, "message": comps})()
                self.is_at_or_wake_command = wake
                self._comps = comps
                self.stopped = False
                self.call_llm = False

            def get_group_id(self) -> str:
                return "99"

            def get_sender_id(self) -> str:
                return "u_alice"

            def get_sender_name(self) -> str:
                return "Alice"

            def get_self_id(self) -> str:
                return "bot"

            def get_messages(self) -> list:
                return self._comps

            def should_call_llm(self, call_llm: bool) -> None:
                self.call_llm = call_llm

            def stop_event(self) -> None:
                self.stopped = True

        # Image-only message is NOT dropped, suppresses default LLM without stop_event(), and forwards metadata.
        img_ev = FakeMsgEvent("", wake=False, comps=[Image()], msg_id="msg_img_1")
        await plugin.on_message(img_ev)
        assert img_ev.call_llm is True
        assert img_ev.stopped is False  # Other AstrBot plugins still receive group messages!
        assert len(ingested_events) == 1
        assert ingested_events[0].persona_id == "persona_kiki"
        assert ingested_events[0].message_id == "msg_img_1"
        assert ingested_events[0].metadata["image_attachments"][0]["file_path"] == "/tmp/incoming.png"

        # Addressed message resolves UMO provider, injects host persona + history, and sends text & sticker separately.
        chat_ev = FakeMsgEvent("喝茶吗？", wake=True, comps=[Reply()], msg_id="msg_chat_2")
        await plugin.on_message(chat_ev)
        while plugin.scheduler.debounce._background_tasks:
            await asyncio.gather(*list(plugin.scheduler.debounce._background_tasks), return_exceptions=True)
        assert chat_ev.call_llm is True and chat_ev.stopped is False
        reply_calls = [c for c in llm_calls if "Kiki" in c["system_prompt"]]
        assert len(reply_calls) == 1
        assert reply_calls[0]["provider_id"] == "umo_provider:qq:group:99"
        assert "[Recent Conversation]" in reply_calls[0]["prompt"]
        assert len(sent_messages) == 2
        assert sent_messages[0] == ("qq:group:99", "好呀，喝茶去！")
        assert isinstance(sent_messages[1][1], dict)
        assert sent_messages[1][1]["text"] == ""
        assert sent_messages[1][1]["attachments"][0]["file_path"] == "/tmp/tea.png"

        # 4. IdleTickEvent carries metadata["group_id"] for per-group extension features (World discussions).
        await plugin.scheduler.tick_idle()
        assert any(ev.metadata.get("group_id") == "99" for ev in idle_events)

        # 5. Malformed 3rd-party chat.decider & chat.pacer record failures, trip circuit breaker, and fail open!
        ext.register_slot("chat.decider", "bad_decider", lambda _inp: "not-a-decision")
        ext.register_slot("chat.pacer", "bad_pacer", lambda **_kw: 12345)
        hub.slots.set_active("chat.decider", "bad_decider")
        hub.slots.set_active("chat.pacer", "bad_pacer")

        for i in range(3):
            ev = FakeMsgEvent(f"再问一次 {i}", wake=True, comps=[], msg_id=f"msg_bad_{i}")
            await plugin.on_message(ev)
            while plugin.scheduler.debounce._background_tasks:
                await asyncio.gather(*list(plugin.scheduler.debounce._background_tasks), return_exceptions=True)

        assert hub.slots.is_circuit_open("chat.decider", "bad_decider") is True
        assert hub.slots.is_circuit_open("chat.pacer", "bad_pacer") is True
        assert len(sent_messages) == 8  # 4 replies x (text bubble + separate sticker bubble)

        # 6. Disposing extension causes its mounted exact AstrBot route to return 404 cleanly.
        ext.dispose()
        st_gone, _ = await ctx.srv_plug_route(
            "astrbot_plugin_chat_dynamics/dynamics/world/ping", "GET", auth_header=jwt
        )
        assert st_gone == 404

        await plugin.terminate()

    asyncio.run(run())


@pytest.mark.skipif(importlib.util.find_spec("astrbot") is None, reason="requires AstrBot dashboard API")
def test_host_web_response_with_explicit_query(tmp_path: Path, monkeypatch) -> None:
    from unittest.mock import Mock

    import astrbot.api.web as web

    # Preserve the actual PluginResponse, inspecting the payload at its public factory.
    json_response = Mock(wraps=web.json_response)
    monkeypatch.setattr(web, "json_response", json_response)
    mounted = {}

    class Dashboard:
        def register_web_api(self, route, handler, methods, desc):
            mounted[methods[0], route] = handler

    async def run() -> None:
        _, store, handle, scheduler, host, _, _ = _make_stack(tmp_path)
        try:
            assert host.mount_on_astrbot(Dashboard())
            handler = mounted["GET", "/astrbot_plugin_chat_dynamics/dynamics/capabilities"]
            response = await handler(query={})
            json_response.assert_called_once()
            assert json_response.call_args.args[0]["sdk_version"] == SDK_API_VERSION
            assert json_response.call_args.kwargs["status_code"] == 200
            assert response.status_code == 200
        finally:
            host.unmount()
            await scheduler.close()
            handle.dispose()
            store.close()

    asyncio.run(run())


def test_astrbot_plugin_request_query_and_startools_data_dir(tmp_path: Path, monkeypatch) -> None:
    """Regression test for live AstrBot PluginRequest.query (no .args) and StarTools.get_data_dir."""
    import types

    async def run() -> None:
        reset_hub()
        mounted: dict[str, object] = {}

        class FakeMultiDict:
            def __init__(self, pairs: list[tuple[str, str]]) -> None:
                self._pairs = pairs

            def items(self):
                return list(self._pairs)

        class FakePluginRequest:
            query = FakeMultiDict([("umo", "qq:group:777")])

            async def json(self):
                return {}

        # Stub astrbot.api.star.StarTools and astrbot.api.web.request/json_response.
        star_mod = types.ModuleType("astrbot.api.star")
        seen_plugin_names: list[str] = []

        class FakeStarTools:
            @staticmethod
            def get_data_dir(plugin_name: str) -> Path:
                seen_plugin_names.append(plugin_name)
                return tmp_path / "plugin_data" / plugin_name

        star_mod.StarTools = FakeStarTools  # type: ignore[attr-defined]
        web_mod = types.ModuleType("astrbot.api.web")
        web_mod.request = FakePluginRequest()  # type: ignore[attr-defined]
        web_mod.json_response = lambda data, status_code=200: (status_code, data)  # type: ignore[attr-defined]
        api_mod = types.ModuleType("astrbot.api")
        api_mod.star = star_mod  # type: ignore[attr-defined]
        api_mod.web = web_mod  # type: ignore[attr-defined]
        root_mod = types.ModuleType("astrbot")
        root_mod.api = api_mod  # type: ignore[attr-defined]

        for name, mod in [
            ("astrbot", root_mod),
            ("astrbot.api", api_mod),
            ("astrbot.api.star", star_mod),
            ("astrbot.api.web", web_mod),
        ]:
            monkeypatch.setitem(sys.modules, name, mod)

        class Ctx:
            def register_web_api(self, route: str, view_handler, methods: list[str], desc: str) -> None:
                mounted[f"{methods[0]}:{route}"] = view_handler

        plugin = ChatDynamicsPlugin(Ctx(), config={"enable": True, "takeover_all": True})
        assert seen_plugin_names == ["astrbot_plugin_chat_dynamics"]
        assert plugin.store.db_path == tmp_path / "plugin_data" / "astrbot_plugin_chat_dynamics" / "chat_dynamics.db"

        await plugin.scheduler.ingest_message(
            umo="qq:group:777", group_id="777", user_id="u1", sender_name="A", text="hi", immediate=True
        )
        # Call mounted 0-arg handler so it reads `astrbot.api.web.request.query` (no `.args` attr!).
        handler = mounted["GET:/astrbot_plugin_chat_dynamics/dynamics/core/session"]
        status, data = await handler()  # type: ignore[operator]
        assert status == 200
        assert data["umo"] == "qq:group:777"

        await plugin.terminate()

    asyncio.run(run())


def test_core_v1_parity_admin_endpoints(tmp_path: Path) -> None:
    """Verify full v1-parity Core admin REST endpoints: toggle, profiles, flush, presets, decisions, graph, dry_run, health."""
    async def run() -> None:
        _hub, store, handle, scheduler, web, _sent, _ctx = _make_stack(tmp_path)

        class FakeProvider:
            def __init__(self, pid: str, model: str) -> None:
                self.id = pid
                self.model_name = model

        web.context = type(
            "FakeCtx",
            (),
            {
                "get_all_providers": lambda _self: [FakeProvider("openai_main", "gpt-4o")],
                "get_all_rerank_providers": lambda _self: [FakeProvider("bge_rerank", "bge-reranker-v2")],
                "get_all_embedding_providers": lambda _self: [FakeProvider("bge_m3", "bge-m3")],
            },
        )()

        try:
            # 1. Presets list + apply + shadow_go_live
            st, presets = await web.dispatch_http("GET", "/api/dynamics/core/presets")
            assert st == 200 and len(presets["items"]) >= 3
            st, applied = await web.dispatch_http("POST", "/api/dynamics/core/preset/apply", body={"preset_id": "shadow"})
            assert st == 200 and applied["config"]["shadow_mode"] is True
            st, live = await web.dispatch_http("POST", "/api/dynamics/core/shadow_go_live", body={})
            assert st == 200 and live["shadow_mode"] is False

            # 2. Per-group toggle & profile overrides
            st, tog_off = await web.dispatch_http("POST", "/api/dynamics/core/session/toggle", body={"group_id": "g_ban", "enabled": False})
            assert st == 200 and tog_off["enabled"] is False and "g_ban" in tog_off["config"]["exclude_groups"]
            st, tog_on = await web.dispatch_http("POST", "/api/dynamics/core/session/toggle", body={"group_id": "g_ban", "enabled": True})
            assert st == 200 and tog_on["enabled"] is True

            st, saved_p = await web.dispatch_http(
                "POST",
                "/api/dynamics/core/group_profile",
                body={"group_id": "g_1", "presence_knob": "lively", "debounce_seconds": 2.2, "shadow_mode": False},
            )
            assert st == 200 and saved_p["profile"]["presence_knob"] == "lively"
            st, profs = await web.dispatch_http("GET", "/api/dynamics/core/group_profiles")
            assert st == 200 and profs["total"] == 1

            # 3. Manual debounce flush + conversation graph + decision feed
            scheduler.debounce.configure(base_cooldown=5.0, extended_cooldown=8.0)
            await scheduler.ingest_message(
                umo="qq:g_1", group_id="g_1", user_id="u1", sender_name="Alice",
                text="第一句还在缓冲中", msg_id="m_buf_1", immediate=False,
            )
            st, flush_res = await web.dispatch_http("POST", "/api/dynamics/core/session/flush", body={"umo": "qq:g_1"})
            assert st == 200 and flush_res["flushed_slots"] == 1

            await scheduler.ingest_message(
                umo="qq:g_1", group_id="g_1", user_id="u2", sender_name="Bob",
                text="你好机器人，帮我查一下？", msg_id="m_at_2", reply_to_id="m_buf_1",
                mentioned_users=["bot"], bot_id="bot", immediate=True,
            )
            st, graph = await web.dispatch_http("GET", "/api/dynamics/core/graph", query={"umo": "qq:g_1"})
            assert st == 200 and len(graph["nodes"]) >= 2 and len(graph["edges"]) >= 1 and len(graph["rate_series"]) == 12

            st, decisions = await web.dispatch_http("GET", "/api/dynamics/core/decisions", query={"umo": "qq:g_1", "limit": 20})
            assert st == 200 and decisions["total"] >= 2 and decisions["summary"]["replied"] >= 1

            # 4. Dry-run sandbox (does not mutate session nodes)
            before_nodes = len(scheduler._sessions["qq:g_1"].dag.nodes)
            st, dry = await web.dispatch_http(
                "POST",
                "/api/dynamics/core/dry_run",
                body={"text": "帮我看看这个问题", "umo": "qq:g_1", "explicit_mention": True, "presence_knob": "sensible"},
            )
            assert st == 200 and dry["decision"]["should_reply"] is True and dry["paced_preview"] is not None
            assert len(scheduler._sessions["qq:g_1"].dag.nodes) == before_nodes

            # 5. Providers, health, and enriched config schema
            st, provs = await web.dispatch_http("GET", "/api/dynamics/core/providers")
            assert st == 200 and provs["chat"][0]["id"] == "openai_main" and provs["rerank"][0]["id"] == "bge_rerank"

            st, health = await web.dispatch_http("GET", "/api/dynamics/core/health")
            assert st == 200 and health["healthy"] is True and health["sessions"]["total"] == 1

            st, cfg_full = await web.dispatch_http("GET", "/api/dynamics/core/config")
            assert st == 200 and "presence_knob" in cfg_full["schema"] and "g_1" in cfg_full["group_profiles"]

            # Clear group profile
            st, cleared = await web.dispatch_http("POST", "/api/dynamics/core/group_profile", body={"group_id": "g_1", "clear": True})
            assert st == 200 and cleared["profile"] is None

            # 6. Copy group profile, config export/import/reset, and admin audit log ring
            await web.dispatch_http(
                "POST",
                "/api/dynamics/core/group_profile",
                body={"group_id": "g_src", "presence_knob": "ghost", "debounce_seconds": 4.2, "shadow_mode": True},
            )
            st, copied = await web.dispatch_http(
                "POST",
                "/api/dynamics/core/group_profile/copy",
                body={"source_group_id": "g_src", "target_group_ids": ["g_dst1", "g_dst2", "g_src"]},
            )
            assert st == 200 and copied["copied_to"] == ["g_dst1", "g_dst2"]
            assert copied["profiles"]["g_dst1"]["presence_knob"] == "ghost"
            assert copied["profiles"]["g_dst2"]["debounce_seconds"] == 4.2

            st, exported = await web.dispatch_http("GET", "/api/dynamics/core/config/export")
            assert st == 200 and exported["version"] == "2.0" and "g_dst1" in exported["group_profiles"]

            st, reset_cfg = await web.dispatch_http("POST", "/api/dynamics/core/config/reset", body={"include_profiles": True})
            assert st == 200 and reset_cfg["config"]["presence_knob"] == "sensible" and reset_cfg["group_profiles"] == {}

            st, imported = await web.dispatch_http("POST", "/api/dynamics/core/config/import", body=exported)
            assert st == 200 and "g_dst1" in imported["group_profiles"]

            st, logged = await web.dispatch_http(
                "POST",
                "/api/dynamics/core/audit",
                body={"actor": "admin", "domain": "memory", "action": "batch_review", "detail": {"count": 3}},
            )
            assert st == 200 and logged["entry"]["domain"] == "memory"

            st, audit_all = await web.dispatch_http("GET", "/api/dynamics/core/audit", query={"limit": 20})
            assert st == 200 and audit_all["total"] >= 5
            st, audit_mem = await web.dispatch_http("GET", "/api/dynamics/core/audit", query={"domain": "memory", "limit": 10})
            assert st == 200 and audit_mem["total"] == 1 and audit_mem["items"][0]["action"] == "batch_review"
        finally:
            await scheduler.close()
            handle.dispose()
            store.close()

    asyncio.run(run())


def test_core_full_schema_matrix_replay_and_peek_context(tmp_path: Path) -> None:
    """Verify 142-key ConfigSchemaManager integration, single-group reset, /matrix, /replay A/B, and /peek_context."""
    async def run() -> None:
        _hub, store, handle, scheduler, web, _sent, _ctx = _make_stack(tmp_path)
        ext = register_extension("mock_world_mem", "2.0.0", title="Mock Ext")
        ext.use("before_reply_context", lambda c: (c.add_block("memory", "用户喜欢乌龙茶和猫。"), c)[1], priority=10)
        ext.use("before_reply_context", lambda c: (c.add_block("world", "当前时间 16:00，晴朗微风，正在书房看书。"), c)[1], priority=20)

        try:
            # 1. Full grouped schema config (10 groups incl. reply-context + autonomy) + single-group reset
            st, cfg_res = await web.dispatch_http("GET", "/api/dynamics/core/config")
            assert st == 200 and cfg_res["total_keys"] >= 140 and len(cfg_res["groups"]) == 10
            assert "context" in {group.get("id") for group in cfg_res["groups"]}
            assert "debounce_seconds" in cfg_res["config"] and "chars_per_second" in cfg_res["config"]

            st, saved = await web.dispatch_http(
                "POST",
                "/api/dynamics/core/config",
                body={"chars_per_second": 12.0, "presence_knob": "lively", "debounce_seconds": 1.8},
            )
            assert st == 200 and saved["config"]["chars_per_second"] == 12.0
            assert "chars_per_second" in saved["modified_keys"]
            assert scheduler.pacer.chars_per_second == 12.0

            # Reset ONLY pacing group -> chars_per_second reverts to default, presence_knob stays lively!
            st, grp_reset = await web.dispatch_http("POST", "/api/dynamics/core/config/reset", body={"group_id": "pacing"})
            assert st == 200 and grp_reset["config"]["chars_per_second"] == 10.0
            assert grp_reset["config"]["presence_knob"] == "lively"

            # 2. Multi-group status matrix
            await scheduler.ingest_message(
                umo="qq:g_m1", group_id="g_m1", user_id="u1", sender_name="Alice",
                text="帮我查一下今天的日程？", mentioned_users=["bot"], bot_id="bot", immediate=True,
            )
            await web.dispatch_http("POST", "/api/dynamics/core/group_profile", body={"group_id": "g_m2", "presence_knob": "ghost"})
            st, matrix = await web.dispatch_http("GET", "/api/dynamics/core/matrix")
            assert st == 200 and matrix["total"] >= 2
            by_gid = {r["group_id"]: r for r in matrix["items"]}
            assert by_gid["g_m1"]["turns"] >= 1 and by_gid["g_m1"]["replies"] >= 1 and len(by_gid["g_m1"]["rate_series"]) == 12
            assert by_gid["g_m2"]["has_override"] is True and by_gid["g_m2"]["presence_knob"] == "ghost"

            # 3. Side-by-side Turn Replay A/B Workbench
            st, replay = await web.dispatch_http(
                "POST",
                "/api/dynamics/core/replay",
                body={
                    "text": "帮我看看这段代码怎么优化？",
                    "umo": "qq:g_m1",
                    "explicit_mention": True,
                    "draft_config": {"shadow_mode": True, "chars_per_second": 10.0},
                },
            )
            assert st == 200
            assert replay["current"]["decision"]["should_reply"] is True and len(replay["current"]["timeline"]) >= 1
            assert replay["draft"]["shadow_blocked"] is True and replay["draft"]["timeline"] == []
            assert replay["changed"] is True

            # 4. Prompt X-Ray (before_reply_context middleware breakdown)
            st, peek = await web.dispatch_http(
                "POST",
                "/api/dynamics/core/peek_context",
                body={"umo": "qq:g_m1", "persona_id": "kiki", "query": "下午喝什么茶？"},
            )
            assert st == 200 and peek["block_count"] == 2 and peek["total_est_tokens"] > 0
            sources = [b["source"] for b in peek["blocks"]]
            assert sources == ["memory", "world"]
            assert abs(sum(b["share_pct"] for b in peek["blocks"]) - 100.0) <= 0.5
        finally:
            ext.dispose()
            await scheduler.close()
            handle.dispose()
            store.close()

    asyncio.run(run())


def test_token_usage_tracking_e2e_and_api(tmp_path: Path) -> None:
    """Verify automatic per-plugin token attribution, real raw_completion usage, /tokens API, overview, and reset."""
    async def run() -> None:
        reset_hub()

        class FakeContext:
            async def get_current_chat_provider_id(self, umo: str) -> str:
                return f"prov:{umo}" if umo else "prov:default"

            async def llm_generate(self, *, chat_provider_id: str, prompt: str, system_prompt: str = ""):
                raw_comp = type(
                    "RawComp",
                    (),
                    {
                        "model": "gpt-4o-mini",
                        "usage": {"prompt_tokens": 120, "completion_tokens": 45, "total_tokens": 165},
                    },
                )()
                return type("Resp", (), {"completion_text": "这是实测回复。", "raw_completion": raw_comp})()

            def get_all_embedding_providers(self):
                class FakeEmb:
                    async def get_embeddings(self, texts: list[str]):
                        return [[0.1, 0.2] for _ in texts]

                return [FakeEmb()]

        plugin = ChatDynamicsPlugin(
            FakeContext(),
            config={"enable": True, "takeover_all": True, "debounce_seconds": 0.05},
            data_dir=tmp_path,
        )
        plugin.scheduler._sleep = lambda _s: asyncio.sleep(0)  # type: ignore[assignment]
        mem_ext = register_extension("dynamics_memory", "2.0.0", title="群间记忆", official=True)

        try:
            # 1. Core chat call captures real raw_completion.usage -> estimated=False, 165 tokens
            out = await plugin.handle.llm.chat("你好，测试实测 token", umo="qq:group:101")
            assert out == "这是实测回复。"

            # 2. Extension chat + embed calls automatically tag plugin_id="dynamics_memory"
            await mem_ext.llm.chat("提取一条记忆摘要", umo="qq:group:101")
            await mem_ext.llm.embed(["第一条记忆向量", "第二条记忆向量"], umo="qq:group:202")

            # 3. Overview includes today_tokens & today_calls
            st_ov, ov = await plugin.web_host.dispatch_http("GET", "/api/dynamics/core/overview")
            assert st_ov == 200 and ov["today_calls"] == 3 and ov["today_tokens"] >= 330

            # 4. GET /api/dynamics/core/tokens (24h, 7d, 30d, plugin filter)
            st, tok = await plugin.web_host.dispatch_http("GET", "/api/dynamics/core/tokens", query={"range": "24h"})
            assert st == 200 and tok["range"] == "24h"
            assert tok["summary"]["total_calls"] == 3
            assert tok["summary"]["prompt_tokens"] >= 240
            assert tok["summary"]["completion_tokens"] == 90
            assert tok["summary"]["estimated_calls"] == 1  # embed was estimated, 2 chats were measured
            assert len(tok["series"]) == 24
            assert len(tok["recent"]) == 3
            plug_ids = {p["plugin_id"] for p in tok["by_plugin"]}
            assert plug_ids == {"chat_dynamics", "dynamics_memory"}
            assert any(m["model"] == "gpt-4o-mini" and m["call_type"] == "chat" for m in tok["by_model"])
            assert any(u["umo"] == "qq:group:101" for u in tok["by_umo"])

            st_mem, tok_mem = await plugin.web_host.dispatch_http(
                "GET", "/api/dynamics/core/tokens", query={"range": "7d", "plugin_id": "dynamics_memory"}
            )
            assert st_mem == 200 and tok_mem["summary"]["total_calls"] == 2 and len(tok_mem["series"]) == 7

            # 5. Reset tokens clears rows and writes audit entry
            st_rst, rst = await plugin.web_host.dispatch_http("POST", "/api/dynamics/core/tokens/reset", body={})
            assert st_rst == 200 and rst["ok"] is True and rst["deleted"] == 3
            st_after, after = await plugin.web_host.dispatch_http("GET", "/api/dynamics/core/tokens", query={"range": "all"})
            assert st_after == 200 and after["summary"]["total_calls"] == 0
            audits = plugin.store.list_audit(domain="core", limit=5)
            assert any(a["action"] == "reset_tokens" for a in audits)
        finally:
            mem_ext.dispose()
            await plugin.terminate()

    asyncio.run(run())


def test_core_commands_runtime_tuning_outreach_and_catalog(tmp_path: Path) -> None:
    """Verify v1 chat commands, full config runtime wiring, proactive outreach safety, and /core/commands."""
    async def run() -> None:
        reset_hub()
        sent: list[tuple[str, str]] = []

        class FakeCtx:
            async def send_message(self, umo: str, msg) -> None:
                sent.append((umo, str(msg)))

            async def llm_generate(self, **_kw):
                return type("Resp", (), {"completion_text": "收到啦！"})()

        plugin = ChatDynamicsPlugin(
            FakeCtx(),
            config={"enable": True, "takeover_all": True, "debounce_seconds": 5.0},
            data_dir=tmp_path,
        )
        plugin.scheduler._sleep = lambda _s: asyncio.sleep(0)  # type: ignore[assignment]
        vis_ext = register_extension("visual_media", "2.0.0", title="视觉工坊", official=True)

        class FakeCmdEvent:
            def __init__(self, *, admin: bool = True, group_id: str = "g7", user_id: str = "u1") -> None:
                self._admin = admin
                self._gid = group_id
                self._uid = user_id
                self.unified_msg_origin = f"qq:group:{group_id}"

            def is_admin(self) -> bool:
                return self._admin

            def get_group_id(self) -> str:
                return self._gid

            def get_sender_id(self) -> str:
                return self._uid

            def plain_result(self, text: str) -> str:
                return text

        async def _collect(agen) -> str:
            parts = [chunk async for chunk in agen]
            return "\n".join(str(p) for p in parts)

        try:
            ev = FakeCmdEvent(admin=True)
            # 1. /群间 & /群间 自检
            card = await _collect(plugin.cmd_qunjian(ev, ""))
            assert "群间" in card and "视觉工坊" in card
            diag = await _collect(plugin.cmd_qunjian(ev, "自检"))
            assert "系统自检报告" in diag
            denied = await _collect(plugin.cmd_qunjian(FakeCmdEvent(admin=False), "自检"))
            assert "仅管理员" in denied

            # 2. /dynamics status|on|off|presence|shadow|cool|uncool|why|reset & /dynamics_stop
            await plugin.scheduler.ingest_message(
                umo="qq:group:g7", group_id="g7", user_id="u1", sender_name="Alice",
                text="先发半句缓冲着", msg_id="m_stop_1", immediate=False,
            )
            stopped = await _collect(plugin.cmd_dynamics_stop(ev))
            assert "已停止并清空" in stopped
            assert plugin.scheduler.debounce.pending_fragment_count("qq:group:g7") == 0

            st_txt = await _collect(plugin.cmd_dynamics(ev, "status"))
            assert "群聊动态状态监控" in st_txt
            p_txt = await _collect(plugin.cmd_dynamics(ev, "presence", "活跃"))
            assert "lively" in p_txt
            sh_txt = await _collect(plugin.cmd_dynamics(ev, "shadow", "on"))
            assert "仅观察模式" in sh_txt
            await _collect(plugin.cmd_dynamics(ev, "shadow", "off"))
            cool_txt = await _collect(plugin.cmd_dynamics(ev, "cool", "10"))
            assert "10 分钟" in cool_txt
            uncool_txt = await _collect(plugin.cmd_dynamics(ev, "uncool"))
            assert "解除" in uncool_txt

            # 3. Runtime wiring of 142 schema keys into vibe, router, decider, pacer, scheduler
            st, _ = await plugin.web_host.dispatch_http(
                "POST",
                "/api/dynamics/core/config",
                body={
                    "fast_banter_enter_mpm": 18.0,
                    "discussion_rerank_threshold": 0.77,
                    "reply_probability_threshold": 82.0,
                    "max_fragment_chars": 95,
                    "proactive_quota_per_hour": 1,
                    "reply_prompt": "像老朋友一样说话。",
                },
            )
            assert st == 200
            assert plugin.scheduler.vibe.fast_banter_enter_mpm == 18.0
            assert plugin.scheduler.router.rerank_threshold == 0.77
            assert plugin.scheduler.decider.reply_probability_threshold == 82.0
            assert plugin.scheduler.pacer.default_max_fragment_chars == 95
            assert plugin.scheduler.runtime_tuning["reply_prompt"] == "像老朋友一样说话。"

            # 4. Safe proactive outreach delivery + hourly quota enforcement
            st1, out1 = await plugin.web_host.dispatch_http(
                "POST",
                "/api/dynamics/core/outreach/dispatch",
                body={"umo": "qq:group:g7", "group_id": "g7", "text": "下午好呀，刚刚泡了茶。"},
            )
            assert st1 == 200 and out1["sent"] is True and len(sent) == 1
            st2, out2 = await plugin.web_host.dispatch_http(
                "POST",
                "/api/dynamics/core/outreach/dispatch",
                body={"umo": "qq:group:g7", "group_id": "g7", "text": "第二条应被配额拦截"},
            )
            assert st2 == 200 and out2["sent"] is False and out2["reason"] == "hourly_quota_exceeded"

            # 5. GET /api/dynamics/core/commands catalog
            st_c, catalog = await plugin.web_host.dispatch_http("GET", "/api/dynamics/core/commands")
            assert st_c == 200 and catalog["total_commands"] >= 5 and catalog["total_llm_tools"] >= 4
            assert any(c["command"] == "/dynamics" for c in catalog["commands"])
            assert any(t["name"] == "visual_search_stickers" for t in catalog["llm_tools"])
        finally:
            vis_ext.dispose()
            await plugin.terminate()

    asyncio.run(run())


def test_background_idle_heartbeat_without_messages_and_clean_cancel(tmp_path: Path) -> None:
    """Verify Core emits periodic IdleTickEvent with 0 incoming messages (even when instantiated before loop) and cancels cleanly."""
    reset_hub()

    class FakePersonaMgr:
        async def get_default_persona_v3(self, umo: str = ""):
            return {"name": "夏目安安", "prompt": "温柔细腻的角色"}

    class FakeCtx:
        persona_manager = FakePersonaMgr()

    # Construct synchronously OUTSIDE any running event loop (mirrors AstrBot plugin loader).
    plugin = ChatDynamicsPlugin(
        FakeCtx(),
        config={"enable": True, "takeover_all": True},
        data_dir=tmp_path,
        idle_tick_interval=0.03,
    )
    assert plugin._idle_task is None

    received: list = []
    ext = register_extension("world_listener", "2.0.0", title="World Listener")
    ext.on("on_idle_tick", lambda ev: received.append(ev))

    async def run() -> None:
        try:
            # AstrBot async lifecycle hook starts the background heartbeat task.
            await plugin.initialize()
            task = plugin._idle_task
            assert task is not None and not task.done()

            # Without any incoming messages (0 sessions in RAM), heartbeat emits IdleTickEvent with default persona.
            await asyncio.sleep(0.11)
            assert len(received) >= 2
            assert all(ev.persona_id == "夏目安安" for ev in received)
            assert all(ev.metadata.get("heartbeat") is True for ev in received)

            # Terminate cancels the background heartbeat cleanly and stops further ticks.
            await plugin.terminate()
            assert plugin._idle_task is None
            assert task.done()
            count_after_stop = len(received)
            await asyncio.sleep(0.08)
            assert len(received) == count_after_stop
        finally:
            ext.dispose()
            if not plugin.handle.disposed:
                await plugin.terminate()

    asyncio.run(run())


def test_native_llm_suppression_private_group_shadow_and_passthrough(tmp_path: Path, monkeypatch) -> None:
    """Regression test for AstrBot call_llm=True suppression across private chat, @mention, shadow overrides, and passthroughs."""
    async def run() -> None:
        reset_hub()
        sent: list[tuple[str, str]] = []
        ingested: list = []

        class FakeCtx:
            async def llm_generate(self, **_kw):
                return type("Resp", (), {"completion_text": "吾辈在呢。"})()

            async def send_message(self, umo: str, msg):
                sent.append((umo, str(msg)))

        plugin = ChatDynamicsPlugin(
            FakeCtx(),
            config={
                "enable": True,
                "takeover_all": True,
                "exclude_groups": ["g_excluded"],
                "private_chat_enabled": True,
                "shadow_mode": False,
                "debounce_seconds": 0.05,
            },
            data_dir=tmp_path,
        )
        plugin.scheduler._sleep = lambda _s: asyncio.sleep(0)  # type: ignore[assignment]
        protected = []
        monkeypatch.setattr("chat_dynamics.services.ingress.ha.protect_host_event", lambda ev, tuning: protected.append(ev))
        listener = register_extension("suppression_probe", "2.0.0", title="Probe")
        listener.on("on_turn_ingested", lambda ev: ingested.append(ev))

        class AstrEvent:
            """Mirrors real AstrBot AstrMessageEvent: call_llm starts False; should_call_llm(True) suppresses default LLM."""

            def __init__(
                self,
                text: str,
                *,
                group_id: str = "",
                sender_id: str = "u_user",
                wake: bool = True,
                msg_id: str = "m1",
            ):
                self.message_str = text
                self._group_id = group_id
                self._sender_id = sender_id
                self.unified_msg_origin = f"qq:GroupMessage:{group_id}" if group_id else f"qq:FriendMessage:{sender_id}"
                self.message_obj = type("Obj", (), {"message_id": msg_id, "message": []})()
                self.is_at_or_wake_command = wake
                self.call_llm = False
                self.stopped = False

            def get_group_id(self) -> str:
                return self._group_id

            def get_sender_id(self) -> str:
                return self._sender_id

            def get_sender_name(self) -> str:
                return "User"

            def get_self_id(self) -> str:
                return "bot"

            def get_messages(self) -> list:
                return []

            def should_call_llm(self, call_llm: bool) -> None:
                self.call_llm = call_llm

            def stop_event(self) -> None:
                self.stopped = True

        try:
            # 1. Private chat: suppresses native LLM (call_llm=True), does NOT stop_event, and does NOT fake group @mention.
            dm_ev = AstrEvent("安安", group_id="", wake=True, msg_id="dm_1")
            await plugin.on_message(dm_ev)
            await asyncio.gather(*list(plugin.scheduler.debounce._background_tasks), return_exceptions=True)
            assert dm_ev.call_llm is True
            assert dm_ev.stopped is False
            assert len(sent) == 1 and sent[-1][0] == "qq:FriendMessage:u_user"
            assert ingested[-1].mentions_bot is False

            # 2. Group @mention / wake (bool is_at_or_wake_command=True): suppresses native LLM AND marks mentions_bot=True.
            grp_ev = AstrEvent("在吗", group_id="g_active", wake=True, msg_id="grp_1")
            await plugin.on_message(grp_ev)
            await asyncio.gather(*list(plugin.scheduler.debounce._background_tasks), return_exceptions=True)
            assert grp_ev.call_llm is True
            assert grp_ev.stopped is False
            assert len(sent) == 2 and sent[-1][0] == "qq:GroupMessage:g_active"
            assert ingested[-1].mentions_bot is True

            # 3. Slash command in active scope suppresses host default LLM (call_llm=True) without stopping
            #    sibling @filter.command handlers (stopped=False) and without ingesting into chat_dynamics.
            cmd_ev = AstrEvent("/dynamics status", group_id="", wake=True, msg_id="cmd_1")
            await plugin.on_message(cmd_ev)
            assert cmd_ev.call_llm is True and cmd_ev.stopped is False
            assert len(sent) == 2

            # Excluded group and bot-self message must NOT suppress native LLM.

            excl_ev = AstrEvent("hello", group_id="g_excluded", wake=True, msg_id="excl_1")
            await plugin.on_message(excl_ev)
            assert excl_ev.call_llm is False and excl_ev.stopped is False

            self_ev = AstrEvent("echo", group_id="g_active", sender_id="bot", wake=True, msg_id="self_1")
            await plugin.on_message(self_ev)
            assert self_ev.call_llm is False and self_ev.stopped is False

            # 4. Per-group shadow_mode=True override (under global shadow_mode=False): does NOT suppress native LLM.
            plugin.store.set_kv("group_profiles", {"g_shadow": {"shadow_mode": True}})
            g_sh_ev = AstrEvent("在吗", group_id="g_shadow", wake=True, msg_id="g_sh_1")
            await plugin.on_message(g_sh_ev)
            assert g_sh_ev.call_llm is False and g_sh_ev.stopped is False
            assert len(sent) == 2  # No plugin reply sent in shadow group.

            # 5. Global shadow_mode=True: private chat and normal groups are NOT suppressed,
            #    while per-group shadow_mode=False override IS suppressed and replies.
            plugin.scheduler.apply_config(
                CoreConfig.from_mapping({**plugin.scheduler.config.to_dict(), "shadow_mode": True}),
                persist=False,
            )
            plugin.store.set_kv("group_profiles", {"g_override_on": {"shadow_mode": False}})

            dm_sh = AstrEvent("安安", group_id="", wake=True, msg_id="dm_sh_1")
            await plugin.on_message(dm_sh)
            assert dm_sh.call_llm is False and dm_sh.stopped is False

            g_ov = AstrEvent("在吗", group_id="g_override_on", wake=True, msg_id="g_ov_1")
            await plugin.on_message(g_ov)
            await asyncio.gather(*list(plugin.scheduler.debounce._background_tasks), return_exceptions=True)
            assert g_ov.call_llm is True and g_ov.stopped is False
            assert len(sent) == 3 and sent[-1][0] == "qq:GroupMessage:g_override_on"
            assert protected == [dm_ev, grp_ev, g_ov]

            # 6. Fallback when should_call_llm() is absent: call_llm attr fallback, then stop_event() fallback.
            plugin.scheduler.apply_config(
                CoreConfig.from_mapping({**plugin.scheduler.config.to_dict(), "shadow_mode": False}),
                persist=False,
            )

            class AttrOnlyEvent(AstrEvent):
                should_call_llm = None  # type: ignore[assignment]

            attr_ev = AttrOnlyEvent("安安", group_id="", wake=True, msg_id="attr_1")
            await plugin.on_message(attr_ev)
            assert attr_ev.call_llm is True and attr_ev.stopped is False

            class StopOnlyEvent:
                message_str = "安安"
                unified_msg_origin = "qq:FriendMessage:u_stop"
                message_obj = type("Obj", (), {"message_id": "stop_1", "message": []})()
                is_at_or_wake_command = True
                stopped = False

                def get_group_id(self) -> str:
                    return ""

                def get_sender_id(self) -> str:
                    return "u_stop"

                def get_sender_name(self) -> str:
                    return "StopUser"

                def get_self_id(self) -> str:
                    return "bot"

                def get_messages(self) -> list:
                    return []

                def stop_event(self) -> None:
                    self.stopped = True

            stop_ev = StopOnlyEvent()
            await plugin.on_message(stop_ev)
            assert stop_ev.stopped is True
        finally:
            listener.dispose()
            await plugin.terminate()

    asyncio.run(run())


def test_core_experience_fixes_regression_suite(tmp_path: Path, monkeypatch) -> None:
    """Regression tests for CORE-01/02/03/05/06/07/08/09/10/13/14/16/17/18 and XMOD-01/02/03."""
    import json

    from chat_dynamics.models import DecisionInput, GroupChatMode, RoomTelemetrics, RoutingResult
    from chat_dynamics.services import BuiltinPacer, BuiltinParticipationDecider, ConversationDAG, ConversationRouter
    from chat_dynamics.services.console_ops import load_full_core_config, run_turn_replay, save_full_core_config

    # FakeCtx collects plain fallback text for both successful and failed turns.
    monkeypatch.setitem(sys.modules, "astrbot.api.event", None)
    raw_schema = json.loads(
        (Path(__file__).resolve().parents[2] / "packages" / "chat_dynamics" / "config_schema.json").read_text("utf-8-sig")
    )

    async def run() -> None:
        reset_hub()
        sent: list[tuple[str, str]] = []
        agent_calls: list[dict] = []

        class FakeCtx:
            async def tool_loop_agent(self, *, chat_provider_id: str = "", prompt: str = "", system_prompt: str = "", image_urls=None, **_kw):
                agent_calls.append({"pid": chat_provider_id, "prompt": prompt, "sys": system_prompt, "images": image_urls})
                if "TRIGGER_FAIL" in prompt:
                    raise TimeoutError("upstream slow")
                return type("AgentRes", (), {"completion_text": "工具回复成功！"})()

            async def llm_generate(self, *, prompt: str = "", **_kw):
                if "TRIGGER_FAIL" in prompt:
                    raise TimeoutError("upstream slow")
                return type("Resp", (), {"completion_text": "回退回复"})()

            async def send_message(self, umo: str, msg) -> None:
                sent.append((umo, str(msg)))

        plugin = ChatDynamicsPlugin(
            FakeCtx(),
            config={
                "enable": True,
                "takeover_all": True,
                "private_chat_enabled": True,
                "bot_names": ["AI", "小安"],
                "media_understand_reply_enabled": True,
                "media_privacy_strict": False,
                "debounce_seconds": 3.5,
            },
            data_dir=tmp_path,
        )
        plugin.scheduler._sleep = lambda _s: asyncio.sleep(0)  # type: ignore[assignment]
        steam_ext = register_extension("steam_monitor", "2.1.0", title="Steam 监控", official=True)

        try:
            # 1. CORE-03/CORE-10: default boot preserves aligned extended_cooldown >= 5.0 & max_cap >= 10.0; max_fragments=1 does NOT crush debounce!
            assert plugin.scheduler.debounce.extended_cooldown >= 5.0
            assert plugin.scheduler.debounce.max_cap >= 10.0
            save_full_core_config(plugin.scheduler, {"max_fragments": 1, "inter_burst_interval": 0.0, "chars_per_second": 60.0})
            assert plugin.scheduler.pacer.default_max_fragments == 1
            assert plugin.scheduler.debounce.max_fragments == 32
            assert plugin.scheduler.pacer.inter_burst_delay(fragment_text="测试一下", mode=GroupChatMode.CHILL_FADE) == 0.0
            # CORE-21: single '$' price does not disable segmentation
            pacer = BuiltinPacer()
            assert pacer._preserve_structure("这个游戏只要 $5 就能买到！") is False
            assert pacer._preserve_structure("公式是 $E=mc^2$ 哦") is True

            # 2. CORE-05/06/07: lively threshold not killed by 70%, _STOP_RE doesn't kill tech @bot, bot_names word-boundary & non-explicit
            async def mock_jev(_s, _q):
                return {
                    "join": {"type": "noul", "noul": 0.62},
                    "action": {"type": "choice", "choice": "reply", "confidence": 0.55, "probabilities": {"ignore": 0.1, "acknowledge": 0.1, "clarify": 0.1, "reply": 0.55, "close": 0.15}},
                    "state": {"type": "choice", "choice": "casual", "confidence": 0.8, "probabilities": {"observing": 0.04, "casual": 0.8, "focused": 0.04, "supportive": 0.04, "playful": 0.04, "disengaging": 0.04}},
                    "length": {"type": "choice", "choice": "normal", "confidence": 0.8, "probabilities": {"brief": 0.1, "normal": 0.8, "detailed": 0.1}},
                    "reason": {"type": "choice", "choice": "open_group_topic", "confidence": 0.8, "probabilities": {k: (0.86 if k == "open_group_topic" else 0.02) for k in ("addressed_request", "addressed_question", "ongoing_thread", "open_group_topic", "social_signal", "other_recipient", "boundary_or_sensitive", "low_value_chatter")}},
                }

            dec = BuiltinParticipationDecider(plugin.handle.llm, backend="jev", jev_evaluator=mock_jev)
            inp_lively = DecisionInput(
                umo="qq:g1", group_id="g1", user_id="u1", sender_name="Alice",
                text="周末大家去看展吗？", msg_id="m_l1", persona_id="p1",
                vibe_mode=GroupChatMode.CHILL_FADE, telemetrics=RoomTelemetrics(),
                routing=RoutingResult(), presence_knob="lively",
            )
            assert (await dec.decide(inp_lively)).should_reply is True
            inp_docker = DecisionInput(
                umo="qq:g1", group_id="g1", user_id="u1", sender_name="Alice",
                text="docker stop 和 kill 有什么区别？", msg_id="m_st1", persona_id="p1",
                vibe_mode=GroupChatMode.SERIOUS_INQUIRY, telemetrics=RoomTelemetrics(),
                routing=RoutingResult(explicit_mention=True, bot_is_addressee=True),
                explicit_mention=True, presence_knob="ghost",
            )
            assert (await dec.decide(inp_docker)).should_reply is True
            inp_stop = DecisionInput(
                umo="qq:g1", group_id="g1", user_id="u1", sender_name="Alice",
                text="闭嘴", msg_id="m_st2", persona_id="p1",
                vibe_mode=GroupChatMode.CHILL_FADE, telemetrics=RoomTelemetrics(),
                routing=RoutingResult(), presence_knob="lively",
            )
            assert (await dec.decide(inp_stop)).should_reply is False

            dag = ConversationDAG("qq:g1")
            router = ConversationRouter()
            n_email = dag.add_message(msg_id="n1", user_id="u1", sender_name="Alice", text="check my email detail", timestamp=10.0)
            r_email, _, _ = router.route_deterministic(dag, n_email, bot_id="bot", bot_names=("AI", "小安"))
            assert r_email.explicit_mention is False and r_email.vocative_mention is False
            n_voc = dag.add_message(msg_id="n2", user_id="u1", sender_name="Alice", text="我跟小安说好了", timestamp=11.0)
            r_voc, _, _ = router.route_deterministic(dag, n_voc, bot_id="bot", bot_names=("AI", "小安"))
            assert not r_voc.explicit_mention and not r_voc.vocative_mention  # reported speech
            direct = dag.add_message(msg_id="n3", user_id="u1", sender_name="Alice", text="小安，帮我看看", timestamp=12.0)
            called, _, _ = router.route_deterministic(dag, direct, bot_id="bot", bot_names=("AI", "小安"))
            assert not called.explicit_mention and called.vocative_mention

            # 3. CORE-01 + CORE-02 + CORE-16 (None group_id -> private chat, tool_loop_agent + image_urls + failure notice)
            class Image:
                url = "https://example.com/cat.png"

            class NoneGroupEvent:
                def __init__(self, text: str, comps: list | None = None, msg_id: str = "pm1") -> None:
                    self.message_str = text
                    self.unified_msg_origin = "qq:FriendMessage:u_pm"
                    self.message_obj = type("O", (), {"message_id": msg_id, "message": comps or []})()
                    self._comps = comps or []
                    self.call_llm = False

                def get_group_id(self):
                    return None

                def get_sender_id(self):
                    return "u_pm"

                def get_sender_name(self):
                    return "小明"

                def get_self_id(self):
                    return "bot"

                def get_messages(self):
                    return self._comps

                def should_call_llm(self, val: bool):
                    self.call_llm = val

            await plugin.on_message(NoneGroupEvent("看看这只猫", [Image()], msg_id="pm1"))
            await asyncio.gather(*list(plugin.scheduler.debounce._background_tasks), return_exceptions=True)
            assert len(agent_calls) == 1
            assert agent_calls[0]["images"] == ["https://example.com/cat.png"]
            assert any("工具回复成功" in m for _, m in sent)

            # Failure on explicit/private turn sends friendly notice instead of dead silence
            before_n = len(sent)
            await plugin.on_message(NoneGroupEvent("TRIGGER_FAIL", [], msg_id="pm2"))
            await asyncio.gather(*list(plugin.scheduler.debounce._background_tasks), return_exceptions=True)
            assert len(sent) == before_n + 1 and "走神" in sent[-1][1]

            # 4. XMOD-01: console_show_message_content=False masks text; True reveals it
            st_d, detail_hidden = await plugin.web_host.dispatch_http("GET", "/api/dynamics/core/session", query={"umo": "qq:FriendMessage:u_pm"})
            assert st_d == 200 and "正文已隐藏" in detail_hidden["recent_nodes"][0]["text"]
            save_full_core_config(plugin.scheduler, {"console_show_message_content": True})
            st_d2, detail_shown = await plugin.web_host.dispatch_http("GET", "/api/dynamics/core/session", query={"umo": "qq:FriendMessage:u_pm"})
            assert st_d2 == 200 and "看看这只猫" in detail_shown["recent_nodes"][0]["text"]

            # 5. CORE-10: per-group shadow_mode blocks proactive outreach
            plugin.store.set_kv("group_profiles", {"g_sh": {"shadow_mode": True, "presence_knob": "lively"}})
            out_sh = await plugin.scheduler.send_proactive_outreach(umo="qq:group:g_sh", group_id="g_sh", text="早安")
            assert out_sh["sent"] is False and out_sh["reason"] == "shadow_mode"

            # 6. CORE-14 + CORE-18 + XMOD-03: presence reset preserves shadow_mode; reset requires confirm; /群间帮助 differs; commands catalog has steam & no ghosts
            class CmdEv:
                def __init__(self, gid: str = "g_sh") -> None:
                    self._gid = gid
                    self.unified_msg_origin = f"qq:group:{gid}"
                def is_admin(self): return True
                def get_group_id(self): return self._gid
                def get_sender_id(self): return "u_admin"
                def plain_result(self, text: str): return text

            async def _collect(agen) -> str:
                return "\n".join([str(c) async for c in agen])

            res_pr = await _collect(plugin.cmd_dynamics(CmdEv("g_sh"), "presence", "reset"))
            assert "已保留观察模式" in res_pr
            assert plugin.scheduler.is_shadow_mode_for("g_sh") is True

            warn_rst = await _collect(plugin.cmd_dynamics(CmdEv("g_sh"), "reset", ""))
            assert "confirm" in warn_rst
            ok_rst = await _collect(plugin.cmd_dynamics(CmdEv("g_sh"), "reset", "confirm"))
            assert "已重置" in ok_rst

            help_txt = await _collect(plugin.cmd_qunjian_help(CmdEv("g_sh")))
            assert "使用帮助" in help_txt and "/steam" in help_txt

            st_cat, cat = await plugin.web_host.dispatch_http("GET", "/api/dynamics/core/commands")
            assert st_cat == 200
            cmd_names = {c["command"] for c in cat["commands"]}
            tool_names = {t["name"] for t in cat["llm_tools"]}
            assert "/steam" in cmd_names and "/世界" not in cmd_names and "/表情" not in cmd_names
            assert "query_steam_playing" in tool_names and "memory_search" not in tool_names

            # 7. CORE-17: Turn Replay A/B respects draft max_fragment_chars & threshold
            rep = await run_turn_replay(
                plugin.scheduler,
                {
                    "text": "帮我看看这段话",
                    "explicit_mention": True,
                    "sample_reply": "第一句非常长的内容在这里测试一下长度切分效果。第二句继续补充一些具体的实现细节给群友参考。第三句再来补充一些额外说明。",
                    "draft_config": {"max_fragments": 4, "max_fragment_chars": 40, "debounce_seconds": 1.0},
                },
            )
            assert rep["changed"] is True

            # The growth settings are opt-in and part of the persisted schema.
            full_cfg = load_full_core_config(plugin.scheduler)
            life_defaults = {"autonomy_life_enabled": False, "autonomy_life_sharing_enabled": False,
                             "autonomy_growth_life_writes_only": False, "autonomy_life_daily_limit": 6,
                             "autonomy_life_min_gap_minutes": 90}
            intake_defaults = {"core_local_text": False, "media_input_mode": "off", "media_video_vision": False,
                               "astra_vision_scope": "off", "astra_group_video": "off", "jev_vision_enabled": True}
            calibration_defaults = {"calibrated_ambient_enabled": True, "calibrated_ambient_sensible_floor": 0.36,
                                    "calibrated_ambient_lively_floor": 0.23}
            assert len(full_cfg) == 180 + len(life_defaults) + len(intake_defaults) + len(calibration_defaults)
            assert {key: full_cfg[key] for key in calibration_defaults} == calibration_defaults
            assert {key: full_cfg[key] for key in intake_defaults} == intake_defaults
            assert full_cfg["threadlm_enabled"] is True
            assert full_cfg["recipient_routing_enabled"] and full_cfg["recipient_review_enabled"]
            assert {k: full_cfg[k] for k in life_defaults} == life_defaults
            assert full_cfg["natural_dialogue_personas"] == []
            assert not full_cfg["autonomy_agency_enabled"]
            assert full_cfg["autonomy_agency_steps"] == 2 and full_cfg["autonomy_agency_reserve"] == 1
            assert full_cfg["autonomy_growth_writes_only"] is False
            assert full_cfg["autonomy_growth_enabled"] is False
            assert full_cfg["autonomy_growth_interval_hours"] == 4
            assert set(full_cfg) == {it["key"] for g in raw_schema["groups"] for it in g["items"]}
            assert {"reply_history_messages", "host_history_messages", "quote_max_chars"} <= set(full_cfg)
            assert "private_reply_provider_id" in full_cfg
            planned_items = [it["key"] for g in raw_schema["groups"] for it in g["items"] if it.get("planned") is True]
            assert "daily_rhythm_enabled" in planned_items and "console_show_message_content" not in planned_items
            assert "quote_reply_threshold" not in planned_items and "name_reply_threshold" not in planned_items
        finally:
            steam_ext.dispose()
            await plugin.terminate()

    asyncio.run(run())


def test_autonomy_api_modes_and_journal_contract(tmp_path: Path) -> None:
    async def run() -> None:
        _hub, store, handle, scheduler, web, *_ = _make_stack(tmp_path)
        try:
            st, overview = await web.dispatch_http("GET", "/api/dynamics/core/autonomy/overview")
            assert st == 200 and overview["mode"] == "off" and "stats" in overview and isinstance(overview.get("group_profiles"), list)
            st, empty = await web.dispatch_http("GET", "/api/dynamics/core/autonomy/cycles")
            assert st == 200 and empty["total"] == 0
            st, switched = await web.dispatch_http("POST", "/api/dynamics/core/autonomy/mode", body={"mode": "shadow"})
            assert st == 200 and switched["mode"] == "shadow"
            assert scheduler.runtime_tuning["autonomy_mode"] == "shadow"
            st, bad = await web.dispatch_http("POST", "/api/dynamics/core/autonomy/mode", body={"mode": "loud"})
            assert st == 400
            st, exported = await web.dispatch_http("GET", "/api/dynamics/core/autonomy/export")
            assert st == 200 and exported["count"] == 0 and exported["jsonl"] == ""
            st, missing = await web.dispatch_http("POST", "/api/dynamics/core/autonomy/label",
                                                 body={"cycle_id": "nope", "label": "should_send"})
            assert st == 400
        finally:
            await scheduler.close()
            handle.dispose()

    asyncio.run(run())
