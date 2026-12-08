<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref, watch } from "vue";
import { apiGet, apiPost, unwrapWorld } from "@/api/client";
import { isMaskedPlaceholder } from "@/api/urls";
import { pushToast, useDynamics } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import {
  computeConfigDiff,
  confirmDiscardDirty,
  downloadTextFile,
  formatListText,
  isSecretKey,
  logAudit,
  parseListText,
  registerDirtyGuard,
  stripConfigMetaKeys,
  unregisterDirtyGuard,
} from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import BaseModal from "@/components/BaseModal.vue";
import SafetyLockBar from "@/components/SafetyLockBar.vue";
import ProviderSelectInput from "@/components/ProviderSelectInput.vue";
import LivePreviewPane from "@/views/console/LivePreviewPane.vue";
import { detectProviderPool, loadProviders, type ProviderPool } from "@/composables/useProviders";
import { imageFieldPlaceholder, resolveImageModelForProvider } from "@/composables/visualProtocols";

interface SchemaItem {
  key: string;
  type: string;
  default?: unknown;
  label: string;
  hint?: string;
  description?: string;
  tier?: "basic" | "advanced";
  min?: number;
  max?: number;
  step?: number;
  options?: string[];
  labels?: string[] | Record<string, string>;
  secret?: boolean;
  planned?: boolean;
}

interface SchemaGroup {
  id: string;
  title: string;
  description?: string;
  icon?: string;
  items: SchemaItem[];
}

type ConsolePluginId = "core" | "memory" | "world" | "visual" | "steam" | "game_wiki";

interface PluginConsoleSpec {
  id: ConsolePluginId;
  pluginId: string;
  title: string;
  eyebrow: string;
  icon: string;
  apiPrefix: string;
  optional?: boolean;
  resetEndpointSuffix?: string;
  resetPayload: (groupId?: string) => Record<string, unknown>;
}

const PLUGIN_SPECS: PluginConsoleSpec[] = [
  {
    id: "core",
    pluginId: "chat_dynamics",
    title: "对话调度核心",
    eyebrow: "CHAT DYNAMICS",
    icon: "activity",
    apiPrefix: "/api/dynamics/core",
    resetEndpointSuffix: "/config/reset",
    resetPayload: (groupId) => (groupId ? { group_id: groupId } : { include_profiles: false }),
  },
  {
    id: "memory",
    pluginId: "dynamics_memory",
    title: "记忆学习与群史",
    eyebrow: "MEMORY & CHRONICLE",
    icon: "brain",
    apiPrefix: "/api/dynamics/memory",
    optional: true,
    resetPayload: (groupId) => (groupId ? { reset: true, group_id: groupId } : { reset: true }),
  },
  {
    id: "world",
    pluginId: "dynamics_world",
    title: "世界书与视野",
    eyebrow: "WORLD & HORIZONS",
    icon: "globe",
    apiPrefix: "/api/dynamics/world",
    optional: true,
    resetPayload: (groupId) => (groupId ? { action: "reset", group_id: groupId } : { action: "reset" }),
  },
  {
    id: "visual",
    pluginId: "visual_media",
    title: "视觉工坊与表情",
    eyebrow: "VISUAL MEDIA",
    icon: "image",
    apiPrefix: "/api/dynamics/visual",
    optional: true,
    resetPayload: (groupId) => (groupId ? { reset: true, group_id: groupId } : { reset: true }),
  },
  {
    id: "steam",
    pluginId: "steam_monitor",
    title: "Steam 状态监控",
    eyebrow: "STEAM MONITOR",
    icon: "gamepad",
    apiPrefix: "/api/dynamics/steam",
    optional: true,
    resetPayload: (groupId) => (groupId ? { reset: true, group_id: groupId } : { reset: true }),
  },
  {
    id: "game_wiki",
    pluginId: "game_wiki",
    title: "游戏百科 Wiki",
    eyebrow: "GAME WIKI",
    icon: "book",
    apiPrefix: "/api/dynamics/wiki",
    optional: true,
    resetEndpointSuffix: "/config/reset",
    resetPayload: (groupId) => (groupId ? { group_id: groupId } : {}),
  },
];

const { officialTabs, plugins: installedPlugins } = useDynamics();

function resolveSpecApiPrefix(spec: PluginConsoleSpec): string {
  const tab = officialTabs.value.find((t) => t.tab_id === spec.id || t.plugin_id === spec.pluginId);
  if (tab?.api_prefix) return tab.api_prefix.replace(/\/+$/, "");
  const pl = installedPlugins.value.find((p) => p.plugin_id === spec.pluginId);
  if (pl?.api_prefix) return pl.api_prefix.replace(/\/+$/, "");
  return spec.apiPrefix;
}

const visiblePluginSpecs = computed(() =>
  PLUGIN_SPECS.filter((p) => {
    if (!p.optional) return true;
    return (
      officialTabs.value.some((t) => t.tab_id === p.id) ||
      installedPlugins.value.some((pl) => pl.plugin_id === p.pluginId || pl.plugin_id === p.id) ||
      states[p.id]?.totalKeys > 0
    );
  }),
);

interface PluginConfigState {
  loaded: boolean;
  loading: boolean;
  groups: SchemaGroup[];
  baseline: Record<string, unknown>;
  draft: Record<string, unknown>;
  defaults: Record<string, unknown>;
  modifiedKeys: string[];
  totalKeys: number;
  secretSetFlags: Record<string, boolean>;
  secretMaskedMap: Record<string, string>;
}

const states = reactive<Record<string, PluginConfigState>>({});
for (const p of PLUGIN_SPECS) {
  states[p.id] = {
    loaded: false,
    loading: false,
    groups: [],
    baseline: {},
    draft: {},
    defaults: {},
    modifiedKeys: [],
    totalKeys: 0,
    secretSetFlags: {},
    secretMaskedMap: {},
  };
}

const listBuffers = reactive<Record<string, string>>({});
const jsonBuffers = reactive<Record<string, string>>({});
const jsonErrors = reactive<Record<string, string>>({});
const CONSOLE_DIRTY_GUARD_ID = "config-console";

const activePluginId = ref<ConsolePluginId>("core");
const activeGroupId = ref<string>("__all__");
const searchQuery = ref("");
const filterMode = ref<"basic" | "all" | "modified">("basic");
const showPlanned = ref(false);
const unlocked = ref(false);
const saving = ref(false);

const importModalOpen = ref(false);
const importJsonText = ref("");
const importing = ref(false);

const activeSpec = computed(() => PLUGIN_SPECS.find((p) => p.id === activePluginId.value) ?? PLUGIN_SPECS[0]);
const activeState = computed(() => states[activePluginId.value]);

const allItemsMap = computed(() => {
  const map: Record<string, SchemaItem> = {};
  for (const g of activeState.value.groups) {
    for (const item of g.items) map[item.key] = item;
  }
  return map;
});

const labelMap = computed(() => {
  const out: Record<string, string> = {};
  for (const [k, item] of Object.entries(allItemsMap.value)) {
    out[k] = item.label || k;
  }
  return out;
});

const secretKeySet = computed(() => {
  const set = new Set<string>();
  for (const [k, item] of Object.entries(allItemsMap.value)) {
    if (item.secret || isSecretKey(k)) set.add(k);
  }
  for (const k of Object.keys(activeState.value.secretSetFlags)) set.add(k);
  for (const k of Object.keys(activeState.value.secretMaskedMap)) set.add(k);
  return set;
});

const diffs = computed(() =>
  computeConfigDiff(
    activeState.value.baseline,
    activeState.value.draft,
    labelMap.value,
    secretKeySet.value,
  ),
);

const invalidJsonCount = computed(() => {
  const prefix = `${activePluginId.value}:`;
  return Object.entries(jsonErrors).filter(([k, v]) => k.startsWith(prefix) && Boolean(v)).length;
});

const plannedCount = computed(() =>
  activeState.value.groups.reduce(
    (acc, g) => acc + g.items.filter((item) => Boolean(item.planned)).length,
    0,
  ),
);

const totalSchemaCount = computed(() =>
  PLUGIN_SPECS.reduce((acc, p) => acc + (states[p.id]?.totalKeys || 0), 0),
);

const totalModifiedCount = computed(() =>
  PLUGIN_SPECS.reduce((acc, p) => acc + (states[p.id]?.modifiedKeys.length || 0), 0),
);

function cloneObj<T>(v: T): T {
  return JSON.parse(JSON.stringify(v ?? {})) as T;
}

function normalizeGroupsFromResponse(data: Record<string, unknown>): {
  groups: SchemaGroup[];
  config: Record<string, unknown>;
  defaults: Record<string, unknown>;
  modifiedKeys: string[];
  totalKeys: number;
  secretSetFlags: Record<string, boolean>;
  secretMaskedMap: Record<string, string>;
} {
  const rawCfg =
    data.config && typeof data.config === "object"
      ? (data.config as Record<string, unknown>)
      : data.values && typeof data.values === "object"
        ? (data.values as Record<string, unknown>)
        : data;

  let groups: SchemaGroup[] = [];
  const detectedSecrets = new Set<string>();
  if (Array.isArray(data.groups) && data.groups.length) {
    groups = (data.groups as SchemaGroup[]).map((g) => ({
      ...g,
      items: Array.isArray(g.items)
        ? g.items.map((item) => ({
            ...item,
            hint: item.hint || item.description,
          }))
        : [],
    }));
    for (const g of groups) {
      for (const item of g.items) {
        if (item?.secret) detectedSecrets.add(item.key);
      }
    }
  } else if (data.schema && typeof data.schema === "object") {
    const schemaEntries = Object.entries(data.schema as Record<string, Record<string, unknown>>);
    groups = [
      {
        id: "general",
        title: "核心参数",
        description: "模块运行时基础配置",
        items: schemaEntries.map(([key, meta]) => {
          const isSec = Boolean(meta.secret) || isSecretKey(key);
          if (isSec) detectedSecrets.add(key);
          return {
            key,
            type: String(meta.type || typeof rawCfg[key] || "string"),
            default: meta.default,
            label: String(meta.description || meta.label || key),
            hint: meta.hint ? String(meta.hint) : undefined,
            tier: "basic",
            options: Array.isArray(meta.options) ? (meta.options as string[]) : undefined,
            labels: Array.isArray(meta.labels) ? (meta.labels as string[]) : undefined,
            secret: isSec,
            planned: Boolean(meta.planned),
          };
        }),
      },
    ];
  }

  const stripped = stripConfigMetaKeys(rawCfg, detectedSecrets);
  const cleanCfg: Record<string, unknown> = { ...stripped.config };
  const secretSetFlags = stripped.secretSetFlags;
  const secretMaskedMap = stripped.secretMaskedMap;

  if (!groups.length) {
    groups = [
      {
        id: "general",
        title: "全部参数",
        items: Object.keys(cleanCfg).map((key) => ({
          key,
          type: Array.isArray(cleanCfg[key]) ? "list" : typeof cleanCfg[key],
          label: key,
          tier: "basic",
          secret: isSecretKey(key, detectedSecrets),
        })),
      },
    ];
  }

  for (const g of groups) {
    for (const item of g.items) {
      if (!(item.key in cleanCfg) && item.default !== undefined) {
        cleanCfg[item.key] = item.default;
      }
      if (item.secret || isSecretKey(item.key, detectedSecrets)) {
        cleanCfg[item.key] = "";
      }
    }
  }

  const defaults =
    data.defaults && typeof data.defaults === "object"
      ? (data.defaults as Record<string, unknown>)
      : {};
  const modifiedKeys = Array.isArray(data.modified_keys)
    ? (data.modified_keys as string[])
    : Object.keys(cleanCfg).filter(
        (k) => k in defaults && JSON.stringify(cleanCfg[k]) !== JSON.stringify(defaults[k]),
      );
  const totalKeys =
    typeof data.total_keys === "number"
      ? data.total_keys
      : groups.reduce((acc, g) => acc + g.items.length, 0);

  return { groups, config: cleanCfg, defaults, modifiedKeys, totalKeys, secretSetFlags, secretMaskedMap };
}

function clearEditBuffers() {
  for (const k of Object.keys(listBuffers)) delete listBuffers[k];
  for (const k of Object.keys(jsonBuffers)) delete jsonBuffers[k];
  for (const k of Object.keys(jsonErrors)) delete jsonErrors[k];
}

async function loadPluginConfig(pluginId: PluginConsoleSpec["id"]) {
  const spec = PLUGIN_SPECS.find((p) => p.id === pluginId);
  if (!spec) return;
  const st = states[pluginId];
  st.loading = true;
  try {
    const raw = await apiGet(`${resolveSpecApiPrefix(spec)}/config`);
    const unwrapped = unwrapWorld<Record<string, unknown>>(raw);
    const parsed = normalizeGroupsFromResponse(unwrapped);
    st.groups = parsed.groups;
    st.baseline = cloneObj(parsed.config);
    st.draft = cloneObj(parsed.config);
    st.defaults = cloneObj(parsed.defaults);
    st.modifiedKeys = parsed.modifiedKeys;
    st.totalKeys = parsed.totalKeys;
    st.secretSetFlags = parsed.secretSetFlags;
    st.secretMaskedMap = parsed.secretMaskedMap;
    st.loaded = true;
    if (pluginId === activePluginId.value) {
      clearEditBuffers();
    }
  } catch (err) {
    if (!spec.optional) {
      pushToast(`加载 ${spec.title} 配置失败：${err instanceof Error ? err.message : String(err)}`, "error");
    }
  } finally {
    st.loading = false;
  }
}

async function refreshActivePlugin() {
  if (unlocked.value && (diffs.value.length > 0 || invalidJsonCount.value > 0)) {
    const ok = await confirmDiscardDirty("刷新配置");
    if (!ok) return;
  }
  void loadProviders(true);
  await loadPluginConfig(activePluginId.value);
  unlocked.value = false;
}

function itemMatches(item: SchemaItem): boolean {
  if (item.planned && !showPlanned.value) {
    return false;
  }
  const q = searchQuery.value.trim().toLowerCase();
  if (q) {
    const hay = `${item.key} ${item.label} ${item.hint || ""}`.toLowerCase();
    if (!hay.includes(q)) return false;
  }
  if (filterMode.value === "basic") {
    return (item.tier || "basic") === "basic";
  }
  if (filterMode.value === "modified") {
    const inSavedMod = activeState.value.modifiedKeys.includes(item.key);
    const inDraftMod = diffs.value.some((d) => d.key === item.key || d.key === `${item.key}__clear`);
    return inSavedMod || inDraftMod;
  }
  return true;
}

const visibleGroups = computed(() => {
  const base =
    activeGroupId.value === "__all__"
      ? activeState.value.groups
      : activeState.value.groups.filter((g) => g.id === activeGroupId.value);
  return base
    .map((g) => ({
      ...g,
      visibleItems: g.items.filter(itemMatches),
    }))
    .filter((g) => g.visibleItems.length > 0);
});

const sidebarGroups = computed(() =>
  activeState.value.groups
    .map((g) => ({
      ...g,
      effectiveCount: g.items.filter((i) => showPlanned.value || !i.planned).length,
    }))
    .filter((g) => g.effectiveCount > 0),
);

function groupChangedCount(g: SchemaGroup): number {
  const diffKeys = new Set(diffs.value.map((d) => d.key));
  return g.items.filter(
    (i) =>
      (showPlanned.value || !i.planned) &&
      (diffKeys.has(i.key) || diffKeys.has(`${i.key}__clear`) || activeState.value.modifiedKeys.includes(i.key)),
  ).length;
}

function optionLabel(item: SchemaItem, opt: string, idx: number): string {
  if (!item.labels) return opt;
  if (Array.isArray(item.labels)) return item.labels[idx] || opt;
  return item.labels[opt] || opt;
}

function providerPoolFor(item: SchemaItem): ProviderPool | null {
  if (item.secret) return null;
  const hasOpts = Boolean(item.options && item.options.length > 0);
  const t = (item.type || "").toLowerCase();
  if (t && t !== "string" && t !== "str" && t !== "text") return null;
  return detectProviderPool(item.key, hasOpts);
}

function resolveControlKind(
  item: SchemaItem
): "bool" | "select" | "provider" | "int" | "float" | "list" | "object" | "text" | "secret" | "string" {
  if (item.secret || isSecretKey(item.key, secretKeySet.value)) return "secret";
  if (item.options && item.options.length > 0) return "select";
  const t = (item.type || "").toLowerCase();
  const val = activeState.value.draft[item.key];
  if (t === "bool" || t === "boolean" || typeof val === "boolean") return "bool";
  if (t === "int" || t === "integer") return "int";
  if (t === "float" || t === "number" || typeof val === "number") return "float";
  if (t === "list" || t === "array" || Array.isArray(val)) return "list";
  if (t === "object" || (val !== null && typeof val === "object" && !Array.isArray(val))) return "object";
  if (providerPoolFor(item)) return "provider";
  if (t === "text") return "text";
  return "string";
}

function bufferKey(key: string): string {
  return `${activePluginId.value}:${key}`;
}

function objAsText(key: string): string {
  const bk = bufferKey(key);
  if (bk in jsonBuffers) return jsonBuffers[bk];
  const v = activeState.value.draft[key];
  if (typeof v === "string") return v;
  try {
    return JSON.stringify(v ?? {}, null, 2);
  } catch {
    return "{}";
  }
}

function setObjFromText(key: string, text: string) {
  const bk = bufferKey(key);
  jsonBuffers[bk] = text;
  try {
    const parsed = JSON.parse(text);
    if (parsed !== null && typeof parsed === "object" && !Array.isArray(parsed)) {
      activeState.value.draft[key] = parsed;
      delete jsonErrors[bk];
    } else {
      jsonErrors[bk] = "必须为合法的 JSON 对象（例如 {\"key\": \"value\"}）";
    }
  } catch (err) {
    jsonErrors[bk] = `JSON 语法错误：${err instanceof Error ? err.message : String(err)}`;
  }
}

function listAsText(key: string): string {
  const bk = bufferKey(key);
  if (!(bk in listBuffers)) {
    listBuffers[bk] = formatListText(activeState.value.draft[key]);
  }
  return listBuffers[bk];
}

function setListFromText(key: string, text: string) {
  const bk = bufferKey(key);
  listBuffers[bk] = text;
  activeState.value.draft[key] = parseListText(text);
}

function normalizeListOnBlur(key: string) {
  const bk = bufferKey(key);
  listBuffers[bk] = formatListText(activeState.value.draft[key]);
}

function onSelectChanged(key: string) {
  if (key === "image_provider" && "image_model" in activeState.value.draft) {
    const nextModel = resolveImageModelForProvider(
      activeState.value.draft.image_provider,
      activeState.value.draft.image_model,
    );
    if (nextModel !== activeState.value.draft.image_model) {
      activeState.value.draft.image_model = nextModel;
    }
  }
}

function onSecretInput(key: string, val: string) {
  activeState.value.draft[key] = val;
  if (val.trim()) {
    delete activeState.value.draft[`${key}__clear`];
  }
}

function toggleClearSecret(key: string) {
  const clearKey = `${key}__clear`;
  if (activeState.value.draft[clearKey] === true) {
    delete activeState.value.draft[clearKey];
  } else {
    activeState.value.draft[key] = "";
    activeState.value.draft[clearKey] = true;
  }
}

function cancelEdit() {
  activeState.value.draft = cloneObj(activeState.value.baseline);
  clearEditBuffers();
  unlocked.value = false;
}

async function saveCurrentPlugin() {
  if (invalidJsonCount.value > 0) {
    pushToast("存在语法错误的 JSON 对象字段，请先修正后再保存", "error");
    return;
  }
  if (!diffs.value.length) {
    unlocked.value = false;
    return;
  }
  const spec = activeSpec.value;
  if (
    spec.id === "core" &&
    activeState.value.baseline.enable === true &&
    activeState.value.draft.enable === false
  ) {
    const ok = await confirmAction({
      title: "关闭核心调度总开关",
      target: "chat_dynamics.enable: 开启 → 关闭",
      message: "关闭后所有已接管群聊将立即停止主动参与调度。",
      confirmLabel: "确认关闭总开关",
      danger: true,
      highDanger: true,
    });
    if (!ok) return;
  }
  saving.value = true;
  try {
    const changedCount = diffs.value.length;
    const changedKeys = diffs.value.map((d) => d.key);
    const patch: Record<string, unknown> = {};
    for (const d of diffs.value) {
      patch[d.key] = activeState.value.draft[d.key];
    }
    await apiPost(`${resolveSpecApiPrefix(spec)}/config`, { config: patch, ...patch });
    void logAudit(spec.id, "console_update_config", {
      changed_count: changedCount,
      keys: changedKeys,
    });
    // Immediately clear transient __clear markers & secret inputs so reload failure cannot re-clear keys later
    for (const k of Object.keys(activeState.value.draft)) {
      if (k.endsWith("__clear")) {
        const baseKey = k.slice(0, -7);
        delete activeState.value.draft[k];
        activeState.value.draft[baseKey] = "";
        activeState.value.secretSetFlags[baseKey] = false;
        delete activeState.value.secretMaskedMap[baseKey];
      } else if (secretKeySet.value.has(k) && String(activeState.value.draft[k] ?? "").trim()) {
        activeState.value.draft[k] = "";
        activeState.value.secretSetFlags[k] = true;
      }
    }
    activeState.value.baseline = cloneObj(activeState.value.draft);
    clearEditBuffers();
    pushToast(`已保存「${spec.title}」${changedCount} 项变更并重新锁定`, "success");
    unlocked.value = false;
    await loadPluginConfig(spec.id);
  } catch (err) {
    pushToast(`保存失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    saving.value = false;
  }
}

async function resetGroup(group?: SchemaGroup) {
  const spec = activeSpec.value;
  const targetName = group ? `${spec.title} · ${group.title}` : `${spec.title} · 全部参数`;
  const ok = await confirmAction({
    title: group ? `重置参数组：${group.title}` : `重置模块全部参数：${spec.title}`,
    target: targetName,
    message: group
      ? `确定将「${group.title}」分组下的 ${group.items.length} 项配置恢复为默认值吗？`
      : `确定将「${spec.title}」的全部配置恢复为出厂默认值吗？`,
    warning: "重置将立即持久化并热更新至运行中服务。",
    confirmLabel: "确认重置",
    danger: true,
    highDanger: true,
  });
  if (!ok) return;
  saving.value = true;
  try {
    const prefix = resolveSpecApiPrefix(spec);
    const endpoint = spec.resetEndpointSuffix ? `${prefix}${spec.resetEndpointSuffix}` : `${prefix}/config`;
    await apiPost(endpoint, spec.resetPayload(group?.id));
    void logAudit(spec.id, "console_reset_config", { group_id: group?.id || "all" });
    pushToast(`已重置 ${targetName}`, "success");
    unlocked.value = false;
    await loadPluginConfig(spec.id);
  } catch (err) {
    pushToast(`重置失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    saving.value = false;
  }
}

function exportPluginJson() {
  const spec = activeSpec.value;
  const exportConfig: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(activeState.value.baseline)) {
    if (k.endsWith("_masked") || k.endsWith("_set") || k.endsWith("__clear")) continue;
    if (isSecretKey(k, secretKeySet.value)) continue;
    exportConfig[k] = v;
  }
  const payload = {
    plugin: spec.id,
    exported_at: new Date().toISOString(),
    config: exportConfig,
  };
  downloadTextFile(
    `dynamics-${spec.id}-config-${new Date().toISOString().slice(0, 10)}.json`,
    JSON.stringify(payload, null, 2),
    "application/json;charset=utf-8",
  );
  pushToast(`已导出「${spec.title}」JSON 配置快照（已自动剔除密钥）`, "success");
}

async function submitImportJson() {
  let rawParsed: unknown;
  try {
    rawParsed = JSON.parse(importJsonText.value);
  } catch {
    pushToast("JSON 格式无效，请检查内容", "error");
    return;
  }
  if (!rawParsed || typeof rawParsed !== "object" || Array.isArray(rawParsed)) {
    pushToast("导入内容必须为 JSON 对象（例如 {\"config\": {...}}）", "error");
    return;
  }
  const parsed = rawParsed as Record<string, unknown>;
  const spec = activeSpec.value;
  if (typeof parsed.plugin === "string" && parsed.plugin.trim() && parsed.plugin.trim() !== spec.id) {
    pushToast(`该配置快照属于「${parsed.plugin}」模块，请先切换到对应模块再导入`, "error");
    return;
  }
  const rawCandidate = parsed.config !== undefined ? parsed.config : parsed;
  if (!rawCandidate || typeof rawCandidate !== "object" || Array.isArray(rawCandidate)) {
    pushToast("导入快照中的 config 字段必须为 JSON 对象", "error");
    return;
  }
  const ok = await confirmAction({
    title: `导入覆盖「${spec.title}」配置`,
    target: spec.apiPrefix,
    message: "确定用此 JSON 快照覆盖当前模块配置吗？",
    warning: "建议导入前先导出一份当前备份。",
    confirmLabel: "确认导入覆盖",
    danger: true,
    highDanger: true,
  });
  if (!ok) return;
  importing.value = true;
  try {
    const rawObj = rawCandidate as Record<string, unknown>;
    const { config: metaStripped } = stripConfigMetaKeys(rawObj, new Set());
    const cfgObj: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(metaStripped)) {
      if (k.endsWith("__clear")) continue;
      if (isSecretKey(k, secretKeySet.value) && (v === "" || isMaskedPlaceholder(v))) continue;
      cfgObj[k] = v;
    }
    await apiPost(`${resolveSpecApiPrefix(spec)}/config`, { config: cfgObj, ...cfgObj });
    void logAudit(spec.id, "console_import_config", { keys: Object.keys(cfgObj).length });
    importModalOpen.value = false;
    importJsonText.value = "";
    pushToast(`已导入「${spec.title}」配置`, "success");
    await loadPluginConfig(spec.id);
  } catch (err) {
    pushToast(`导入失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    importing.value = false;
  }
}

async function switchPlugin(id: PluginConsoleSpec["id"]) {
  if (id === activePluginId.value) return;
  if (diffs.value.length > 0 || invalidJsonCount.value > 0) {
    const reasonText =
      invalidJsonCount.value > 0 && diffs.value.length === 0
        ? `${activeSpec.value.title} (${invalidJsonCount.value} 项未修复的 JSON 语法错误)`
        : `${activeSpec.value.title} (${diffs.value.length} 项修改)`;
    const ok = await confirmAction({
      title: "存在未保存的草稿变更",
      target: reasonText,
      message: "切换模块将丢弃当前未保存的草稿修改并恢复锁定，是否继续？",
      confirmLabel: "丢弃并切换",
      danger: true,
    });
    if (!ok) return;
    cancelEdit();
  } else {
    clearEditBuffers();
  }
  activePluginId.value = id;
  activeGroupId.value = "__all__";
  unlocked.value = false;
  if (!states[id].loaded) {
    await loadPluginConfig(id);
  }
}

watch(filterMode, () => {
  if (filterMode.value === "modified" && activeGroupId.value !== "__all__") {
    activeGroupId.value = "__all__";
  }
});

watch(visiblePluginSpecs, (specs) => {
  for (const p of specs) {
    if (!states[p.id].loaded && !states[p.id].loading) {
      void loadPluginConfig(p.id);
    }
  }
});

onMounted(async () => {
  registerDirtyGuard(CONSOLE_DIRTY_GUARD_ID, () => unlocked.value && (diffs.value.length > 0 || invalidJsonCount.value > 0));
  void loadProviders(true);
  await Promise.all(visiblePluginSpecs.value.map((p) => loadPluginConfig(p.id)));
});

onUnmounted(() => {
  unregisterDirtyGuard(CONSOLE_DIRTY_GUARD_ID);
});
</script>

<template>
  <div class="stack">
    <!-- Top Unified Hairline KPI Observation Bar -->
    <div class="kpi-strip">
      <div class="kpi-cell">
        <div class="kpi-cell-label">
          <span>全域 Schema 配置项</span>
          <AppIcon name="settings" :size="14" />
        </div>
        <div class="kpi-cell-value">{{ totalSchemaCount }}</div>
        <div class="kpi-cell-sub">{{ visiblePluginSpecs.length }} 大模块统一数据驱动</div>
      </div>
      <div class="kpi-cell">
        <div class="kpi-cell-label">
          <span>当前聚焦模块</span>
          <AppIcon :name="activeSpec.icon" :size="14" />
        </div>
        <div class="kpi-cell-value" style="font-size: 18px">{{ activeSpec.title }}</div>
        <div class="kpi-cell-sub">{{ activeState.groups.length }} 个分组 · {{ activeState.totalKeys }} 项参数</div>
      </div>
      <div class="kpi-cell">
        <div class="kpi-cell-label">
          <span>已偏离默认项</span>
          <AppIcon name="sliders" :size="14" />
        </div>
        <div class="kpi-cell-value">{{ totalModifiedCount }}</div>
        <div class="kpi-cell-sub">当前模块自定义 {{ activeState.modifiedKeys.length }} 项</div>
      </div>
      <div class="kpi-cell">
        <div class="kpi-cell-label">
          <span>防误触保护状态</span>
          <AppIcon :name="unlocked ? 'unlock' : 'lock'" :size="14" />
        </div>
        <div class="kpi-cell-value" style="font-size: 18px">
          {{ unlocked ? "编辑已解锁" : "只读已锁定" }}
        </div>
        <div class="kpi-cell-sub">待保存草稿 {{ diffs.length }} 项</div>
      </div>
    </div>

    <!-- 3-Pane Professional Config Console -->
    <div class="console-3pane">
      <!-- LEFT PANE: 4 Plugins + Search + Tier Filter + Grouped Schema Tree -->
      <aside class="card console-pane-sticky stack" style="gap: 12px; padding: 14px">
        <div>
          <div class="eyebrow">CONFIG NAVIGATOR</div>
          <div class="row-between" style="margin-top: 3px">
            <strong style="font-size: 14px">控制台配置树</strong>
            <span class="badge mono">{{ activeState.totalKeys }}</span>
          </div>
        </div>

        <!-- Plugin Switcher -->
        <div class="stack" style="gap: 4px">
          <button
            v-for="p in visiblePluginSpecs"
            :key="p.id"
            type="button"
            class="tree-group-btn"
            :class="{ active: activePluginId === p.id }"
            @click="switchPlugin(p.id)"
          >
            <span class="row" style="gap: 7px; min-width: 0">
              <AppIcon :name="p.icon" :size="14" style="flex: none" />
              <span style="overflow: hidden; text-overflow: ellipsis; white-space: nowrap">{{ p.title }}</span>
            </span>
            <span
              class="badge mono"
              :class="states[p.id].modifiedKeys.length > 0 ? 'badge-terracotta' : ''"
              style="font-size: 10.5px"
            >
              {{ states[p.id].totalKeys }}
            </span>
          </button>
        </div>

        <div class="rail-divider" style="margin: 0" />

        <!-- Instant Fuzzy Search -->
        <input
          v-model="searchQuery"
          type="text"
          class="input"
          style="padding: 7px 10px; font-size: 12.5px"
          placeholder="搜索参数名、中文标题或说明..."
        />

        <!-- Filter Pills -->
        <div class="chip-bar" style="gap: 4px">
          <button
            type="button"
            class="chip"
            style="padding: 3px 8px; font-size: 11px"
            :class="{ active: filterMode === 'basic' }"
            @click="filterMode = 'basic'"
          >
            仅看常用
          </button>
          <button
            type="button"
            class="chip"
            style="padding: 3px 8px; font-size: 11px"
            :class="{ active: filterMode === 'all' }"
            @click="filterMode = 'all'"
          >
            全部含进阶
          </button>
          <button
            type="button"
            class="chip"
            style="padding: 3px 8px; font-size: 11px"
            :class="{ active: filterMode === 'modified' }"
            @click="filterMode = 'modified'"
          >
            仅看已修改
          </button>
          <button
            v-if="plannedCount > 0"
            type="button"
            class="chip"
            style="padding: 3px 8px; font-size: 11px"
            :class="{ active: showPlanned }"
            title="规划中参数当前暂未在后端生效，仅支持只读查看"
            @click="showPlanned = !showPlanned"
          >
            {{ showPlanned ? `隐藏规划中 (${plannedCount})` : `显示规划中 (${plannedCount})` }}
          </button>
        </div>

        <!-- Grouped Schema Tree -->
        <div class="stack" style="gap: 3px">
          <button
            type="button"
            class="tree-group-btn"
            :class="{ active: activeGroupId === '__all__' }"
            @click="activeGroupId = '__all__'"
          >
            <span>全部分组</span>
            <span class="muted mono" style="font-size: 11px">{{ sidebarGroups.length }} 组</span>
          </button>
          <button
            v-for="g in sidebarGroups"
            :key="g.id"
            type="button"
            class="tree-group-btn"
            :class="{ active: activeGroupId === g.id }"
            @click="activeGroupId = g.id"
          >
            <span style="overflow: hidden; text-overflow: ellipsis; white-space: nowrap">{{ g.title }}</span>
            <span class="row" style="gap: 4px; flex: none">
              <span v-if="groupChangedCount(g) > 0" class="badge badge-warn mono" style="font-size: 10px">
                {{ groupChangedCount(g) }}
              </span>
              <span class="muted mono" style="font-size: 10.5px">{{ g.effectiveCount }}</span>
            </span>
          </button>
        </div>
      </aside>

      <!-- CENTER PANE: SafetyLockBar + Grouped Parameter Controls -->
      <section class="card stack" style="gap: 14px">
        <div class="row-between" style="flex-wrap: wrap; gap: 10px">
          <div>
            <div class="eyebrow">{{ activeSpec.eyebrow }}</div>
            <h2 class="section-heading" style="font-size: 20px; margin-top: 2px">{{ activeSpec.title }} · 参数控制台</h2>
          </div>
          <div class="row" style="flex-wrap: wrap">
            <button type="button" class="btn btn-sm" @click="exportPluginJson">
              <AppIcon name="download" :size="13" /> 导出 JSON
            </button>
            <button type="button" class="btn btn-sm" @click="importModalOpen = true">
              <AppIcon name="upload" :size="13" /> 导入
            </button>
            <button type="button" class="btn btn-sm btn-danger" :disabled="!unlocked || saving" @click="resetGroup()">
              <AppIcon name="undo" :size="13" /> 重置全模块
            </button>
            <button
              type="button"
              class="btn btn-sm"
              :disabled="activeState.loading"
              @click="refreshActivePlugin"
            >
              <AppIcon name="refresh" :size="13" />
            </button>
          </div>
        </div>

        <SafetyLockBar
          :unlocked="unlocked"
          :diffs="diffs"
          :saving="saving"
          @unlock="unlocked = true"
          @cancel="cancelEdit"
          @save="saveCurrentPlugin"
        />

        <div v-if="activeState.loading && !activeState.loaded" class="stack">
          <div v-for="n in 6" :key="n" class="skeleton" style="height: 62px" />
        </div>

        <fieldset v-else-if="visibleGroups.length" :disabled="!unlocked" class="safety-fieldset">
          <div class="stack" style="gap: 18px">
            <div v-for="grp in visibleGroups" :key="grp.id" class="card-subtle stack" style="gap: 12px">
              <div class="row-between">
                <div>
                  <h4 class="card-title" style="font-size: 14.5px">{{ grp.title }}</h4>
                  <p v-if="grp.description" class="card-desc" style="margin-top: 2px">{{ grp.description }}</p>
                </div>
                <button
                  type="button"
                  class="btn btn-sm btn-ghost"
                  :disabled="!unlocked || saving"
                  @click="resetGroup(grp)"
                >
                  <AppIcon name="undo" :size="12" /> 重置本组
                </button>
              </div>

              <div class="grid-2" style="gap: 12px">
                <template v-for="item in grp.visibleItems" :key="item.key">
                  <!-- Bool -->
                  <label
                    v-if="resolveControlKind(item) === 'bool'"
                    class="switch-row"
                    :class="{ 'is-planned-field': item.planned }"
                    :style="
                      diffs.some((d) => d.key === item.key)
                        ? 'border-color: var(--ds-warning); background: var(--ds-warning-soft)'
                        : ''
                    "
                  >
                    <div style="min-width: 0">
                      <div class="row" style="gap: 5px; flex-wrap: wrap">
                        <span class="field-label">{{ item.label }}</span>
                        <span v-if="item.planned" class="badge badge-warn" style="font-size: 10px" title="该参数尚在规划中，当前版本暂未在后端生效">
                          规划中 · 暂未生效
                        </span>
                        <span v-if="item.tier === 'advanced'" class="badge" style="font-size: 10px">进阶</span>
                        <span
                          v-if="activeState.modifiedKeys.includes(item.key)"
                          class="badge badge-terracotta"
                          style="font-size: 10px"
                        >
                          已自定义
                        </span>
                      </div>
                      <div class="field-hint">
                        <span class="mono">{{ item.key }}</span>
                        <template v-if="item.hint"> · {{ item.hint }}</template>
                      </div>
                    </div>
                    <span class="switch-control">
                      <input v-model="activeState.draft[item.key]" type="checkbox" :disabled="Boolean(item.planned)" />
                      <span class="switch-track"><span class="switch-thumb" /></span>
                    </span>
                  </label>

                  <!-- Select -->
                  <div v-else-if="resolveControlKind(item) === 'select'" class="field" :class="{ 'is-planned-field': item.planned }">
                    <div class="row-between" style="gap: 6px; flex-wrap: wrap">
                      <label class="field-label">{{ item.label }}</label>
                      <div class="row" style="gap: 4px">
                        <span v-if="item.planned" class="badge badge-warn" style="font-size: 10px" title="该参数尚在规划中，当前版本暂未在后端生效">规划中 · 暂未生效</span>
                        <span v-if="item.tier === 'advanced'" class="badge" style="font-size: 10px">进阶</span>
                      </div>
                    </div>
                    <select v-model="activeState.draft[item.key]" class="select" :disabled="Boolean(item.planned)" @change="onSelectChanged(item.key)">
                      <option v-for="(opt, idx) in item.options || []" :key="opt" :value="opt">
                        {{ optionLabel(item, opt, idx) }}
                      </option>
                    </select>
                    <span class="field-hint">
                      <span class="mono">{{ item.key }}</span>
                      <template v-if="item.hint"> · {{ item.hint }}</template>
                    </span>
                  </div>

                  <!-- Live Host Provider Dropdown -->
                  <div v-else-if="resolveControlKind(item) === 'provider'" class="field" :class="{ 'is-planned-field': item.planned }">
                    <div class="row-between" style="gap: 6px; flex-wrap: wrap">
                      <label class="field-label">{{ item.label }}</label>
                      <div class="row" style="gap: 4px">
                        <span v-if="item.planned" class="badge badge-warn" style="font-size: 10px" title="该参数尚在规划中，当前版本暂未在后端生效">规划中 · 暂未生效</span>
                        <span v-if="item.tier === 'advanced'" class="badge" style="font-size: 10px">进阶</span>
                        <span
                          v-if="activeState.modifiedKeys.includes(item.key)"
                          class="badge badge-terracotta"
                          style="font-size: 10px"
                        >
                          已自定义
                        </span>
                      </div>
                    </div>
                    <ProviderSelectInput
                      :model-value="activeState.draft[item.key]"
                      :pool="providerPoolFor(item) || 'chat'"
                      :disabled="Boolean(item.planned)"
                      @update:model-value="(v) => (activeState.draft[item.key] = v)"
                    />
                    <span class="field-hint">
                      <span class="mono">{{ item.key }}</span>
                      <template v-if="item.hint"> · {{ item.hint }}</template>
                    </span>
                  </div>

                  <!-- Int -->
                  <div v-else-if="resolveControlKind(item) === 'int'" class="field" :class="{ 'is-planned-field': item.planned }">
                    <div class="row-between" style="gap: 6px; flex-wrap: wrap">
                      <label class="field-label">{{ item.label }}</label>
                      <div class="row" style="gap: 4px">
                        <span v-if="item.planned" class="badge badge-warn" style="font-size: 10px" title="该参数尚在规划中，当前版本暂未在后端生效">规划中 · 暂未生效</span>
                        <span v-if="item.tier === 'advanced'" class="badge" style="font-size: 10px">进阶</span>
                      </div>
                    </div>
                    <input
                      v-model.number="activeState.draft[item.key]"
                      type="number"
                      :step="item.step ?? 1"
                      :min="item.min"
                      :max="item.max"
                      :disabled="Boolean(item.planned)"
                      class="input"
                    />
                    <span class="field-hint">
                      <span class="mono">{{ item.key }}</span>
                      <template v-if="item.hint"> · {{ item.hint }}</template>
                    </span>
                  </div>

                  <!-- Float -->
                  <div v-else-if="resolveControlKind(item) === 'float'" class="field" :class="{ 'is-planned-field': item.planned }">
                    <div class="row-between" style="gap: 6px; flex-wrap: wrap">
                      <label class="field-label">{{ item.label }}</label>
                      <div class="row" style="gap: 4px">
                        <span v-if="item.planned" class="badge badge-warn" style="font-size: 10px" title="该参数尚在规划中，当前版本暂未在后端生效">规划中 · 暂未生效</span>
                        <span v-if="item.tier === 'advanced'" class="badge" style="font-size: 10px">进阶</span>
                      </div>
                    </div>
                    <input
                      v-model.number="activeState.draft[item.key]"
                      type="number"
                      step="any"
                      :min="item.min"
                      :max="item.max"
                      :disabled="Boolean(item.planned)"
                      class="input"
                    />
                    <span class="field-hint">
                      <span class="mono">{{ item.key }}</span>
                      <template v-if="item.hint"> · {{ item.hint }}</template>
                    </span>
                  </div>

                  <!-- List -->
                  <div v-else-if="resolveControlKind(item) === 'list'" class="field" :class="{ 'is-planned-field': item.planned }">
                    <div class="row-between" style="gap: 6px; flex-wrap: wrap">
                      <label class="field-label">{{ item.label }}</label>
                      <div class="row" style="gap: 4px">
                        <span v-if="item.planned" class="badge badge-warn" style="font-size: 10px" title="该参数尚在规划中，当前版本暂未在后端生效">规划中 · 暂未生效</span>
                        <span v-if="item.tier === 'advanced'" class="badge" style="font-size: 10px">进阶</span>
                      </div>
                    </div>
                    <input
                      :value="listAsText(item.key)"
                      type="text"
                      class="input"
                      :disabled="Boolean(item.planned)"
                      placeholder="多项用逗号分隔..."
                      @input="setListFromText(item.key, ($event.target as HTMLInputElement).value)"
                      @blur="normalizeListOnBlur(item.key)"
                    />
                    <span class="field-hint">
                      <span class="mono">{{ item.key }}</span>
                      <template v-if="item.hint"> · {{ item.hint }}</template>
                    </span>
                  </div>

                  <!-- Secret -->
                  <div v-else-if="resolveControlKind(item) === 'secret'" class="field" :class="{ 'is-planned-field': item.planned }">
                    <div class="row-between" style="gap: 6px; flex-wrap: wrap">
                      <label class="field-label row" style="gap: 5px">
                        <span>{{ item.label }}</span>
                        <span v-if="item.planned" class="badge badge-warn" style="font-size: 10px">规划中 · 暂未生效</span>
                      </label>
                      <div class="row" style="gap: 5px">
                        <span
                          v-if="activeState.draft[`${item.key}__clear`] === true"
                          class="badge badge-danger"
                          style="font-size: 10px"
                        >
                          保存后清空密钥
                        </span>
                        <span
                          v-else-if="activeState.secretSetFlags[item.key]"
                          class="badge badge-accent"
                          style="font-size: 10px"
                        >
                          已设置 {{ activeState.secretMaskedMap[item.key] ? `(${activeState.secretMaskedMap[item.key]})` : "· 留空保持" }}
                        </span>
                        <button
                          v-if="activeState.secretSetFlags[item.key]"
                          type="button"
                          class="btn btn-sm"
                          :class="activeState.draft[`${item.key}__clear`] === true ? 'btn-primary' : 'btn-danger'"
                          style="padding: 1px 6px; font-size: 10.5px"
                          :disabled="Boolean(item.planned)"
                          @click="toggleClearSecret(item.key)"
                        >
                          {{ activeState.draft[`${item.key}__clear`] === true ? "撤销清空" : "清空密钥" }}
                        </button>
                      </div>
                    </div>
                    <input
                      :value="String(activeState.draft[item.key] ?? '')"
                      type="password"
                      autocomplete="off"
                      class="input mono"
                      :disabled="Boolean(item.planned) || activeState.draft[`${item.key}__clear`] === true"
                      :placeholder="
                        activeState.draft[`${item.key}__clear`] === true
                          ? '已标记保存后清空密钥'
                          : activeState.secretSetFlags[item.key]
                            ? '留空则保持原密钥不变，输入新值即覆盖'
                            : '请输入密钥...'
                      "
                      @input="onSecretInput(item.key, ($event.target as HTMLInputElement).value)"
                    />
                    <span class="field-hint">
                      <span class="mono">{{ item.key }}</span>
                      <template v-if="item.hint"> · {{ item.hint }}</template>
                    </span>
                  </div>

                  <!-- Object JSON -->
                  <div v-else-if="resolveControlKind(item) === 'object'" class="field" :class="{ 'is-planned-field': item.planned }" style="grid-column: 1 / -1">
                    <div class="row-between" style="gap: 6px; flex-wrap: wrap">
                      <label class="field-label">{{ item.label }}</label>
                      <div class="row" style="gap: 4px">
                        <span v-if="item.planned" class="badge badge-warn" style="font-size: 10px">规划中 · 暂未生效</span>
                        <span class="badge mono" style="font-size: 10px">JSON Object</span>
                      </div>
                    </div>
                    <textarea
                      :value="objAsText(item.key)"
                      class="textarea mono"
                      :disabled="Boolean(item.planned)"
                      :style="jsonErrors[bufferKey(item.key)] ? 'border-color: var(--ds-danger)' : ''"
                      rows="3"
                      @input="setObjFromText(item.key, ($event.target as HTMLTextAreaElement).value)"
                    />
                    <span v-if="jsonErrors[bufferKey(item.key)]" style="color: var(--ds-danger); font-size: 11.5px">
                      {{ jsonErrors[bufferKey(item.key)] }}
                    </span>
                    <span class="field-hint">
                      <span class="mono">{{ item.key }}</span>
                      <template v-if="item.hint"> · {{ item.hint }}</template>
                    </span>
                  </div>

                  <!-- Text -->
                  <div v-else-if="resolveControlKind(item) === 'text'" class="field" :class="{ 'is-planned-field': item.planned }" style="grid-column: 1 / -1">
                    <div class="row-between" style="gap: 6px; flex-wrap: wrap">
                      <label class="field-label">{{ item.label }}</label>
                      <div class="row" style="gap: 4px">
                        <span v-if="item.planned" class="badge badge-warn" style="font-size: 10px">规划中 · 暂未生效</span>
                        <span v-if="item.tier === 'advanced'" class="badge" style="font-size: 10px">进阶</span>
                      </div>
                    </div>
                    <textarea v-model="(activeState.draft[item.key] as string)" class="textarea" :disabled="Boolean(item.planned)" rows="3" />
                    <span class="field-hint">
                      <span class="mono">{{ item.key }}</span>
                      <template v-if="item.hint"> · {{ item.hint }}</template>
                    </span>
                  </div>

                  <!-- String -->
                  <div v-else class="field" :class="{ 'is-planned-field': item.planned }">
                    <div class="row-between" style="gap: 6px; flex-wrap: wrap">
                      <label class="field-label">{{ item.label }}</label>
                      <div class="row" style="gap: 4px">
                        <span v-if="item.planned" class="badge badge-warn" style="font-size: 10px">规划中 · 暂未生效</span>
                        <span v-if="item.tier === 'advanced'" class="badge" style="font-size: 10px">进阶</span>
                      </div>
                    </div>
                    <input
                      v-model="(activeState.draft[item.key] as string)"
                      type="text"
                      class="input"
                      :disabled="Boolean(item.planned)"
                      :placeholder="imageFieldPlaceholder(item.key, activeState.draft.image_provider)"
                    />
                    <span class="field-hint">
                      <span class="mono">{{ item.key }}</span>
                      <template v-if="item.hint"> · {{ item.hint }}</template>
                    </span>
                  </div>
                </template>
              </div>
            </div>
          </div>
        </fieldset>

        <div v-else class="empty-state">
          <AppIcon name="search" :size="24" />
          <span>当前筛选模式下没有匹配的配置项，可切换「全部含进阶」或清空搜索词。</span>
        </div>
      </section>

      <!-- RIGHT PANE: Real-Time Effect Preview Before Saving -->
      <LivePreviewPane
        :active-plugin="activePluginId"
        :api-prefix="resolveSpecApiPrefix(activeSpec)"
        :draft-config="activeState.draft"
        :baseline-config="activeState.baseline"
        :diffs-count="diffs.length"
      />
    </div>

    <!-- Import JSON Modal -->
    <BaseModal
      :open="importModalOpen"
      :title="`导入「${activeSpec.title}」配置 JSON`"
      subtitle="粘贴导出的 JSON 配置快照，导入前需高危二次确认。"
      @close="importModalOpen = false"
    >
      <textarea v-model="importJsonText" class="textarea mono" rows="10" placeholder='{"config": {...}}' />
      <template #footer>
        <button class="btn" @click="importModalOpen = false">取消</button>
        <button class="btn btn-primary" :disabled="importing || !importJsonText.trim()" @click="submitImportJson">
          {{ importing ? "导入中..." : "校验并导入" }}
        </button>
      </template>
    </BaseModal>
  </div>
</template>
