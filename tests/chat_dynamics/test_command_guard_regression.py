"""Regression tests ensuring slash/wake commands never trigger chat_dynamics or host LLM."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from steam_monitor.main import SteamMonitorPlugin

from chat_dynamics.main import ChatDynamicsPlugin
from chat_dynamics.sdk import reset_hub
from chat_dynamics.services.command_guard import is_command_event, is_command_text, resolve_display_text
from chat_dynamics.services.host_adapter import extract_event_fields
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_world.main import DynamicsWorldPlugin
from visual_media.main import VisualMediaPlugin


class At:
    def __init__(self, qq: str) -> None:
        self.qq = qq


class Plain:
    def __init__(self, text: str) -> None:
        self.text = text


class Reply:
    def __init__(self, msg_id: str, sender_id: str = "") -> None:
        self.id = msg_id
        self.sender_id = sender_id


class CommandFilter:
    pass


class FakeHandlerMeta:
    def __init__(self, filters: list[Any]) -> None:
        self.event_filters = filters


class FakeAstrEvent:
    """Faithfully mirrors AstrBot's AstrMessageEvent state after WakingCheckStage."""

    def __init__(
        self,
        raw_text: str,
        *,
        group_id: str = "620537488",
        sender_id: str = "2297418135",
        sender_name: str = "Admin",
        bot_id: str = "3789000000",
        comps: list[Any] | None = None,
        wake_prefixes: tuple[str, ...] = ("/",),
        matched_command: bool = False,
        at_bot: bool = False,
        stopped: bool = False,
        role: str = "admin",
        simulate_waking_stage: bool = True,
    ) -> None:
        self._group_id = group_id
        self._sender_id = sender_id
        self._sender_name = sender_name
        self._bot_id = bot_id
        self.role = role
        self.unified_msg_origin = (
            f"夏目安安:GroupMessage:{group_id}" if group_id else f"夏目安安:FriendMessage:{sender_id}"
        )
        self._comps = list(comps) if comps is not None else ([At(bot_id), Plain(raw_text)] if at_bot else [Plain(raw_text)])
        self.message_obj = type(
            "AstrBotMessage",
            (),
            {
                "message_id": f"m_{abs(hash((raw_text, group_id, sender_id))) % 100000}",
                "message_str": raw_text,
                "message": self._comps,
                "self_id": bot_id,
            },
        )()
        self.message_str = raw_text.strip()
        self._extras: dict[str, Any] = {}
        self.is_wake = False
        self.is_at_or_wake_command = False
        self.call_llm = False
        self._stopped = stopped
        self.should_call_llm_calls: list[bool] = []
        self.stop_event_calls = 0

        if simulate_waking_stage:
            stripped = raw_text.strip()
            for pref in wake_prefixes:
                if pref and stripped.startswith(pref):
                    if not (
                        group_id
                        and self._comps
                        and isinstance(self._comps[0], At)
                        and str(self._comps[0].qq) not in {bot_id, "all"}
                    ):
                        self.is_wake = True
                        self.is_at_or_wake_command = True
                        self.message_str = stripped[len(pref) :].strip()
                        self._extras["_consumed_wake_prefix"] = pref
                    break
            if not self.is_wake and (at_bot or not group_id):
                self.is_wake = True
                self.is_at_or_wake_command = True
            if matched_command:
                self._extras["activated_handlers"] = [FakeHandlerMeta([CommandFilter()])]

    def get_group_id(self) -> str:
        return self._group_id

    def get_sender_id(self) -> str:
        return self._sender_id

    def get_sender_name(self) -> str:
        return self._sender_name

    def get_self_id(self) -> str:
        return self._bot_id

    def get_messages(self) -> list[Any]:
        return self._comps

    def get_extra(self, key: str | None = None, default: Any = None) -> Any:
        return self._extras if key is None else self._extras.get(key, default)

    def is_admin(self) -> bool:
        return self.role == "admin"

    def should_call_llm(self, call_llm: bool) -> None:
        self.should_call_llm_calls.append(call_llm)
        self.call_llm = call_llm

    def stop_event(self) -> None:
        self._stopped = True
        self.stop_event_calls += 1

    def is_stopped(self) -> bool:
        return self._stopped

    def plain_result(self, text: str) -> dict[str, Any]:
        return {"kind": "plain", "text": text}

    def image_result(self, path: str) -> dict[str, Any]:
        return {"kind": "image", "path": path}

    def chain_result(self, chain: list[Any]) -> dict[str, Any]:
        return {"kind": "chain", "chain": chain}


class FakeHostContext:
    def __init__(self, wake_prefixes: list[str] | None = None) -> None:
        self.wake_prefixes = list(wake_prefixes if wake_prefixes is not None else ["/"])
        self.llm_calls: list[dict[str, Any]] = []
        self.sent: list[tuple[str, Any]] = []

    def get_config(self, umo: str | None = None) -> dict[str, Any]:
        _ = umo
        return {"wake_prefix": list(self.wake_prefixes)}

    async def llm_generate(self, **kwargs: Any) -> Any:
        self.llm_calls.append(kwargs)
        return type("Resp", (), {"completion_text": "LLM reply"})()

    async def send_message(self, umo: str, msg: Any) -> None:
        self.sent.append((umo, msg))


def test_slash_and_wake_commands_never_trigger_chat_dynamics_or_host_llm(tmp_path: Path) -> None:
    async def run() -> None:
        reset_hub()
        ctx = FakeHostContext(wake_prefixes=["/", "!"])
        plugin = ChatDynamicsPlugin(
            ctx,
            config={"enable": True, "takeover_all": True, "private_chat_enabled": True, "debounce_seconds": 0.01},
            data_dir=tmp_path,
        )
        plugin.scheduler._sleep = lambda _s: asyncio.sleep(0)  # type: ignore[assignment]

        try:
            command_cases = [
                # Real production regression: AstrBot WakingCheckStage strips "/" before on_message runs!
                FakeAstrEvent("/今日老婆", matched_command=True),
                FakeAstrEvent("/群间", matched_command=True),
                FakeAstrEvent("/dynamics status", matched_command=True),
                FakeAstrEvent("/steam 列表", matched_command=True),
                FakeAstrEvent("/生图 一只橘猫", matched_command=True),
                FakeAstrEvent("/记忆", matched_command=True),
                # Unmatched/disabled builtin commands must ALSO never reach chat_dynamics or host LLM.
                FakeAstrEvent("/help", matched_command=False),
                FakeAstrEvent("/new", matched_command=False),
                FakeAstrEvent("/unknown_cmd arg1", matched_command=False),
                # Leading whitespace before slash.
                FakeAstrEvent("   /help", matched_command=False),
                # @bot /command (with waking_stage stripping AND without stripping).
                FakeAstrEvent("/群间", at_bot=True, matched_command=True),
                FakeAstrEvent("/help", at_bot=True, wake_prefixes=(), matched_command=False),
                FakeAstrEvent("@夏目安安 /help", at_bot=True, wake_prefixes=(), matched_command=False),
                # Reply + @bot + /command.
                FakeAstrEvent(
                    "/dynamics why",
                    comps=[Reply("m1", "3789000000"), At("3789000000"), Plain(" /dynamics why")],
                    matched_command=True,
                ),
                # @other_bot /command (e.g. another QQ bot's slash command).
                FakeAstrEvent(
                    " @幽幽子(3889001246) /今日猪猪",
                    comps=[At("3889001246"), Plain(" /今日猪猪")],
                    matched_command=False,
                ),
                # Private chat slash command.
                FakeAstrEvent("/help", group_id="", matched_command=False),
                FakeAstrEvent("/群间", group_id="", matched_command=True),
                # Custom symbolic wake_prefix configured on host ("!").
                FakeAstrEvent("!status", wake_prefixes=("/", "!"), matched_command=False),
                # Word wake_prefix that matched a registered CommandFilter.
                FakeAstrEvent("安安 群间", wake_prefixes=("安安",), matched_command=True),
            ]

            for idx, ev in enumerate(command_cases):
                await plugin.on_message(ev)
                assert ev.call_llm is True, f"case #{idx} must suppress host default LLM via should_call_llm(True)"
                assert ev.stop_event_calls == 0, f"case #{idx} must NOT stop_event() so sibling commands still execute"

            # Already-stopped event must be ignored immediately.
            stopped_ev = FakeAstrEvent("普通聊天", at_bot=True, stopped=True)
            await plugin.on_message(stopped_ev)

            assert ctx.llm_calls == []
            assert ctx.sent == []
            assert plugin.scheduler._sessions == {}

            # Defense-in-depth: direct scheduler.ingest_message rejects slash command text.
            assert await plugin.scheduler.ingest_message(
                umo="qq:group:620537488", group_id="620537488", user_id="u1", sender_name="Alice", text="/help"
            ) is False
        finally:
            await plugin.terminate()

    asyncio.run(run())


def test_normal_messages_with_slashes_kaomojis_and_name_wake_remain_unaffected(tmp_path: Path) -> None:
    async def run() -> None:
        reset_hub()
        ctx = FakeHostContext(wake_prefixes=["/", "安安"])
        plugin = ChatDynamicsPlugin(
            ctx,
            config={"enable": True, "takeover_all": True, "debounce_seconds": 0.01},
            data_dir=tmp_path,
        )
        plugin.scheduler._sleep = lambda _s: asyncio.sleep(0)  # type: ignore[assignment]

        try:
            # 1. URLs and mid-sentence slashes are normal chat (NOT commands).
            for normal_text in ("https://example.com/a/b", "今天吃面/米饭", "比例大概 3/4 左右"):
                assert is_command_text(normal_text) is False
                ev = FakeAstrEvent(normal_text, wake_prefixes=("/", "安安"))
                assert is_command_event(ev, context=ctx) is False
                await plugin.on_message(ev)

            # 2. Kaomojis starting with "/" (even after WakingCheckStage stripped leading "/") are NOT commands
            #    AND must NOT falsely mark bot_id as mentioned (so they don't trigger direct LLM reply!).
            for kaomoji in ("///", "///w///", r"/w\\", r"/(=ω=)\\"):
                ev = FakeAstrEvent(kaomoji, wake_prefixes=("/",))
                assert is_command_event(ev, context=ctx) is False, f"{kaomoji!r} should not be misclassified as command"
                assert resolve_display_text(ev) == kaomoji
                fields = extract_event_fields(ev, bot_id="3789000000", is_private=False)
                assert "3789000000" not in fields["mentioned_users"], f"{kaomoji!r} must not fake @bot mention"
                await plugin.on_message(ev)

            # None of those ambient messages or kaomojis should have forced a direct LLM reply.
            assert ctx.llm_calls == []

            # 3. Direct @bot chat and natural-language wake_prefix ("安安 你好") STILL reach chat_dynamics & reply!
            at_ev = FakeAstrEvent("今天吃面/米饭好呢？", at_bot=True, wake_prefixes=("/", "安安"))
            assert is_command_event(at_ev, context=ctx) is False
            await plugin.on_message(at_ev)
            await asyncio.gather(*list(plugin.scheduler.debounce._background_tasks), return_exceptions=True)
            assert len(ctx.llm_calls) == 1

            name_wake_ev = FakeAstrEvent("安安 帮我选面/米饭", wake_prefixes=("/", "安安"), matched_command=False)
            assert is_command_event(name_wake_ev, context=ctx) is False
            await plugin.on_message(name_wake_ev)
            await asyncio.gather(*list(plugin.scheduler.debounce._background_tasks), return_exceptions=True)
            assert len(ctx.llm_calls) == 2
        finally:
            await plugin.terminate()

    asyncio.run(run())


def test_all_five_packages_commands_suppress_llm_and_stop_event_after_yield(tmp_path: Path, monkeypatch) -> None:
    async def run() -> None:
        reset_hub()
        ctx = FakeHostContext()

        async def _collect_and_verify(gen, ev: FakeAstrEvent) -> list[Any]:
            yielded: list[Any] = []
            async for item in gen:
                # Must suppress default LLM BEFORE delivering, and MUST NOT stop_event before RespondStage sends!
                assert ev.call_llm is True
                assert ev.is_stopped() is False
                yielded.append(item)
            # After final yield, command MUST call stop_event() so no downstream handler or LLM fallback runs!
            assert yielded, "command must yield at least one response"
            assert ev.is_stopped() is True
            assert ev.call_llm is True
            return yielded

        core = ChatDynamicsPlugin(ctx, config={"enable": True, "takeover_all": True}, data_dir=tmp_path / "core")
        mem = DynamicsMemoryPlugin(ctx, config={}, data_dir=tmp_path / "mem")
        world = DynamicsWorldPlugin(ctx, config={})
        world.runtime.dispose()
        from dynamics_world.runtime import DynamicsWorldRuntime

        world.runtime = DynamicsWorldRuntime(
            db_path=tmp_path / "world" / "world.db", config={"legacy_cabin_commands_enabled": True}
        )

        monkeypatch.setattr("visual_media.main.StarTools.get_data_dir", staticmethod(lambda _n: tmp_path / "visual"))
        visual = VisualMediaPlugin(ctx, config={})
        visual.runtime.start()

        monkeypatch.setattr("steam_monitor.main.StarTools.get_data_dir", staticmethod(lambda _n: tmp_path / "steam"))
        steam = SteamMonitorPlugin(ctx, config={})
        steam.runtime.start(start_poller=False)

        try:
            # 1. chat_dynamics commands
            for fn, text, args in [
                (core.cmd_qunjian, "/群间", ()),
                (core.cmd_qunjian_help, "/群间帮助", ()),
                (core.cmd_dynamics_stop, "/dynamics_stop", ()),
                (core.cmd_dynamics, "/dynamics status", ("status", "")),
            ]:
                ev = FakeAstrEvent(text, matched_command=True)
                await _collect_and_verify(fn(ev, *args), ev)

            # 2. dynamics_memory commands
            for fn, text, args in [
                (mem.cmd_memory, "/记忆", ()),
                (mem.cmd_search_memory, "/搜索记忆 茶", ("茶",)),
                (mem.cmd_learning_status, "/学习状态", ()),
                (mem.cmd_culture, "/群梗", ()),
                (mem.cmd_on_this_day, "/那年今日", ()),
            ]:
                ev = FakeAstrEvent(text, matched_command=True)
                await _collect_and_verify(fn(ev, *args), ev)

            # 3. dynamics_world commands
            for fn, text in [
                (world.life_snapshot_command, "/随手拍"),
                (world.cabin_help_command, "/小屋"),
                (world.world_journal_command, "/世界手账"),
                (world.cabin_bookshelf_command, "/书架"),
                (world.cmd_opt_out_horizons, "/见闻退订"),
            ]:
                ev = FakeAstrEvent(text, matched_command=True)
                await _collect_and_verify(fn(ev), ev)

            # 4. visual_media commands (including multi-yield /生图)
            for fn, text, args in [
                (visual.cmd_visual_help, "/视觉帮助", ()),
                (visual.cmd_list_chars, "/视觉角色", ()),
                (visual.cmd_generate, "/生图 一只小猫", ("一只小猫",)),
            ]:
                ev = FakeAstrEvent(text, matched_command=True)
                out = await _collect_and_verify(fn(ev, *args), ev)
                if fn is visual.cmd_generate:
                    assert len(out) == 2

            # 5. steam_monitor commands
            for fn, text, args in [
                (steam.cmd_steam, "/steam 帮助", ("帮助",)),
                (steam.cmd_steam_who, "/steamwho", ()),
            ]:
                ev = FakeAstrEvent(text, matched_command=True)
                await _collect_and_verify(fn(ev, *args), ev)
        finally:
            await steam.terminate()
            await visual.terminate()
            await world.terminate()
            await mem.terminate()
            await core.terminate()

    asyncio.run(run())
