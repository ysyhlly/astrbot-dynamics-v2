import test from "node:test";
import assert from "node:assert/strict";
import {
  computeConfigDiff,
  isSameOriginUrl,
  parsePluginPageDescriptor,
  resolveStaticUrl,
  toBridgeEndpoint,
  toPlainCloneable,
  unwrapWorld,
} from "../src/api/urls.ts";
import { buildProviderGroups, detectProviderPool } from "../src/composables/providerMatch.ts";
import { getImageProviderPreset, imageFieldPlaceholder, normalizeImageProvider } from "../src/composables/visualProtocols.ts";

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
