# AstrBot Dynamics v2 — Architecture & Frozen SDK Contract

**SDK API Version:** `2.0` (`chat_dynamics.sdk.SDK_API_VERSION`)
**Topology:** Star Topology — 1 Core (`chat_dynamics`) + 5 Official Extensions (`dynamics_memory`, `dynamics_world`, `visual_media`, optional `steam_monitor`, optional `game_wiki`) + 1 Unified Vue 3 SPA (`web/` -> `packages/chat_dynamics/web_dist/`). See [AUTONOMY.md](AUTONOMY.md) for the autonomy layer contract (M0–M5).

---

## 1. Star Topology & Package Map

| Package (`packages/`) | Release Repo Name | Role | API Prefix |
| --- | --- | --- | --- |
| `chat_dynamics` | `astrbot_plugin_chat_dynamics` | Core dialogue scheduler, **SDK v2** (`sdk/`), Web API host, built SPA (`web_dist/` -> `pages/dynamics/`) | `/api/dynamics/core/*`, `/api/dynamics/capabilities`, `/api/dynamics/slots` |
| `dynamics_memory` | `astrbot_plugin_dynamics_memory` | Unified Memory + Social/Expression Learning + Group Chronicle + 2D QQ-Avatar Social Relations Graph | `/api/dynamics/memory/*` |
| `dynamics_world` | `astrbot_plugin_dynamics_world` | Unified Persona Clock & Narrative, Living Cabin Stage, Works/Schedule/Residents/Ecology, Worldbook/Maps (`pages/azgaar`, `pages/cabin3d`), Horizons | `/api/dynamics/world/*` |
| `visual_media` | `astrbot_plugin_visual_media` | Sticker/Meme library, unified sticker splitter, character references, multimodal image gen/edit, templates & quota governance | `/api/dynamics/visual/*` |
| `steam_monitor` | `astrbot_plugin_steam_monitor` | Optional lean Steam player status monitor, exit-debounced group notifications, achievement tracking, playtime leaderboard, `/steam` commands, `query_steam_playing` LLM tool, and `before_reply_context` `[steam_playing]` awareness | `/api/dynamics/steam/*` |
| `game_wiki` | `astrbot_plugin_game_wiki` | Optional game wiki lookup, cleaned page cache, declarative config tab | `/api/dynamics/game_wiki/*` |
| *(3rd-party plugins)* | `astrbot_plugin_*` | External plugins using `chat_dynamics.sdk` | `/api/dynamics/ext/<plugin_id>/*` |

**Explicitly excluded / dropped in v2:**
- Legacy monolithic `dynamics_games` (only the lean standalone `steam_monitor` was extracted as an optional SDK v2 plugin).
- All legacy migration shims (`db_migration.py`, `scope_migrator.py`, `adapter_migrator.py`, `legacy_adapter.py`).
- All cross-plugin private imports, `*_mixin.py`, `series_panels.py`, `series_workspace.py`, `series_hub.py`, `*_bridge.py`.
- 2D/3D graph stores & renderers in Memory; `narrative.py` / `setup_wizard.py` / `series_telemetry.py` in Core; `openai_compat.py` / `web_studio_service.py` / dual splitters in Visual.

---

## 2. Unified 4-Layer Plugin Structure

Every plugin under `packages/<plugin_id>/` follows the same clean layout:

```text
packages/<plugin_id>/
  metadata.yaml          # AstrBot plugin manifest
  _conf_schema.json      # Minimal user-facing config (engineering defaults in defaults.py)
  requirements.txt       # Minimal runtime deps (heavy deps lazy-imported)
  __init__.py
  models.py              # Dataclasses / domain models
  defaults.py            # (Optional) Engineering constants & defaults
  store/                 # SQLiteStore subclasses (WAL mode, schema versioned)
  services/              # Pure domain & orchestration logic (each file <= 600 lines)
  adapters/              # (Optional, e.g. dynamics_world Horizons feed adapters)
  static_assets/         # (Optional, e.g. dynamics_world azgaar & cabin3d isolated assets)
  api.py                 # Registers JSON REST routes & SPA tabs via ExtensionHandle
  main.py                # Thin AstrBot Star entrypoint (<= 250 lines)
```

---

## 3. Frozen SDK v2 API (`packages/chat_dynamics/sdk/`)

All cross-plugin communication MUST go exclusively through root-level `from chat_dynamics.sdk import ...` (do not import private submodules).
Zero heavy dependencies (Python stdlib only).

**AstrBot Load-Order & Hot-Reload Guarantees:**
- `astrbot_plugin_chat_dynamics` (Core) MUST be installed and loaded before extension plugins so `chat_dynamics.sdk` is registered in `sys.modules`. Standalone extensions should catch `ImportError` on `chat_dynamics.sdk` with a clear message instructing users to install/enable `astrbot_plugin_chat_dynamics >= 2.0.0`.
- When Core hot-reloads under AstrBot's plugin namespace, `sdk/hub.py` preserves the process-wide `DynamicsHub` singleton via `_dynamics_sdk_v2_state` and updates both `chat_dynamics.sdk` and its submodule aliases so previously loaded extensions stay connected seamlessly.

### 3.1 Lifecycle Registration (`ExtensionHandle`)

```python
from chat_dynamics.sdk import SDK_API_VERSION, get_hub, register_extension

handle = register_extension(
    plugin_id="dynamics_memory",
    version="2.0.0",
    title="Memory & Chronicle",
    description="Unified memory, learning, and group chronicle",
    official=True,
    api_prefix="/api/dynamics/memory",
)
```

- Re-registering an existing `plugin_id` (hot-reload) automatically calls `old_handle.dispose()` first.
- `handle.dispose()` atomically removes all event listeners, middleware, routes, tabs, static mounts, and slot candidates owned by the plugin, **automatically falling back any active single-select slot to `"builtin"`**.
- Handle properties: `handle.hub`, `handle.bus`, `handle.slots`, `handle.panel`, `handle.llm`, `handle.disposed`.

### 3.2 Event Bus & Pipeline Middleware (`EventBus`)

**4 Lifecycle Events** (fail-open, priority ascending, timeout-guarded):
- `on_turn_ingested(TurnEvent)`
- `after_reply_sent(ReplySentEvent)`
- `on_idle_tick(IdleTickEvent)`
- `on_persona_changed(PersonaChangedEvent)`

**2 Pipeline Middleware Stages** (fail-open, priority ascending; return modified object or mutate in place):
- `before_reply_context(ReplyContext) -> ReplyContext | None` — call `ctx.add_block(tag, content)` to inject context.
- `after_reply_draft(ReplyDraft) -> ReplyDraft | None` — adjust draft text/attachments or set `draft.suppress = True`.

```python
handle.on("on_turn_ingested", on_turn, priority=50)
handle.use("before_reply_context", inject_memory, priority=20)
```

### 3.3 Swappable Strategy Slots (`SlotRegistry`)

**Exact 6 Official Slots:**

| `slot_id` | `mode` | Owner | Default Active | Purpose |
| --- | --- | --- | --- | --- |
| `chat.decider` | `single` | `chat_dynamics` | `"builtin"` | Participation decision (Jev / LLM / 3rd-party) |
| `chat.pacer` | `single` | `chat_dynamics` | `"builtin"` | Reply segmentation & pacing |
| `memory.retriever` | `single` | `dynamics_memory` | `"builtin"` | Hybrid memory recall |
| `memory.reranker` | `single` | `dynamics_memory` | `"builtin"` | Recall candidate reranking |
| `world.horizon_source` | `multi` | `dynamics_world` | `["builtin:*", ...]` | Additive Horizons feed adapters |
| `visual.image_backend` | `single` | `visual_media` | `"builtin"` | Image generation & editing backend |

**Invariants (strictly enforced & tested):**
1. **Explicit Opt-In:** Calling `handle.register_slot(slot_id, provider_id, handler, ...)` NEVER hijacks an active single-select slot (remains `"builtin"`) and NEVER auto-enables a 3rd-party candidate (`is_builtin=False`) in `world.horizon_source`. Activation happens ONLY via `hub.update_slot(slot_id, active)` (Core config or `POST /api/dynamics/slots`).
2. **Circuit-Breaker Fail-Open:** On any exception or timeout in `await hub.slots.invoke(slot_id, *args, **kwargs)`, the call immediately falls back to `"builtin"`. After `max_failures` (default `3`), the circuit opens for `cooldown_seconds` (default `60s`), bypassing the failing provider until cooldown expires or the user re-selects it.
3. **Multi-Select Invocation:** `await hub.slots.invoke_all("world.horizon_source", *args, **kwargs)` invokes all active non-tripped providers with per-provider circuit isolation and returns `dict[provider_id, result]`. Adapters with multi-method interfaces may also use `hub.slots.get_active_candidates(slot_id)` together with `record_success()` / `record_failure()`.

### 3.4 Shared Storage (`SQLiteStore`) & Resource Gateway (`LLMGateway`)

- `SQLiteStore(db_path, schema_version=1)`:
  - Enables `WAL`, `synchronous=NORMAL`, `foreign_keys=ON`, `busy_timeout=5000`.
  - Tracks schema version in `_sdk_schema_meta`; subclasses override `_apply_schema(conn, current_version)`.
  - Sync & async helpers: `transaction()`, `execute()`, `executemany()`, `fetchone()`, `fetchall()`, `aexecute()`, `afetchone()`, `afetchall()`, `arun()`, `paginate(...)`, `dumps_json()`, `loads_json()`, `close()`.
- `LLMGateway(concurrency_limit=2, bg_queue_maxsize=32, default_timeout=20.0)`:
  - Core binds host providers via `bind_chat(fn)`, `bind_rerank(fn)`, `bind_embed(fn)`.
  - Plugins call `await handle.llm.chat(...)`, `await handle.llm.rerank(...)`, `await handle.llm.embed(...)`.
  - Background tasks use `handle.llm.submit_background(coro_factory, name=...)` (bounded queue drops cleanly returning `False` when full to stay 2G-RAM safe).

### 3.5 Panel Router (`PanelRouter`) & AstrBot Hosting Model

```python
handle.register_api("GET", "/api/dynamics/memory/evidence", list_evidence, summary="List evidence")
handle.register_official_tab("memory", "Memory & Chronicle", icon="brain", order=20, api_prefix="/api/dynamics/memory")
# Static assets (e.g. dynamics_world):
azgaar_url = handle.register_static_mount("azgaar", Path(__file__).parent / "static_assets" / "azgaar")
# 3rd-party zero-frontend tabs:
handle.register_schema_tab("my_ext", "My Plugin", schema={...}, api_prefix="/api/dynamics/ext/my_ext")
handle.register_iframe_tab("my_ui", "My Widget", iframe_url="/static/dynamics/my_ext/ui/index.html")
```

**Real AstrBot Hosting Contract:**
- **Exact-match Web API routes**: AstrBot's `srv_plug_route` matches `registered_web_apis` by exact string (`route == f"/{subpath}"`) under `/api/plug/<subpath>`. Core attaches a listener via `hub.panel.add_route_listener(cb)` (which replays existing routes and fires live for extensions loaded after Core) and registers each exact route as `/astrbot_plugin_chat_dynamics{route.path.removeprefix('/api')}` via `context.register_web_api(route, view_handler, [method], desc)`.
- **Plugin Pages UI**: `tools/release_split.py` emits Core's built `web_dist/` into `astrbot_plugin_chat_dynamics/pages/dynamics/` (with `_page.json`) and World's isolated `static_assets/{azgaar,cabin3d}` into `astrbot_plugin_dynamics_world/pages/{azgaar,cabin3d}/` (with `_page.json`). Inside AstrBot's dashboard, the SPA prefers `window.AstrBotPluginPage.apiGet / apiPost` (falling back to `fetch` only in standalone/dev mode). `PanelRouter.set_static_url_builder(fn)` emits neutral `plugin-page://astrbot_plugin_<plugin_id>/<mount_name>` descriptors when mounted on AstrBot so the SPA derives sibling Plugin Page URLs from its own `location.pathname` at runtime.

---

## 4. Exact HTTP JSON Contracts (Backend <-> Vue 3 SPA)

### 4.1 `GET /api/dynamics/capabilities`

Returned by `hub.get_capabilities_payload()`:

```json
{
  "sdk_version": "2.0",
  "plugins": [
    {
      "plugin_id": "chat_dynamics",
      "version": "2.0.0",
      "title": "Chat Dynamics",
      "description": "Core dialogue scheduler",
      "official": true,
      "api_prefix": "/api/dynamics/core",
      "healthy": true,
      "slots_provided": ["chat.decider:builtin", "chat.pacer:builtin"]
    }
  ],
  "tabs": [
    {
      "tab_id": "core",
      "plugin_id": "chat_dynamics",
      "title": "Overview",
      "kind": "official",
      "icon": "activity",
      "order": 10,
      "api_prefix": "/api/dynamics/core",
      "schema": null,
      "iframe_url": "",
      "static_mounts": {}
    },
    {
      "tab_id": "world",
      "plugin_id": "dynamics_world",
      "title": "World & Horizons",
      "kind": "official",
      "icon": "globe",
      "order": 30,
      "api_prefix": "/api/dynamics/world",
      "schema": null,
      "iframe_url": "",
      "static_mounts": {
        "azgaar": "/static/dynamics/dynamics_world/azgaar",
        "cabin3d": "/static/dynamics/dynamics_world/cabin3d"
      }
    }
  ],
  "static_mounts": {
    "/static/dynamics/dynamics_world/azgaar": "C:/.../static_assets/azgaar",
    "/static/dynamics/dynamics_world/cabin3d": "C:/.../static_assets/cabin3d"
  }
}
```

**Official `tab_id` conventions** (so the Vue 3 SPA maps official views deterministically):
- `"core"` (`chat_dynamics`, `order=10`)
- `"memory"` (`dynamics_memory`, `order=20`)
- `"world"` (`dynamics_world`, `order=30`)
- `"visual"` (`visual_media`, `order=40`)
- Core SPA always mounts an **Extensions & Slots** view backed by `/api/dynamics/slots`.

### 4.2 `GET /api/dynamics/slots`

Returned by `hub.get_slots_payload()`:

```json
{
  "sdk_version": "2.0",
  "slots": [
    {
      "slot_id": "chat.decider",
      "title": "Participation Decider",
      "description": "Decides whether the bot joins a group turn.",
      "owner": "chat_dynamics",
      "mode": "single",
      "active": "builtin",
      "candidates": [
        {
          "provider_id": "builtin",
          "plugin_id": "chat_dynamics",
          "label": "Builtin Jev/LLM Decider",
          "description": "",
          "is_builtin": true,
          "healthy": true,
          "circuit_open": false,
          "error_count": 0,
          "last_error": ""
        }
      ]
    },
    {
      "slot_id": "world.horizon_source",
      "title": "Horizons Feed Sources",
      "description": "Additive feed adapters for autonomous idle reading.",
      "owner": "dynamics_world",
      "mode": "multi",
      "active": ["builtin:rss", "builtin:bilibili"],
      "candidates": []
    }
  ]
}
```

### 4.3 `POST /api/dynamics/slots`

Request body:
```json
{
  "slot_id": "chat.decider",
  "active": "my_custom_decider"
}
```
(For `world.horizon_source`, `"active"` is a `string[]`, e.g. `["builtin:rss", "ext:hn"]`.)

Response body (`hub.update_slot(slot_id, active)`):
```json
{
  "sdk_version": "2.0",
  "slot": { "...updated slot_snapshot..." }
}
```
Errors: HTTP `400` on invalid payload/type (`ValueError`), HTTP `404` on unknown `slot_id` or unregistered `provider_id` (`KeyError`).

### 4.4 Declarative 3rd-Party Schema Tab Contract (`kind: "schema"`)

A 3rd-party plugin registers a `schema` dict with sections rendered natively by the SPA (zero frontend code).
**Security rule:** every section `endpoint` MUST be a relative same-origin path starting with `tab.api_prefix + "/"` (absolute URLs and cross-plugin paths are rejected by the SPA).

```json
{
  "version": "1",
  "title": "Custom Extension",
  "description": "Optional subtitle",
  "sections": [
    {
      "id": "status",
      "type": "cards",
      "title": "Metrics",
      "endpoint": "/api/dynamics/ext/my_ext/status",
      "fields": [
        { "key": "items_count", "label": "Items" },
        { "key": "status", "label": "State" }
      ]
    },
    {
      "id": "records",
      "type": "table",
      "title": "Recent Items",
      "endpoint": "/api/dynamics/ext/my_ext/items",
      "items_key": "items",
      "columns": [
        { "key": "id", "label": "ID" },
        { "key": "title", "label": "Title" }
      ]
    },
    {
      "id": "settings",
      "type": "form",
      "title": "Quick Settings",
      "endpoint": "/api/dynamics/ext/my_ext/config",
      "submit_method": "POST",
      "fields": [
        { "name": "enabled", "label": "Enabled", "type": "boolean", "default": true },
        { "name": "api_key", "label": "API Key", "type": "text", "placeholder": "..." },
        { "name": "mode", "label": "Mode", "type": "select", "options": ["fast", "accurate"] }
      ]
    },
    {
      "id": "actions",
      "type": "actions",
      "title": "Actions",
      "buttons": [
        { "label": "Sync Now", "method": "POST", "endpoint": "/api/dynamics/ext/my_ext/sync", "variant": "primary" }
      ]
    }
  ]
}
```

### 4.5 Sandboxed iframe Tab Contract (`kind: "iframe"`)

- Rendered in `<iframe :src="tab.iframe_url" sandbox="allow-scripts allow-forms">` (strictly **without** `allow-same-origin` for 3rd-party tabs so they cannot access `parent.localStorage` or escape the sandbox).
- On iframe `load`, Core SPA posts `{ type: "dynamics:init", theme: "dark"|"light", cssVars: { ... }, apiBase: "/api/dynamics" }` via `postMessage` (because an isolated iframe without `allow-same-origin` has an opaque `"null"` origin, `targetOrigin` is `"*"` — safe strictly because **no auth token or secret is ever sent** to 3rd-party frames).
- Official built-in static mounts (`dynamics_world` `azgaar` / `cabin3d`) are mounted by `WorldView.vue` with explicit same-origin `targetOrigin`.

---

## 5. Hard Guardrails (`tools/check_guardrails.py`)

- Every `.py` file under `packages/` <= **600 lines**.
- Every plugin `packages/*/main.py` <= **250 lines**.
- Zero `*_mixin.py` files; zero forbidden legacy/bridge filenames.
- Zero cross-plugin private imports (only `chat_dynamics.sdk` allowed across plugins) and zero `getattr` / `sys.modules` cross-plugin bridges.
- Clean `ruff check` and `pytest`.
