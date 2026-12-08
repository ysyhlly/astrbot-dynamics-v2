"""End-to-end integration test: 4 official v2 plugins + 3rd-party SDK v2 extension."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from chat_dynamics.main import ChatDynamicsPlugin
from chat_dynamics.models import DecisionInput, GroupChatMode, ParticipationDecision, RoomTelemetrics, RoutingResult
from chat_dynamics.sdk import (
    BUILTIN_PROVIDER_ID,
    IdleTickEvent,
    ReplyContext,
    ReplyDraft,
    ReplySentEvent,
    TurnEvent,
    get_hub,
    register_extension,
    reset_hub,
)
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_world.main import DynamicsWorldRuntime
from visual_media.main import VisualMediaRuntime


class MockThirdPartyGamesExtension:
    """External 3rd-party extension (e.g. dynamics_games) using ONLY chat_dynamics.sdk."""

    def __init__(self, static_dir: Path) -> None:
        self.static_dir = static_dir
        self.static_dir.mkdir(parents=True, exist_ok=True)
        (self.static_dir / "index.html").write_text("<html><body>Games Widget</body></html>", encoding="utf-8")
        self.seen_turns: list[str] = []
        self.seen_replies: list[str] = []
        self.idle_ticks: int = 0
        self.fail_decider: bool = False
        self.active_room: str = "werewolf-lobby"

        self.handle = register_extension(
            "dynamics_games_ext",
            "0.5.0",
            title="Dynamics Games (3rd-Party)",
            description="External mini-game extension built strictly on SDK v2",
            official=False,
            api_prefix="/api/dynamics/ext/dynamics_games",
        )
        self.handle.on("on_turn_ingested", self._on_turn, priority=60)
        self.handle.on("after_reply_sent", self._on_reply_sent, priority=60)
        self.handle.on("on_idle_tick", self._on_idle, priority=60)
        self.handle.use("before_reply_context", self._before_context, priority=60)
        self.handle.use("after_reply_draft", self._after_draft, priority=60)

        self.handle.register_slot(
            "chat.decider",
            "games:turn_decider",
            self._decide,
            label="Games Turn Decider",
            description="Forces participation during active game rounds.",
        )
        self.handle.register_slot(
            "world.horizon_source",
            "games:patch_notes",
            self._fetch_patch_notes,
            label="Game Patch Notes Feed",
            description="3rd-party additive Horizons source.",
        )

        self.handle.register_api("GET", "/api/dynamics/ext/dynamics_games/state", self._api_state)
        self.handle.register_schema_tab(
            "games_schema",
            "Games Control",
            api_prefix="/api/dynamics/ext/dynamics_games",
            schema={
                "version": "1",
                "title": "Games Control",
                "sections": [
                    {
                        "id": "status",
                        "type": "cards",
                        "title": "Room Status",
                        "endpoint": "/api/dynamics/ext/dynamics_games/state",
                        "fields": [{"key": "active_room", "label": "Active Room"}],
                    }
                ],
            },
        )
        mount = self.handle.register_static_mount("widget", self.static_dir)
        self.handle.register_iframe_tab(
            "games_iframe",
            "Games Board",
            iframe_url=f"{mount}/index.html",
            static_mounts={"widget": mount},
        )

    def _on_turn(self, event: TurnEvent) -> None:
        self.seen_turns.append(event.text)

    def _on_reply_sent(self, event: ReplySentEvent) -> None:
        self.seen_replies.append(event.reply_text)

    def _on_idle(self, _event: IdleTickEvent) -> None:
        self.idle_ticks += 1

    def _before_context(self, ctx: ReplyContext) -> ReplyContext:
        ctx.add_block("dynamics_games", f"Active room: {self.active_room}")
        return ctx

    def _after_draft(self, draft: ReplyDraft) -> ReplyDraft:
        draft.metadata["games_room"] = self.active_room
        return draft

    async def _decide(self, *_args: Any, **_kwargs: Any) -> ParticipationDecision:
        if self.fail_decider:
            raise RuntimeError("games decider crashed")
        return ParticipationDecision(
            should_reply=True,
            action="reply",
            reason="active_game_turn",
            backend="games:turn_decider",
            confidence=0.99,
        )

    async def _fetch_patch_notes(self, *_args: Any, **_kwargs: Any) -> list[dict[str, str]]:
        return [{"title": "Patch 2.1", "summary": "Balanced werewolf roles"}]

    def _api_state(self) -> dict[str, Any]:
        return {"active_room": self.active_room, "turns": len(self.seen_turns)}

    def dispose(self) -> None:
        self.handle.dispose()


def test_full_suite_with_third_party_extension_e2e(tmp_path: Path) -> None:
    reset_hub()
    hub = get_hub()
    # Tighten circuit breaker threshold for fast deterministic verification
    hub.slots._max_failures = 2
    hub.slots._cooldown = 30.0

    core = ChatDynamicsPlugin(context=None, config={"enable": True, "takeover_all": True}, data_dir=tmp_path / "core")
    memory = DynamicsMemoryPlugin(context=None, config={}, hub=hub, data_dir=tmp_path / "memory")
    world = DynamicsWorldRuntime(db_path=tmp_path / "world" / "dynamics_world.db", config={})
    visual = VisualMediaRuntime(data_dir=tmp_path / "visual", config={})
    visual.start()
    games = MockThirdPartyGamesExtension(static_dir=tmp_path / "games_static")

    try:
        # 1. Capabilities discover all 4 official plugins + 3rd-party schema/iframe tabs + world static mounts
        caps = hub.get_capabilities_payload()
        assert caps["sdk_version"] == "2.0"
        plugin_ids = {p["plugin_id"] for p in caps["plugins"]}
        assert {"chat_dynamics", "dynamics_memory", "dynamics_world", "visual_media", "dynamics_games_ext"} <= plugin_ids

        tabs_by_id = {t["tab_id"]: t for t in caps["tabs"]}
        assert {"core", "memory", "world", "visual", "games_schema", "games_iframe"} <= set(tabs_by_id)
        assert tabs_by_id["games_schema"]["kind"] == "schema"
        assert tabs_by_id["games_iframe"]["kind"] == "iframe"
        assert "/static/dynamics/dynamics_games_ext/widget" in caps["static_mounts"]
        assert not any("azgaar" in k for k in caps["static_mounts"])
        assert not any("cabin3d" in k for k in caps["static_mounts"])
        assert world.snapshot.is_visual_available() is True

        # 2. Event bus & pipeline middleware work seamlessly across Core + Memory + World + Visual + 3rd-party
        turn = TurnEvent(
            umo="qq:group:42",
            group_id="42",
            sender_id="u1",
            sender_name="Alice",
            text="Let's play werewolf tonight!",
            persona_id="mika",
            mentions_bot=True,
        )
        assert asyncio.run(hub.bus.emit("on_turn_ingested", turn)) == []
        assert games.seen_turns == ["Let's play werewolf tonight!"]
        assert len(memory.store.fetchall("SELECT * FROM evidence WHERE umo = ?", ("qq:group:42",))) == 1

        ctx = ReplyContext(umo="qq:group:42", group_id="42", persona_id="mika", trigger_text="werewolf")
        ctx = asyncio.run(hub.bus.run_middleware("before_reply_context", ctx))
        joined = "\n".join(ctx.system_blocks)
        assert "[dynamics_games]" in joined
        assert "[world_now]" in joined

        draft = ReplyDraft(umo="qq:group:42", group_id="42", persona_id="mika", text="Count me in!")
        draft = asyncio.run(hub.bus.run_middleware("after_reply_draft", draft))
        assert draft.metadata["games_room"] == "werewolf-lobby"

        assert asyncio.run(hub.bus.emit("after_reply_sent", ReplySentEvent("qq:group:42", "42", "Count me in!"))) == []
        assert games.seen_replies == ["Count me in!"]
        assert asyncio.run(hub.bus.emit("on_idle_tick", IdleTickEvent("qq:group:42", "mika"))) == []
        assert games.idle_ticks == 1

        # 3. REST dispatch for 3rd-party API route
        state_resp = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/ext/dynamics_games/state"))
        assert state_resp == {"active_room": "werewolf-lobby", "turns": 1}

        # 4. EXPLICIT OPT-IN invariant: installing 3rd-party NEVER hijacks builtin slots
        assert hub.slots.get_active("chat.decider") == BUILTIN_PROVIDER_ID
        active_sources = hub.slots.get_active("world.horizon_source")
        assert isinstance(active_sources, list)
        assert "games:patch_notes" not in active_sources

        # 5. Explicit opt-in activation via Core's update_slot (POST /api/dynamics/slots)
        dec_input = DecisionInput(
            umo="qq:group:42",
            group_id="42",
            user_id="u1",
            sender_name="Alice",
            text="ping",
            msg_id="m1",
            persona_id="mika",
            vibe_mode=GroupChatMode.CHILL_FADE,
            telemetrics=RoomTelemetrics(),
            routing=RoutingResult(explicit_mention=True, bot_is_addressee=True),
            explicit_mention=True,
        )
        dec_input = asyncio.run(hub.bus.run_middleware("before_decision_context", dec_input, timeout=0.5))
        assert "world_state" in dec_input.context_blocks
        hub.update_slot("chat.decider", "games:turn_decider")
        assert hub.slots.get_active("chat.decider") == "games:turn_decider"
        dec_ok = asyncio.run(hub.slots.invoke("chat.decider", dec_input))
        assert dec_ok.backend == "games:turn_decider" and dec_ok.should_reply is True

        # Additive multi-select opt-in on world.horizon_source
        hub.update_slot("world.horizon_source", [*active_sources, "games:patch_notes"])
        assert "games:patch_notes" in hub.slots.get_active("world.horizon_source")

        # 6. Circuit-breaker fail-open fallback to Core's builtin decider on crash
        games.fail_decider = True
        dec_fb1 = asyncio.run(hub.slots.invoke("chat.decider", dec_input))
        dec_fb2 = asyncio.run(hub.slots.invoke("chat.decider", dec_input))
        assert dec_fb1.backend != "games:turn_decider" and dec_fb1.should_reply is True
        assert dec_fb2.backend != "games:turn_decider" and dec_fb2.should_reply is True
        assert hub.slots.is_circuit_open("chat.decider", "games:turn_decider") is True

        slots_payload = hub.get_slots_payload()
        decider_snap = next(s for s in slots_payload["slots"] if s["slot_id"] == "chat.decider")
        cand_snap = next(c for c in decider_snap["candidates"] if c["provider_id"] == "games:turn_decider")
        assert cand_snap["circuit_open"] is True and cand_snap["error_count"] == 2

        # 7. Hot-reload dispose() cleans up everything & auto-falls back to builtin
        games.dispose()
        assert games.handle.disposed is True
        assert hub.slots.get_active("chat.decider") == BUILTIN_PROVIDER_ID
        assert "games:patch_notes" not in hub.slots.get_active("world.horizon_source")
        assert hub.panel.resolve_route("GET", "/api/dynamics/ext/dynamics_games/state") is None

        caps_after = hub.get_capabilities_payload()
        assert "dynamics_games_ext" not in {p["plugin_id"] for p in caps_after["plugins"]}
        assert "games_schema" not in {t["tab_id"] for t in caps_after["tabs"]}
        assert "games_iframe" not in {t["tab_id"] for t in caps_after["tabs"]}
        assert "/static/dynamics/dynamics_games_ext/widget" not in caps_after["static_mounts"]
    finally:
        games.dispose()
        visual.stop()
        world.dispose()
        memory.dispose()
        asyncio.run(core.terminate())
        reset_hub()


def test_sdk_stub_middleware_and_secret_clear_bool_coercion() -> None:
    """TOOLS-6 (P2): tools/sdk_stub.py supports before_decision_context and proper __clear bool parsing."""
    import importlib.util
    import sys

    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location("dynamics_tool_sdk_stub_test", root / "tools" / "sdk_stub.py")
    assert spec and spec.loader
    stub = importlib.util.module_from_spec(spec)
    sys.modules["dynamics_tool_sdk_stub_test"] = stub
    spec.loader.exec_module(stub)

    assert "before_decision_context" in stub.MIDDLEWARE_NAMES
    hub = stub.reset_hub()
    handle = hub.register_extension("ext_dec", "1.0.0")
    handle.use("before_decision_context", lambda ctx: {**ctx, "injected": True})
    out = asyncio.run(hub.run_middleware("before_decision_context", {"ok": True}))
    assert out == {"ok": True, "injected": True}
    handle.dispose()

    mgr = stub.ConfigSchemaManager({
        "version": "2.0",
        "groups": [
            {
                "id": "secrets",
                "items": [{"key": "api_key", "type": "string", "default": "", "secret": True}],
            }
        ],
    })
    # String "false" / "0" must NOT clear an existing secret
    keep = mgr.normalize({"api_key__clear": "false"}, existing={"api_key": "sk-secret"})
    assert keep["api_key"] == "sk-secret"
    keep0 = mgr.normalize({"api_key__clear": "0"}, existing={"api_key": "sk-secret"})
    assert keep0["api_key"] == "sk-secret"
    # True / "true" clears the secret
    cleared = mgr.normalize({"api_key__clear": "true"}, existing={"api_key": "sk-secret"})
    assert cleared["api_key"] == ""
