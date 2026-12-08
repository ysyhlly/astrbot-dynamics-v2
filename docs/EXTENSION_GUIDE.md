# AstrBot Dynamics v2 — Third-Party Extension Guide

Build external AstrBot plugins that plug into **Dynamics v2 Core** (`astrbot_plugin_chat_dynamics`) using only `chat_dynamics.sdk` — zero forks, zero private imports, and zero frontend build steps.

---

## 1. Prerequisites & Import Pattern

Your AstrBot plugin depends only on Core being installed and loaded first (`astrbot_plugin_chat_dynamics >= 2.0.0`). Always import from the root `chat_dynamics.sdk` package (never private submodules) and provide a clear error if Core is missing:

```python
from __future__ import annotations

try:
    from chat_dynamics.sdk import ReplyContext, TurnEvent, register_extension
except ImportError as exc:
    raise ImportError(
        "This plugin requires 'astrbot_plugin_chat_dynamics >= 2.0.0' to be installed and loaded first."
    ) from exc
```

For standalone unit testing outside the Dynamics v2 monorepo, copy `tools/sdk_stub.py` into your test directory and call `sdk_stub.install_if_missing()`.

---

## 2. Minimal Extension Template (`main.py`)

```python
from __future__ import annotations

from pathlib import Path
from typing import Any

from astrbot.api.star import Context, Star, register
from chat_dynamics.sdk import ExtensionHandle, ReplyContext, TurnEvent, register_extension


@register("astrbot_plugin_my_ext", "you", "Example Dynamics v2 extension", "1.0.0")
class MyExtensionPlugin(Star):
    def __init__(self, context: Context, config: dict[str, Any] | None = None) -> None:
        super().__init__(context)
        self.config = dict(config or {})
        self._handle: ExtensionHandle | None = None
        self._count = 0

    async def initialize(self) -> None:
        h = register_extension(
            plugin_id="my_ext",
            version="1.0.0",
            title="My Extension",
            description="Adds custom context and a zero-frontend control panel",
            api_prefix="/api/dynamics/ext/my_ext",
        )
        self._handle = h

        # 1. Subscribe to lifecycle events (fail-open)
        h.on("on_turn_ingested", self._on_turn, priority=80)

        # 2. Inject context before Core builds a reply
        h.use("before_reply_context", self._inject_context, priority=80)

        # 3. Register a swappable slot candidate (EXPLICIT OPT-IN — never hijacks builtin!)
        h.register_slot(
            "chat.decider",
            "my_ext:strict_decider",
            self._decide,
            label="My Strict Decider",
            description="Only replies when explicitly mentioned.",
        )

        # 4. Register JSON REST API endpoints
        h.register_api("GET", "/api/dynamics/ext/my_ext/status", self._api_status)
        h.register_api("POST", "/api/dynamics/ext/my_ext/reset", self._api_reset)

        # 5. Register a declarative Schema Tab (rendered natively by Core Vue 3 SPA!)
        h.register_schema_tab(
            tab_id="my_ext_panel",
            title="My Extension",
            api_prefix="/api/dynamics/ext/my_ext",
            schema={
                "version": "1",
                "title": "My Extension",
                "sections": [
                    {
                        "id": "metrics",
                        "type": "cards",
                        "title": "Live Metrics",
                        "endpoint": "/api/dynamics/ext/my_ext/status",
                        "fields": [{"key": "seen_turns", "label": "Observed Turns"}],
                    },
                    {
                        "id": "actions",
                        "type": "actions",
                        "title": "Controls",
                        "buttons": [
                            {
                                "label": "Reset Counter",
                                "method": "POST",
                                "endpoint": "/api/dynamics/ext/my_ext/reset",
                                "variant": "primary",
                            }
                        ],
                    },
                ],
            },
        )

    async def terminate(self) -> None:
        # Mandatory on unload / hot-reload: cleans up hooks, routes, tabs, and resets active slots to builtin!
        if self._handle is not None:
            self._handle.dispose()
            self._handle = None

    def _on_turn(self, event: TurnEvent) -> None:
        self._count += 1

    def _inject_context(self, ctx: ReplyContext) -> ReplyContext:
        ctx.add_block("my_ext", f"Observed turns this session: {self._count}")
        return ctx

    async def _decide(self, dec_input: Any, **_kwargs: Any) -> dict[str, Any]:
        should = bool(getattr(dec_input, "explicit_mention", False))
        return {
            "should_reply": should,
            "action": "reply" if should else "ignore",
            "confidence": 1.0,
            "join_probability": 1.0 if should else 0.0,
            "reason": "strict",
        }

    def _api_status(self) -> dict[str, Any]:
        return {"seen_turns": self._count}

    def _api_reset(self) -> dict[str, Any]:
        self._count = 0
        return {"ok": True, "seen_turns": 0}
```

---

## 3. Swappable Strategy Slots (Explicit Opt-In & Circuit Breaker)

You can register candidates for any of the 6 official slots:

| Slot ID | Mode | When Activated |
| --- | --- | --- |
| `chat.decider` | `single` | Only when user explicitly selects your `provider_id` in Core's **Extensions & Slots** UI or config |
| `chat.pacer` | `single` | Explicit opt-in |
| `memory.retriever` | `single` | Explicit opt-in |
| `memory.reranker` | `single` | Explicit opt-in |
| `world.horizon_source` | `multi` | Explicit opt-in (additive alongside builtin RSS/Bilibili/ebook/clipping sources) |
| `visual.image_backend` | `single` | Explicit opt-in |

**Important safety rules:**
- Registering a candidate **never** overrides `"builtin"` automatically.
- If your provider raises an exception or exceeds the timeout, Core **immediately falls back to `"builtin"`** and opens a circuit breaker after repeated failures (surfaced in the Slots UI).
- Always call `handle.dispose()` in `terminate()` so hot-reloading or uninstalling cleanly falls back to `"builtin"`.

---

## 4. Custom Frontend UI (Optional Sandboxed iframe Tab)

If declarative Schema Tabs (`register_schema_tab`) are not enough and your plugin ships static HTML/JS:

```python
static_url = handle.register_static_mount("ui", Path(__file__).parent / "static_ui")
handle.register_iframe_tab(
    tab_id="my_ext_custom_ui",
    title="My Custom UI",
    iframe_url=f"{static_url}/index.html",
)
```

Core's SPA mounts your iframe with `sandbox="allow-scripts allow-forms"` (isolated origin — no `allow-same-origin` and no host auth token forwarded) and sends a `postMessage` `{ type: "dynamics:init", theme, cssVars, apiBase }` on load so your UI automatically matches AstrBot's dark/light theme.

---

## 5. Best Practices for 2G RAM Hosts

- Use `SQLiteStore` from `chat_dynamics.sdk` for WAL-mode storage instead of holding large lists in memory.
- Use `handle.llm.chat(...)`, `handle.llm.rerank(...)`, and `handle.llm.submit_background(...)` to respect Core's shared concurrency semaphore and bounded background queue.
- Lazy-import heavy libraries (`PIL`, `numpy`, `torch`, `playwright`) inside the functions that need them, never at module import time.
