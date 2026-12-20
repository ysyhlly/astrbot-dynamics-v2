import test from "node:test";
import "./threadGraph.test.ts";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  assertApiPayloadOk,
  computeConfigDiff,
  formatAuditDiffSummary,
  formatListText,
  isSameOriginUrl,
  isSecretKey,
  parseListText,
  parsePluginPageDescriptor,
  resolveClampedPageOffset,
  resolveStaticUrl,
  SECRET_MASK,
  stripConfigMetaKeys,
  toBridgeEndpoint,
  toPlainCloneable,
  unwrapWorld,
} from "../src/api/urls.ts";
import { buildProviderGroups, detectProviderPool } from "../src/composables/providerMatch.ts";
import {
  getImageProviderPreset,
  imageFieldPlaceholder,
  isBuiltinDefaultImageModel,
  normalizeImageProvider,
  resolveImageModelForProvider,
} from "../src/composables/visualProtocols.ts";
import { isOfficialPluginTab, partitionSidebarTabs } from "../src/composables/tabClassify.ts";
import {
  buildSnapshotReplayPayload,
  countActiveOverrides,
  createDefaultCounterfactual,
  DECISION_LABEL_SPECS,
  formatDecisionAction,
  formatPluginBlocksSummary,
  type DecisionSnapshot,
} from "../src/composables/decisionSnapshots.ts";
import { handleMockRequest, MOCK_CAPABILITIES } from "../src/api/mock.ts";

test("resolveStaticUrl derives sibling AstrBot Plugin Page URL from runtime pathname", () => {
  const astrbotPath = "/api/plugin/page/astrbot_plugin_chat_dynamics/dynamics/index.html";
  assert.equal(
    resolveStaticUrl("plugin-page://astrbot_plugin_dynamics_world/azgaar", astrbotPath),
    "/api/plugin/page/astrbot_plugin_dynamics_world/azgaar/index.html",
  );
  assert.equal(
    resolveStaticUrl("plugin-page://astrbot_plugin_dynamics_world/cabin3d/index.html", astrbotPath),
    "/api/plugin/page/astrbot_plugin_dynamics_world/cabin3d/index.html",
  );
  assert.equal(
    resolveStaticUrl(
      { plugin: "astrbot_plugin_dynamics_world", page: "azgaar" },
      "/dashboard/plugins/astrbot_plugin_chat_dynamics/dynamics/",
    ),
    "/dashboard/plugins/astrbot_plugin_dynamics_world/azgaar/index.html",
  );
});

test("resolveStaticUrl falls back cleanly to /static/dynamics/* in standalone dev", () => {
  assert.equal(
    resolveStaticUrl("plugin-page://astrbot_plugin_dynamics_world/azgaar", "/"),
    "/static/dynamics/dynamics_world/azgaar/index.html",
  );
  assert.equal(
    resolveStaticUrl("/static/dynamics/dynamics_world/cabin3d/index.html", "/"),
    "/static/dynamics/dynamics_world/cabin3d/index.html",
  );
});

test("resolveStaticUrl blocks cross-origin schemes and path traversal", () => {
  assert.throws(() => resolveStaticUrl("https://evil.example/a.html", "/"));
  assert.throws(() => resolveStaticUrl("//evil.example/a.html", "/"));
  assert.throws(() => resolveStaticUrl("javascript:alert(1)", "/"));
  assert.throws(() => resolveStaticUrl("plugin-page://../etc/passwd", "/"));
  assert.throws(() =>
    resolveStaticUrl("plugin-page://astrbot_plugin_dynamics_world/azgaar/../../secret", "/"),
  );
  assert.equal(isSameOriginUrl("/api/dynamics/capabilities", "http://127.0.0.1:6185/"), true);
  assert.equal(isSameOriginUrl("https://evil.example/x", "http://127.0.0.1:6185/"), false);
});

test("toBridgeEndpoint normalizes /api/dynamics/* for AstrBotPluginPage bridge", () => {
  assert.equal(toBridgeEndpoint("/api/dynamics/capabilities"), "dynamics/capabilities");
  assert.equal(toBridgeEndpoint("/api/dynamics/memory/stats?umo=g1"), "dynamics/memory/stats");
  assert.throws(() => toBridgeEndpoint("https://evil.example/steal"));
  assert.throws(() => toBridgeEndpoint("/api/dynamics/../secret"));
});

test("toPlainCloneable strips nested Vue-style Proxy objects so structuredClone / postMessage succeeds", () => {
  const nestedArrayProxy = new Proxy(["10086", "20480"], {});
  const configProxy = new Proxy(
    {
      debounce_seconds: 3.5,
      takeover_groups: nestedArrayProxy,
      meta: new Proxy({ nested: true }, {}),
    },
    {},
  );
  // Raw Proxy throws DataCloneError in structuredClone / window.postMessage
  assert.throws(() => structuredClone(configProxy));

  const plain = toPlainCloneable({ config: configProxy });
  const cloned = structuredClone(plain);
  assert.deepEqual(cloned, {
    config: {
      debounce_seconds: 3.5,
      takeover_groups: ["10086", "20480"],
      meta: { nested: true },
    },
  });
});

test("parsePluginPageDescriptor parses plugin-page:// URIs for AstrBot navigateToPlugin", () => {
  assert.deepEqual(
    parsePluginPageDescriptor("plugin-page://astrbot_plugin_dynamics_world/cabin3d"),
    { plugin: "astrbot_plugin_dynamics_world", page: "cabin3d", file: "index.html" },
  );
  assert.deepEqual(
    parsePluginPageDescriptor("plugin-page://astrbot_plugin_dynamics_world/azgaar/index.html"),
    { plugin: "astrbot_plugin_dynamics_world", page: "azgaar", file: "index.html" },
  );
  assert.equal(parsePluginPageDescriptor("/static/dynamics/dynamics_world/azgaar"), null);
  assert.throws(() => parsePluginPageDescriptor("plugin-page://../evil/page"));
});

test("unwrapWorld handles both raw {ok, data} envelopes and AstrBot bridge-unwrapped payloads", () => {
  // Standalone fetch returns { ok: true, data: { items: [...] } }
  const wrapped = { ok: true, data: { items: [{ id: "wb1" }], total: 1 } };
  assert.deepEqual(unwrapWorld<{ items: Array<{ id: string }>; total: number }>(wrapped), {
    items: [{ id: "wb1" }],
    total: 1,
  });

  // AstrBot PluginViewPage bridge already unwraps .data -> arrives directly as { items: [...] }
  const bridgeUnwrapped = { items: [{ id: "wb1" }], total: 1 };
  assert.deepEqual(unwrapWorld<{ items: Array<{ id: string }>; total: number }>(bridgeUnwrapped), {
    items: [{ id: "wb1" }],
    total: 1,
  });

  // SillyTavern V2 card has its own `data` field without `ok` — must NOT be double-unwrapped!
  const stCard = { spec: "chara_card_v2", data: { name: "Alice" } };
  assert.deepEqual(unwrapWorld(stCard), stCard);
  assert.deepEqual(unwrapWorld({ ok: true, data: stCard }), stCard);

  assert.deepEqual(unwrapWorld(null), {});
  assert.deepEqual(unwrapWorld(undefined), {});
});

test("computeConfigDiff detects changed fields and formats Chinese labels cleanly", () => {
  const base = {
    enable: true,
    debounce_seconds: 2.5,
    takeover_groups: ["10086"],
    presence_knob: "sensible",
  };
  const draft = {
    enable: false,
    debounce_seconds: 3.5,
    takeover_groups: ["10086", "20480"],
    presence_knob: "sensible",
  };
  const diffs = computeConfigDiff(base, draft, {
    enable: "启用群间调度",
    debounce_seconds: "碎发防抖窗口",
    takeover_groups: "接管群白名单",
  });
  assert.equal(diffs.length, 3);
  assert.deepEqual(diffs[0], {
    key: "enable",
    label: "启用群间调度",
    before: "开启",
    after: "关闭",
  });
  assert.deepEqual(diffs[1], {
    key: "debounce_seconds",
    label: "碎发防抖窗口",
    before: "2.5",
    after: "3.5",
  });
  assert.deepEqual(diffs[2], {
    key: "takeover_groups",
    label: "接管群白名单",
    before: "10086",
    after: "10086, 20480",
  });
});

test("detectProviderPool classifies all 5 provider pools without overriding explicit options", () => {
  assert.equal(detectProviderPool("decision_provider"), "decision");
  assert.equal(detectProviderPool("rerank_provider"), "rerank");
  assert.equal(detectProviderPool("rerank_provider_id"), "rerank");
  assert.equal(detectProviderPool("topic_reranker_provider"), "rerank");
  assert.equal(detectProviderPool("discussion_reranker_provider"), "rerank");
  assert.equal(detectProviderPool("embedding_provider"), "embedding");
  assert.equal(detectProviderPool("embedding_provider_id"), "embedding");
  assert.equal(detectProviderPool("video_audio_stt_provider"), "stt");
  assert.equal(detectProviderPool("reply_provider"), "chat");
  assert.equal(detectProviderPool("decision_llm_provider"), "chat");
  assert.equal(detectProviderPool("analysis_provider"), "chat");
  assert.equal(detectProviderPool("provider_settings_llm_provider_id"), "chat");
  assert.equal(detectProviderPool("image_provider", true), null);
  assert.equal(detectProviderPool("provider_settings_llm_stream_mode"), null);
  assert.equal(detectProviderPool("allow_same_provider_for_review"), null);
});

test("buildProviderGroups preserves unknown saved IDs and adds chat fallback for decision pool", () => {
  const catalog = {
    chat: [{ id: "gemini_main", model: "gemini-4", label: "gemini_main · gemini-4" }],
    decision: [{ id: "typesafe_decision", model: "decision-model-preview" }],
    rerank: [{ id: "bge_rerank", model: "bge-reranker-v2" }],
    embedding: [],
    stt: [],
    all: [
      { id: "gemini_main", model: "gemini-4" },
      { id: "typesafe_decision", model: "decision-model-preview" },
      { id: "bge_rerank", model: "bge-reranker-v2" },
    ],
  };

  const decRes = buildProviderGroups("decision", catalog, "typesafe_decision");
  assert.equal(decRes.hasCurrentInList, true);
  assert.equal(decRes.groups.length, 2);
  assert.equal(decRes.groups[0].options[0].text, "typesafe_decision · decision-model-preview");
  assert.equal(decRes.groups[1].options[0].id, "gemini_main");

  const customRes = buildProviderGroups("rerank", catalog, "legacy_deleted_reranker");
  assert.equal(customRes.hasCurrentInList, false);
  assert.equal(customRes.groups[0].options[0].id, "bge_rerank");
});

test("visualProtocols exposes xai and dashscope presets and normalizes aliyun aliases", () => {
  assert.equal(normalizeImageProvider("aliyun"), "dashscope");
  assert.equal(normalizeImageProvider("Alibaba"), "dashscope");
  assert.equal(getImageProviderPreset("xai")?.defaultBase, "https://api.x.ai/v1");
  assert.equal(getImageProviderPreset("aliyun")?.id, "dashscope");
  assert.match(imageFieldPlaceholder("image_api_base", "xai"), /api\.x\.ai\/v1/);
  assert.match(imageFieldPlaceholder("image_api_base", "dashscope"), /dashscope\.aliyuncs\.com/);
  assert.match(imageFieldPlaceholder("image_model", "xai"), /grok-imagine-image/);
  assert.match(imageFieldPlaceholder("image_model", "dashscope"), /qwen-image/);
});

test("WEB-01 & XMOD-02: stripConfigMetaKeys, computeConfigDiff and audit summary never expose plaintext secrets", () => {
  const rawPayload = {
    enabled: true,
    steam_api_key: SECRET_MASK,
    steam_api_key_set: true,
    steam_api_key_masked: "ABCD***89",
    image_api_key: "••••••••",
    image_api_key_set: true,
    image_api_key_masked: "sk-1***99",
    warnings: [],
    ok: true,
  };
  const secretKeys = new Set(["steam_api_key", "image_api_key"]);
  const stripped = stripConfigMetaKeys(rawPayload, secretKeys);

  // Never pre-fill literal mask characters or leak *_masked/*_set into editable config
  assert.equal(stripped.config.steam_api_key, "");
  assert.equal(stripped.config.image_api_key, "");
  assert.equal("steam_api_key_masked" in stripped.config, false);
  assert.equal("steam_api_key_set" in stripped.config, false);
  assert.equal(stripped.secretSetFlags.steam_api_key, true);
  assert.equal(stripped.secretMaskedMap.steam_api_key, "ABCD***89");

  // Typing a new plaintext key must be masked in UI diffs AND audit log summary
  const superSecret = "sk-super-secret-plaintext-key-987654";
  const diffs = computeConfigDiff(
    stripped.config,
    {
      ...stripped.config,
      steam_api_key: superSecret,
      image_api_key__clear: true,
      enabled: false,
    },
    { steam_api_key: "Steam Key", image_api_key: "生图密钥", enabled: "总开关" },
    secretKeys,
  );
  assert.equal(diffs.length, 3);
  const joinedDiffs = JSON.stringify(diffs);
  assert.equal(joinedDiffs.includes(superSecret), false);

  const steamDiff = diffs.find((d) => d.key === "steam_api_key");
  assert.equal(steamDiff?.isSecret, true);
  assert.match(steamDiff?.after ?? "", /已脱敏/);

  const clearDiff = diffs.find((d) => d.key === "image_api_key__clear");
  assert.equal(clearDiff?.isSecret, true);
  assert.match(clearDiff?.after ?? "", /清空密钥/);

  const auditLines = formatAuditDiffSummary(diffs, secretKeys);
  assert.equal(auditLines.join("\n").includes(superSecret), false);
  assert.ok(auditLines.some((l) => l.includes("steam_api_key: [密钥已更新")));
  assert.ok(auditLines.some((l) => l.includes("image_api_key: [密钥已清空]")));

  // Leaving a literal mask string must be ignored as non-change
  const maskOnlyDiff = computeConfigDiff(
    stripped.config,
    { ...stripped.config, steam_api_key: SECRET_MASK },
    {},
    secretKeys,
  );
  assert.equal(maskOnlyDiff.length, 0);
});

test("WEB-03: parseListText and formatListText preserve multi-item editing cleanly", () => {
  assert.deepEqual(parseListText("10086, 20480，30999\n40000"), ["10086", "20480", "30999", "40000"]);
  assert.deepEqual(parseListText("10086, "), ["10086"]);
  assert.equal(formatListText(["10086", "20480"]), "10086, 20480");
  assert.equal(formatListText([]), "");
});

test("WEB-11: resolveStaticUrl prepends reverse-proxy subpath prefix from apiBase", () => {
  assert.equal(
    resolveStaticUrl("/static/dynamics/dynamics_world/cabin3d/index.html", "/", "/astrbot/api/dynamics"),
    "/astrbot/static/dynamics/dynamics_world/cabin3d/index.html",
  );
  assert.equal(
    resolveStaticUrl("plugin-page://astrbot_plugin_dynamics_world/azgaar", "/", "/astrbot/api/dynamics"),
    "/astrbot/static/dynamics/dynamics_world/azgaar/index.html",
  );
  // Standalone root base remains unchanged
  assert.equal(
    resolveStaticUrl("/static/dynamics/dynamics_world/cabin3d/index.html", "/", "/api/dynamics"),
    "/static/dynamics/dynamics_world/cabin3d/index.html",
  );
});

test("VIS-03: resolveImageModelForProvider switches builtin defaults while preserving custom models", () => {
  assert.equal(resolveImageModelForProvider("xai", "gemini-2.5-flash-image-preview"), "grok-imagine-image");
  assert.equal(resolveImageModelForProvider("dashscope", "gemini-2.5-flash-image-preview"), "wan2.7-image-pro");
  assert.equal(resolveImageModelForProvider("openai", ""), "gpt-image-1");
  assert.equal(resolveImageModelForProvider("google", "grok-imagine-image"), "gemini-2.5-flash-image-preview");
  assert.equal(resolveImageModelForProvider("dashscope", "qwen-image-2.0"), "qwen-image-2.0");
});

test("WEB-06: LivePreviewPane reads real config_schema.json keys for Core, World, and Steam", () => {
  const testDir = path.dirname(fileURLToPath(import.meta.url));
  const repoRoot = path.resolve(testDir, "../..");
  const readSchemaKeys = (relPath: string): Set<string> => {
    const raw = fs.readFileSync(path.join(repoRoot, relPath), "utf-8").replace(/^\uFEFF/, "");
    const parsed = JSON.parse(raw) as { groups: Array<{ items: Array<{ key: string }> }> };
    return new Set(parsed.groups.flatMap((g) => g.items.map((i) => i.key)));
  };

  const livePaneSrc = fs.readFileSync(
    path.join(repoRoot, "web/src/views/console/LivePreviewPane.vue"),
    "utf-8",
  );
  const coreKeys = readSchemaKeys("packages/chat_dynamics/config_schema.json");
  const worldKeys = readSchemaKeys("packages/dynamics_world/config_schema.json");
  const steamKeys = readSchemaKeys("packages/steam_monitor/config_schema.json");

  for (const k of ["debounce_seconds", "presence_knob", "shadow_mode", "inter_burst_interval", "max_concurrent_agents"]) {
    assert.ok(coreKeys.has(k), `Core schema missing ${k}`);
    assert.ok(livePaneSrc.includes(`"${k}"`), `LivePreviewPane missing Core key ${k}`);
  }
  for (const k of ["quiet_hours", "enable_idle_reading", "horizons_daily_read_limit", "worldbook_max_chars"]) {
    assert.ok(worldKeys.has(k), `World schema missing ${k}`);
    assert.ok(livePaneSrc.includes(`"${k}"`), `LivePreviewPane missing World key ${k}`);
  }
  for (const k of [
    "enabled",
    "poll_interval_seconds",
    "exit_debounce_seconds",
    "enable_game_start_notify",
    "enable_game_end_notify",
    "enable_achievement_poll",
    "enable_context_injection",
  ]) {
    assert.ok(steamKeys.has(k), `Steam schema missing ${k}`);
    assert.ok(livePaneSrc.includes(`"${k}"`), `LivePreviewPane missing Steam key ${k}`);
  }
});

test("R2-WEB-03: assertApiPayloadOk rejects AstrBot HTTP 200 error envelopes and Direct Fetch invokes it", () => {
  assert.throws(
    () => assertApiPayloadOk({ status: "error", message: "未找到该路由", data: {} }),
    /未找到该路由/,
  );
  assert.throws(
    () => assertApiPayloadOk({ ok: false, error: "permission denied" }),
    /permission denied/,
  );
  assert.doesNotThrow(() => assertApiPayloadOk({ ok: true, data: { items: [] } }));
  assert.doesNotThrow(() => assertApiPayloadOk({ items: [], total: 0 }));
  assert.doesNotThrow(() => assertApiPayloadOk(null));

  const testDir = path.dirname(fileURLToPath(import.meta.url));
  const clientSrc = fs.readFileSync(path.resolve(testDir, "../src/api/client.ts"), "utf-8");
  const matches = clientSrc.match(/assertApiPayloadOk\(/g) ?? [];
  assert.ok(matches.length >= 2, "client.ts must call assertApiPayloadOk in both Bridge and Direct Fetch paths");
});

test("R2-WEB-15: isSecretKey covers _cookie keys and stripConfigMetaKeys removes _diff_version", () => {
  assert.equal(isSecretKey("bilibili_shared_cookie"), true);
  assert.equal(isSecretKey("bilibili_shared_cookie__clear"), true);
  assert.equal(isSecretKey("steam_api_key"), true);
  assert.equal(isSecretKey("webhook_token"), true);
  assert.equal(isSecretKey("presence_knob"), false);

  const stripped = stripConfigMetaKeys({
    _diff_version: 2,
    secret_keys: ["bilibili_shared_cookie"],
    bilibili_shared_cookie: SECRET_MASK,
    bilibili_shared_cookie_set: true,
    bilibili_shared_cookie_masked: "SESS***99",
    enable_idle_reading: true,
  });
  assert.equal("_diff_version" in stripped.config, false);
  assert.equal("secret_keys" in stripped.config, false);
  assert.equal("bilibili_shared_cookie_masked" in stripped.config, false);
  assert.equal(stripped.config.bilibili_shared_cookie, "");
  assert.equal(stripped.secretSetFlags.bilibili_shared_cookie, true);
  assert.equal(stripped.secretMaskedMap.bilibili_shared_cookie, "SESS***99");
  assert.equal(stripped.config.enable_idle_reading, true);
});

test("R2-WEB-10: mock-image default aligns with backend, recognizes legacy mock-v1, and clears default on global fallback", () => {
  assert.equal(getImageProviderPreset("mock")?.defaultModel, "mock-image");
  assert.equal(isBuiltinDefaultImageModel("mock-image"), true);
  assert.equal(isBuiltinDefaultImageModel("mock-v1"), true);
  assert.equal(isBuiltinDefaultImageModel("my-custom-finetune"), false);

  // Switching away from mock-image / mock-v1 updates to target provider default
  assert.equal(resolveImageModelForProvider("xai", "mock-image"), "grok-imagine-image");
  assert.equal(resolveImageModelForProvider("google", "mock-v1"), "gemini-2.5-flash-image-preview");
  assert.equal(resolveImageModelForProvider("mock", "grok-imagine-image"), "mock-image");

  // Returning to "" (follow global config) clears builtin default model but keeps custom overrides
  assert.equal(resolveImageModelForProvider("", "gemini-2.5-flash-image-preview"), "");
  assert.equal(resolveImageModelForProvider("", "mock-image"), "");
  assert.equal(resolveImageModelForProvider("", "my-custom-finetune"), "my-custom-finetune");
});

test("R2-WEB-01/02/08/09/12/17: source-level regression guards across critical views", () => {
  const testDir = path.dirname(fileURLToPath(import.meta.url));
  const readWeb = (rel: string) => fs.readFileSync(path.resolve(testDir, "../src", rel), "utf-8");

  const livePane = readWeb("views/console/LivePreviewPane.vue");
  assert.ok(!livePane.includes("/overview"), "LivePreviewPane must not call non-existent /memory/overview");
  assert.ok(livePane.includes("/stats"), "LivePreviewPane must fetch UMOs from /memory/stats");

  const loreTab = readWeb("views/world/WorldLoreSceneTab.vue");
  assert.ok(loreTab.includes("editingCardOriginal"), "WorldLoreSceneTab must preserve original V2 character card fields");
  assert.ok(loreTab.includes("downloadTextFile("), "WorldLoreSceneTab must export character card via downloadTextFile");
  assert.ok(!loreTab.includes("navigator.clipboard"), "WorldLoreSceneTab must not rely on silent navigator.clipboard");

  const coreCfg = readWeb("views/core/CoreConfigTab.vue");
  assert.ok(coreCfg.includes("registerDirtyGuard("), "CoreConfigTab must register dirty guard");
  assert.ok(coreCfg.includes("stripConfigMetaKeys("), "CoreConfigTab must strip meta keys");

  const relPanel = readWeb("views/memory/MemoryRelationsPanel.vue");
  assert.match(relPanel, /function openEditDrawer[\s\S]*?edgeUmoLocked\.value\s*=\s*true/);

  const graphView = readWeb("views/memory/SocialRelationGraph.vue");
  assert.match(graphView, /onBeforeUnmount[\s\S]*?spacingFitTimer/);
});

test("R3-WEB-03: resolveClampedPageOffset steps back to the previous valid page when the tail page empties", () => {
  // 55 items -> deleted last 5 on page 2 (offset=50, total=50) -> clamp back to page 1 (offset=0) and reload
  assert.deepEqual(resolveClampedPageOffset(50, 0, 50, 50), { nextOffset: 0, shouldReload: true });
  // 3 pages -> emptied page 3 (offset=100, total=75) -> clamp to page 2 (offset=50) and reload
  assert.deepEqual(resolveClampedPageOffset(100, 0, 75, 50), { nextOffset: 50, shouldReload: true });
  // All items deleted (offset=50, total=0) -> reset offset to 0 without extra reload
  assert.deepEqual(resolveClampedPageOffset(50, 0, 0, 50), { nextOffset: 0, shouldReload: false });
  // Normal non-empty last page (offset=50, items=10, total=60) -> unchanged
  assert.deepEqual(resolveClampedPageOffset(50, 10, 60, 50), { nextOffset: 50, shouldReload: false });
  // Normal empty first page -> unchanged
  assert.deepEqual(resolveClampedPageOffset(0, 0, 0, 50), { nextOffset: 0, shouldReload: false });
});

test("R3-WEB-01/02/03: worldbook entry preservation, explicit status='all' filters, and pagination guards", () => {
  const testDir = path.dirname(fileURLToPath(import.meta.url));
  const readWeb = (rel: string) => fs.readFileSync(path.resolve(testDir, "../src", rel), "utf-8");

  // R3-WEB-01: WorldLoreSceneTab preserves original WorldEntry advanced fields (behavior/scenarios/selective/etc.)
  const loreTab = readWeb("views/world/WorldLoreSceneTab.vue");
  assert.ok(loreTab.includes("editingEntryOriginal"), "WorldLoreSceneTab must snapshot original WorldEntry");
  assert.match(loreTab, /\.\.\.\(editingEntryOriginal\.value \?\? \{\}\)/);

  // R3-WEB-02: All 6 '全部状态' dropdowns send explicit value="all" rather than ""
  const statusFilteredViews = [
    "views/world/WorldHorizonsTab.vue",
    "views/memory/MemoryRecordsTab.vue",
    "views/memory/MemoryLearningTab.vue",
    "views/memory/MemoryChronicleTab.vue",
  ];
  for (const rel of statusFilteredViews) {
    const src = readWeb(rel);
    assert.ok(!src.includes('<option value="">全部状态</option>'), `${rel} must not use empty string for 全部状态`);
    assert.ok(src.includes('<option value="all">全部状态</option>'), `${rel} must use explicit value="all" for 全部状态`);
  }

  // R3-WEB-03: All paginated views clamp out-of-range offsets and keep pagination bar visible when offset > 0
  const paginatedViews: Array<[string, RegExp]> = [
    ["views/world/WorldHorizonsTab.vue", /candidatesTotal > CAND_PAGE_SIZE \|\| candidatesOffset > 0/],
    ["views/world/WorldLifeTab.vue", /eventsTotal > EVENT_PAGE_SIZE \|\| eventsOffset > 0/],
    ["views/memory/MemoryRecordsTab.vue", /memoriesTotal > PAGE_SIZE \|\| memoriesOffset > 0/],
    ["views/memory/MemoryRecordsTab.vue", /evidenceTotal > PAGE_SIZE \|\| evidenceOffset > 0/],
    ["views/memory/MemoryLearningTab.vue", /reviewsTotal > PAGE_SIZE \|\| reviewsOffset > 0/],
    ["views/memory/MemoryLearningTab.vue", /traitsTotal > PAGE_SIZE \|\| traitsOffset > 0/],
    ["views/memory/MemoryLearningTab.vue", /membersTotal > PAGE_SIZE \|\| membersOffset > 0/],
    ["views/memory/MemoryRelationsPanel.vue", /total > PAGE_SIZE \|\| offset > 0/],
    ["views/SteamView.vue", /sessionsTotal > SESSION_LIMIT \|\| sessionOffset > 0/],
  ];
  for (const [rel, barRe] of paginatedViews) {
    const src = readWeb(rel);
    assert.ok(src.includes("resolveClampedPageOffset("), `${rel} must clamp out-of-range pagination offsets`);
    assert.match(src, barRe, `${rel} must keep pagination bar visible when offset > 0`);
  }
});

test("R4-WEB-01..26: P0 sandbox, toast z-index, palette gating, dirty guards, and front/back contract fixes", () => {
  const testDir = path.dirname(fileURLToPath(import.meta.url));
  const readWeb = (rel: string) => fs.readFileSync(path.resolve(testDir, "../src", rel), "utf-8");

  // WEB-1 (P0): untrusted 3rd-party iframe tabs must not expose unsandboxed same-origin target="_blank" link
  const iframeSrc = readWeb("components/IframeTabMounter.vue");
  assert.match(iframeSrc, /v-if="trustedSameOrigin && safeUrl && !hostPluginPageTarget"/);

  // WEB-19 (P1): toast-stack z-index must stay above overlay/palette/confirm backdrops (140/210/220)
  const themeCss = readWeb("styles/theme.css");
  const toastZ = /\.toast-stack\s*\{[\s\S]*?z-index:\s*(\d+)/.exec(themeCss);
  assert.ok(toastZ && Number(toastZ[1]) > 220, ".toast-stack z-index must exceed .confirm-backdrop (220)");

  // WEB-20 & WEB-23: App.vue gates world/core palette commands and bumps viewRefreshKey on refresh/mock toggle
  const appSrc = readWeb("App.vue");
  assert.ok(appSrc.includes('officialTabs.value.some((t) => t.tab_id === "world")'));
  assert.ok(appSrc.includes("viewRefreshKey"));
  const dynSrc = readWeb("composables/useDynamics.ts");
  assert.ok(dynSrc.includes("confirmDiscardDirty("), "toggleMockMode must check confirmDiscardDirty");
  assert.ok(dynSrc.includes("viewRefreshKey"), "useDynamics must expose viewRefreshKey");

  // WEB-24: CommandPalette ignores IME composition and scrolls active option into view
  const paletteSrc = readWeb("components/CommandPalette.vue");
  assert.ok(paletteSrc.includes("e.isComposing"), "CommandPalette must guard IME composition");
  assert.ok(paletteSrc.includes("scrollIntoView"), "CommandPalette must scroll active item into view");

  // WEB-15: SchemaTabRenderer resets reactive maps when tab_id changes
  const schemaTab = readWeb("components/SchemaTabRenderer.vue");
  assert.ok(schemaTab.includes("resetTabState()"), "SchemaTabRenderer must reset state on tab switch");

  // WEB-2, WEB-3, WEB-4: Core views read created_at/confidence, send clear_keys, format circuit objects
  const decTab = readWeb("views/core/CoreDecisionsGraphTab.vue");
  assert.ok(decTab.includes("d.created_at ?? d.timestamp"));
  assert.ok(decTab.includes("d.join_probability ?? d.confidence"));
  const sessTab = readWeb("views/core/CoreSessionsTab.vue");
  assert.ok(sessTab.includes("clear_keys"), "CoreSessionsTab must send clear_keys for reverted override fields");
  assert.ok(sessTab.includes("formatOpenCircuit("), "CoreSessionsTab must format open_slot_circuits objects");

  // WEB-5, WEB-6, WEB-8, WEB-17: World contract alignments
  const loreTab = readWeb("views/world/WorldLoreSceneTab.vue");
  assert.ok(!loreTab.includes('value="coastal"'), "WorldLoreSceneTab must not send invalid climate 'coastal'");
  assert.ok(loreTab.includes('value="warm"') && loreTab.includes('value="dry"'));
  assert.ok(loreTab.includes("ev.data ?? ev.payload"), "WorldLoreSceneTab must render ev.data for live stream");
  const heroSrc = readWeb("views/world/WorldStageHero.vue");
  assert.ok(heroSrc.includes(".current?.label"), "WorldStageHero must read nested weather.current");
  const horizonsTab = readWeb("views/world/WorldHorizonsTab.vue");
  assert.ok(horizonsTab.includes("cfg.urls ="), "WorldHorizonsTab must write cfg.urls for clippings");
  const lifeTab = readWeb("views/world/WorldLifeTab.vue");
  assert.ok(!lifeTab.includes('activity_code: "napping"'), "WorldLifeTab must not send invalid activity_code 'napping'");

  // WEB-10, WEB-11, WEB-12, WEB-13, WEB-14, WEB-18(a): Memory contract alignments
  const learningTab = readWeb("views/memory/MemoryLearningTab.vue");
  assert.ok(learningTab.includes('impression:'), "MemoryLearningTab must include impression label");
  assert.ok(learningTab.includes('"guidance": ""'), "MemoryLearningTab must prefill guidance for expression_style");
  const relPanel = readWeb("views/memory/MemoryRelationsPanel.vue");
  assert.ok(relPanel.includes("directed_hits") && relPanel.includes("reply_hits") && relPanel.includes("at_hits"));
  const chronTab = readWeb("views/memory/MemoryChronicleTab.vue");
  assert.match(chronTab, /setPrivacyHidden[\s\S]*?loadVolumes\(\)/);
  const fbPanel = readWeb("views/memory/MemoryFeedbackPanel.vue");
  assert.ok(
    !fbPanel.includes("item.human_rewrite || item.suggested_rewrite"),
    "MemoryFeedbackPanel must not silently prefill AI suggested_rewrite into human_rewrite",
  );
  const graphSrc = readWeb("views/memory/SocialRelationGraph.vue");
  assert.match(graphSrc, /\/relations\/avatars[\s\S]*?umo:/);

  // WEB-16, WEB-18(b), WEB-21, WEB-22, WEB-25: ConfigConsole, Visual, Steam, subtab dirty guards
  const consoleSrc = readWeb("views/ConfigConsoleView.vue");
  assert.ok(!consoleSrc.includes("if (nextModel && nextModel !== activeState.value.draft.image_model)"));
  const gallerySrc = readWeb("views/visual/VisualGalleryTab.vue");
  assert.ok(!gallerySrc.includes("{ threshold: 20 }"), "VisualGalleryTab must not hardcode threshold: 20");
  const studioSrc = readWeb("views/visual/VisualStudioTab.vue");
  assert.ok(studioSrc.includes("delete jobPreviews[jobId]"), "VisualStudioTab must invalidate preview cache on retry");
  const steamSrc = readWeb("views/SteamView.vue");
  assert.ok(steamSrc.includes("if (res?.error)"), "SteamView must check res.error on pollNow");

  for (const rel of [
    "views/CoreOverviewView.vue",
    "views/MemoryView.vue",
    "views/WorldView.vue",
    "views/VisualView.vue",
    "views/SteamView.vue",
  ]) {
    assert.ok(readWeb(rel).includes("confirmDiscardDirty("), `${rel} must guard subtab switch with confirmDiscardDirty`);
  }
  assert.ok(
    readWeb("views/visual/VisualGovernanceTab.vue").includes("registerDirtyGuard("),
    "VisualGovernanceTab must register dirty guard for SafetyLockBar",
  );
});

test("V2-PART1-01: official schema tab (game_wiki) classifies under officialTabs instead of extensionTabs", () => {
  const { officialTabs, extensionTabs } = partitionSidebarTabs(
    MOCK_CAPABILITIES.tabs,
    MOCK_CAPABILITIES.plugins,
  );
  assert.ok(
    officialTabs.some((t) => t.tab_id === "game_wiki" && t.kind === "schema"),
    "game_wiki schema tab with official=true must appear in officialTabs",
  );
  assert.ok(
    !extensionTabs.some((t) => t.tab_id === "game_wiki"),
    "game_wiki must not appear in extensionTabs",
  );
  assert.ok(
    extensionTabs.some((t) => t.tab_id === "sample_ext"),
    "3rd-party schema tab with official=false must remain in extensionTabs",
  );
  assert.equal(
    isOfficialPluginTab(
      {
        tab_id: "fallback_official",
        plugin_id: "unknown_plugin",
        title: "Fallback",
        kind: "official",
        icon: "layers",
        order: 99,
        api_prefix: "/api/dynamics/x",
        schema: null,
        iframe_url: "",
        static_mounts: {},
      },
      [],
    ),
    true,
  );
});

test("V2-PART1-02: game_wiki Config Console, LivePreviewPane keys, and CommandsDirectoryCard catalog coverage", () => {
  const testDir = path.dirname(fileURLToPath(import.meta.url));
  const repoRoot = path.resolve(testDir, "../..");
  const readWeb = (rel: string) => fs.readFileSync(path.resolve(testDir, "../src", rel), "utf-8");

  const consoleSrc = readWeb("views/ConfigConsoleView.vue");
  assert.ok(consoleSrc.includes('id: "game_wiki"'), "ConfigConsoleView must register game_wiki in PLUGIN_SPECS");
  assert.ok(consoleSrc.includes('pluginId: "game_wiki"'));

  const wikiSchemaRaw = fs
    .readFileSync(path.join(repoRoot, "packages/game_wiki/config_schema.json"), "utf-8")
    .replace(/^\uFEFF/, "");
  const wikiSchema = JSON.parse(wikiSchemaRaw) as { groups: Array<{ items: Array<{ key: string }> }> };
  const wikiKeys = new Set(wikiSchema.groups.flatMap((g) => g.items.map((i) => i.key)));
  const livePaneSrc = readWeb("views/console/LivePreviewPane.vue");
  for (const k of [
    "default_max_chars",
    "page_cache_ttl_hours",
    "search_cache_ttl_hours",
    "codex_cache_ttl_hours",
    "enable_english_fallback",
    "enable_esports_liquipedia",
    "proxy_url",
    "custom_wikis_json",
  ]) {
    assert.ok(wikiKeys.has(k), `game_wiki config_schema.json missing ${k}`);
    assert.ok(livePaneSrc.includes(`"${k}"`), `LivePreviewPane missing game_wiki key ${k}`);
  }

  const cmdCardSrc = readWeb("components/CommandsDirectoryCard.vue");
  for (const token of [
    "game_wiki:",
    "/wiki",
    "wiki_list_sources",
    "wiki_search",
    "wiki_get_page",
    "inspect_recent_images",
    "steam_search_games",
    "steam_get_game_details",
    "steam_get_game_news",
    "steam_get_player_library",
    "steam_find_common_games",
  ]) {
    assert.ok(cmdCardSrc.includes(token), `CommandsDirectoryCard missing ${token}`);
  }
});

test("V2-PART1-03: decision snapshot counterfactual payload, labeling specs, and mock endpoints", () => {
  const labelValues = DECISION_LABEL_SPECS.map((s) => s.value);
  assert.deepEqual(labelValues, [
    "should_have_replied",
    "wrong_target",
    "should_not_reply",
    "good_reply",
    "good_silence",
  ]);
  assert.match(formatDecisionAction("ambient_self_skip").text, /\[SKIP\]/);
  assert.equal(formatPluginBlocksSummary({ steam_playing: { active_count: 1 } }).length, 1);

  const snap: DecisionSnapshot = {
    decision_id: 501,
    umo: "qq:group:10086",
    trigger_text: "我说的是二代，一代是小林玩的",
    reply_to_sender_id: "bot",
    reply_to_text: "你上次不是在玩杀戮尖塔一吗？",
    explicit_reply_to_bot: true,
    explicit_mention: false,
    vibe_mode: "fast_banter",
    action: "reply",
  };
  const cf = createDefaultCounterfactual(snap);
  assert.equal(countActiveOverrides(cf), 0);

  cf.enableReplyToSender = true;
  cf.replyToSenderId = "other_member_999";
  cf.enableExplicitReplyToBot = true;
  cf.explicitReplyToBot = false;
  assert.equal(countActiveOverrides(cf), 2);

  const payload = buildSnapshotReplayPayload({
    snapshot: snap,
    counterfactual: cf,
    sampleReply: "好呀",
  });
  assert.equal(payload.decision_id, 501);
  assert.equal(payload.override_reply_to_sender_id, "other_member_999");
  assert.equal(payload.override_explicit_reply_to_bot, false);
  assert.equal("override_explicit_mention" in payload, false);
  assert.equal("override_vibe_mode" in payload, false);

  // Verify mock endpoints for game_wiki & decision snapshots
  const wikiCfg = handleMockRequest("GET", "/api/dynamics/wiki/config") as Record<string, unknown>;
  assert.equal(wikiCfg.ok, true);
  assert.ok(Array.isArray(wikiCfg.groups));

  const snaps = handleMockRequest("GET", "/api/dynamics/core/decision-snapshots") as {
    items: Array<{ decision_id: number }>;
    allowed_labels: string[];
  };
  assert.ok(snaps.items.length >= 3);
  assert.equal(snaps.allowed_labels.length, 5);

  const labeled = handleMockRequest("POST", "/api/dynamics/core/decision-snapshots/label", {
    decision_id: 503,
    label: "should_have_replied",
    label_note: "冷场时应当接话",
  }) as { ok: boolean; snapshot: { label: string; label_note: string } };
  assert.equal(labeled.ok, true);
  assert.equal(labeled.snapshot.label, "should_have_replied");
  assert.equal(labeled.snapshot.label_note, "冷场时应当接话");

  const replayed = handleMockRequest("POST", "/api/dynamics/core/replay", payload) as {
    changed: boolean;
    counterfactual_overrides: Record<string, unknown>;
  };
  assert.equal(replayed.changed, true);
  assert.equal(replayed.counterfactual_overrides.override_reply_to_sender_id, "other_member_999");
});


test("生活设置保留成长限制，生活行动不挤占成长额度", async () => {
  const {lifePatch, lifeStatus} = await import("../src/views/autonomy/life.ts");
  const {actionWindow, displayStage} = await import("../src/views/autonomy/format.ts");
  const base = {enabled:false, share:false, limited:false, gap:90, limit:6};
  const on = {...base, enabled:true};
  assert.deepEqual(lifePatch(base, on, false), {autonomy_life_enabled:true});
  assert.deepEqual(lifePatch(base, on, true), {
    autonomy_life_enabled:true, autonomy_growth_writes_only:false, autonomy_growth_life_writes_only:true,
  });
  assert.deepEqual(lifePatch(on, {...on,share:true}, false), {autonomy_life_sharing_enabled:true});
  assert.deepEqual(lifePatch(on, base, true), {autonomy_life_enabled:false});
  for (const bad of [{gap:14},{gap:1441},{limit:-1},{limit:21},{limit:1.5}]) {
    assert.throws(() => lifePatch(on, {...on, ...bad}, false));
  }
  assert.equal(lifeStatus({blocked:"growth_only",available:[],recent:[]},on,"live"),"当前仅允许成长写入");
  assert.equal(lifeStatus({available:["life_story"],recent:[]},on,"shadow"),"仅预演");
  assert.equal(displayStage("life_story"),"推进手稿");
  const rows = ["act","life","grow"].map((action,i)=>({cycle_id:String(i), action, mode:"live",created_at:100+i}));
  assert.equal(actionWindow(rows,"live",3,130).consumed,2);
});
