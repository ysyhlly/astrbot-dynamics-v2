<script setup lang="ts">
import { computed, onMounted, onScopeDispose, onUnmounted, reactive, ref, watch } from "vue";
import { position, remember, navigate } from "@/composables/consoleNavigation";
import { catalog, commonKeys, groupTitle, matches, topic, type ModuleId } from "./console/settingsCatalog";
import { apiGet, apiPost, toPlainCloneable, unwrapWorld } from "@/api/client";
import { isMaskedPlaceholder } from "@/api/urls";
import { pushToast, useDynamics } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import { confirmCoreChange } from "./core/confirmCoreChange";
import { isRecord, parseBackup } from "./core/coreBackup";
import { useCoreBackup } from "./core/useCoreBackup";
import { captureFields, reconcileFields, type SubmittedFields } from "./console/configChanges";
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

type ConsolePluginId = ModuleId;

interface PluginConsoleSpec {
  id: ConsolePluginId;
  pluginId: string;
  title: string;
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
    icon: "activity",
    apiPrefix: "/api/dynamics/core",
    resetEndpointSuffix: "/config/reset",
    resetPayload: (groupId) => (groupId ? { group_id: groupId } : { include_profiles: false }),
  },
  {
    id: "memory",
    pluginId: "dynamics_memory",
    title: "记忆学习与群史",
    icon: "brain",
    apiPrefix: "/api/dynamics/memory",
    optional: true,
    resetPayload: (groupId) => (groupId ? { reset: true, group_id: groupId } : { reset: true }),
  },
  {
    id: "world",
    pluginId: "dynamics_world",
    title: "世界书与视野",
    icon: "globe",
    apiPrefix: "/api/dynamics/world",
    optional: true,
    resetPayload: (groupId) => (groupId ? { action: "reset", group_id: groupId } : { action: "reset" }),
  },
  {
    id: "visual",
    pluginId: "visual_media",
    title: "视觉工坊与表情",
    icon: "image",
    apiPrefix: "/api/dynamics/visual",
    optional: true,
    resetPayload: (groupId) => (groupId ? { reset: true, group_id: groupId } : { reset: true }),
  },
  {
    id: "steam",
    pluginId: "steam_monitor",
    title: "Steam 状态监控",
    icon: "gamepad",
    apiPrefix: "/api/dynamics/steam",
    optional: true,
    resetPayload: (groupId) => (groupId ? { reset: true, group_id: groupId } : { reset: true }),
  },
  {
    id: "game_wiki",
    pluginId: "game_wiki",
    title: "游戏百科 Wiki",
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
  configRevision?: number;
  fieldRevisions: Record<string, number>;
  loaded: boolean;
  loading: boolean;
  version: number;
  saving: boolean;
  unlocked: boolean;
  pending: SubmittedFields;
  notice: string;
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
    fieldRevisions: {},
    loaded: false,
    loading: false,
    version: 0,
    saving: false,
    unlocked: false,
    pending: [],
    notice: "",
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
const buffers = { listBuffers, jsonBuffers, jsonErrors };
const lifetime = new AbortController();
const { signal } = lifetime;
const { slotReport, slotVerified, importBackup, checkImportedSlots, reloadSlotReport } = useCoreBackup(signal);
onScopeDispose(() => lifetime.abort());
const CONSOLE_DIRTY_GUARD_ID = "config-console";

const requested = position.value.tab === "__config_console__" ? position.value.sub : "";
const activePluginId = ref<ConsolePluginId>(visiblePluginSpecs.value.find(p => p.id === requested)?.id ?? "core");
const activeGroupId = ref("common");
const searchQuery = ref("");
const showKeys = ref(false);
const selectedTopic = ref("");
watch([activeGroupId, activePluginId], () => { selectedTopic.value = ""; });
const showPreview = ref(false);
const showTools = ref(false);

const importModalOpen = ref(false);
const importJsonText = ref("");
const importing = ref(false);

const activeSpec = computed(() => PLUGIN_SPECS.find((p) => p.id === activePluginId.value) ?? PLUGIN_SPECS[0]);
const activeState = computed(() => states[activePluginId.value]);
const unlocked = computed({
  get: () => activeState.value.unlocked,
  set: (value: boolean) => { activeState.value.unlocked = value; },
});
const saving = computed(() => activeState.value.saving);
const blocked = computed(() => saving.value || activeState.value.loading || activeState.value.pending.length > 0 || !activeState.value.loaded);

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

function secretKeysFor(state: PluginConfigState) {
  const set = new Set<string>();
  for (const group of state.groups) {
    for (const item of group.items) if (item.secret || isSecretKey(item.key)) set.add(item.key);
  }
  for (const k of Object.keys(state.secretSetFlags)) set.add(k);
  for (const k of Object.keys(state.secretMaskedMap)) set.add(k);
  return set;
}
const secretKeySet = computed(() => secretKeysFor(activeState.value));

function hasEdits(id: ConsolePluginId) {
  const st = states[id];
  return Object.keys(jsonErrors).some(k => k.startsWith(id + ":") && jsonErrors[k])
    || computeConfigDiff(st.baseline, st.draft, {}, secretKeysFor(st)).length > 0;
}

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

function clearEditBuffers(id: ConsolePluginId) {
  for (const buffer of Object.values(buffers)) {
    for (const key of Object.keys(buffer)) if (key.startsWith(id + ":")) delete buffer[key];
  }
}

async function loadPluginConfig(pluginId: PluginConsoleSpec["id"]) {
  const spec = PLUGIN_SPECS.find((p) => p.id === pluginId);
  if (!spec) return;
  const st = states[pluginId];
  if (st.saving || st.pending.length || signal.aborted) return;
  const version = ++st.version;
  st.loading = true;
  try {
    const raw = await apiGet(`${resolveSpecApiPrefix(spec)}/config`);
    if (signal.aborted || version !== st.version) return;
    const unwrapped = unwrapWorld<Record<string, unknown>>(raw);
    const parsed = normalizeGroupsFromResponse(unwrapped);
    st.configRevision = typeof unwrapped.config_revision === "number" ? unwrapped.config_revision : undefined;
    st.fieldRevisions = {};
    st.groups = parsed.groups;
    st.baseline = cloneObj(parsed.config);
    st.draft = cloneObj(parsed.config);
    st.defaults = cloneObj(parsed.defaults);
    st.modifiedKeys = parsed.modifiedKeys;
    st.totalKeys = parsed.totalKeys;
    st.secretSetFlags = parsed.secretSetFlags;
    st.secretMaskedMap = parsed.secretMaskedMap;
    st.loaded = true;
    st.unlocked = false;
    st.notice = "";
    clearEditBuffers(pluginId);
    if (pluginId === "core") await reloadSlotReport(resolveSpecApiPrefix(spec));
  } catch (err) {
    if (signal.aborted || version !== st.version) return;
    if (!spec.optional || pluginId === activePluginId.value) {
      pushToast(`加载 ${spec.title} 配置失败：${err instanceof Error ? err.message : String(err)}`, "error");
    }
  } finally {
    if (version === st.version) st.loading = false;
  }
}

async function refreshActivePlugin() {
  const spec = activeSpec.value;
  const st = states[spec.id];
  if (st.saving || st.loading) return;
  if (st.pending.length) {
    st.saving = true;
    try {
      await verifyWrite(spec, resolveSpecApiPrefix(spec), ++st.version, st.pending, "已重新核对配置");
    } finally {
      st.saving = false;
    }
    return;
  }
  if (unlocked.value && (diffs.value.length > 0 || invalidJsonCount.value > 0)) {
    const ok = await confirmDiscardDirty("刷新配置");
    if (!ok || activeSpec.value !== spec) return;
  }
  void loadProviders(true);
  await loadPluginConfig(spec.id);
}

const query = computed(() => searchQuery.value.trim());
const common = computed(() => commonKeys(activePluginId.value, activeState.value.groups));
const changed = computed(() => new Set([
  ...activeState.value.modifiedKeys, ...diffs.value.map(d => d.key.replace(/__clear$/, "")),
]));
const modules = computed(() => visiblePluginSpecs.value.map(spec => {
  const st = states[spec.id];
  const hits = st.groups.reduce((n,g) => n + g.items.filter(i => matches(spec.id,g,i,query.value)).length, 0);
  return { ...spec, hits, title: catalog[spec.id].title, loading: st.loading, loaded: st.loaded };
}));
const sidebarGroups = computed(() => activeState.value.groups.map(g => ({
  ...g, count: g.items.filter(i => !i.planned).length,
})).filter(g => g.count));
const modifiedCount = computed(() => sidebarGroups.value.reduce((n,g) =>
  n + g.items.filter(i => !i.planned && changed.value.has(i.key)).length, 0));

const visibleGroups = computed(() => {
  const mode = activeGroupId.value;
  return sidebarGroups.value.flatMap(g => {
    const visibleItems = g.items.filter(i => {
      if (i.planned) return false;
      if (query.value) return matches(activePluginId.value, g, i, query.value);
      if (mode === "common") return common.value.has(i.key);
      if (mode === "modified") return changed.value.has(i.key);
      return mode === g.id;
    });
    if (!visibleItems.length) return [];
    // Subsections only affect rendering. Keep the complete server group for reset.
    const blocks = new Map<string, SchemaItem[]>();
    for (const item of visibleItems) {
      const title = topic(g.id, item.key);
      if (!blocks.has(title)) blocks.set(title, []);
      blocks.get(title)!.push(item);
    }
    const topics = Array.from(blocks, ([title, items]) => ({title, items}));
    const split = !query.value && mode === g.id && topics.length > 1;
    const current = selectedTopic.value || topics[0]?.title;
    return [{ ...g, topics: split ? topics : [], current,
      blocks: split && current !== "*" ? topics.filter(t => t.title === current) : topics }];

  });
});

function chooseGroup(id: string) {
  searchQuery.value = "";
  activeGroupId.value = id;
}
function clearSearch() {
  searchQuery.value = "";
  activeGroupId.value = "common";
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
  return listBuffers[bk] ?? formatListText(activeState.value.draft[key]);
}

function setListFromText(key: string, text: string) {
  const bk = bufferKey(key);
  listBuffers[bk] = text;
  activeState.value.draft[key] = parseListText(text);
}

function normalizeListOnBlur(key: string) {
  const bk = bufferKey(key);
  delete listBuffers[bk];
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
  if (blocked.value) return;
  activeState.value.draft = cloneObj(activeState.value.baseline);
  clearEditBuffers(activePluginId.value);
  unlocked.value = false;
}

function versionGuard(id: ModuleId, keys: string[]) {
  const st = states[id];
  if (id === "memory" && st.configRevision !== undefined) {
    const bases: Record<string, number> = {};
    for (const name of keys) {
      const key = name.replace(/__clear$/, "");
      const base = st.fieldRevisions[key];
      if (base !== undefined && base < st.configRevision) bases[key] = base;
    }
    return { expected_revision: st.configRevision, ...(Object.keys(bases).length ? { expected_field_revisions: bases } : {}) };
  }
  if (id === "game_wiki" && keys.includes("custom_wikis_json")) {
    return { expected_custom_wikis_json: st.baseline.custom_wikis_json ?? "[]" };
  }
  return {};
}

async function verifyWrite(
  spec: PluginConsoleSpec, prefix: string, version: number, fields: SubmittedFields, label: string, receipt?: unknown,
  verifySlots = false,
) {
  const st = states[spec.id];
  const fresh = await apiGet(`${prefix}/config`).catch(() => null);
  if (signal.aborted || version !== st.version) return;
  const { missing, readFailed, conflicts } = reconcileFields(st, fields, buffers, fresh, receipt);
  if (spec.id === "memory") {
    const revision = unwrapWorld<{ config_revision?: number }>(receipt).config_revision;
    if (typeof revision === "number") {
      // A partial save must not advance the baseline of other fields edited in another tab.
      for (const key of Object.keys(st.baseline)) st.fieldRevisions[key] ??= st.configRevision ?? revision;
      for (const { key } of fields) st.fieldRevisions[key] = revision;
      st.configRevision = revision;
    }
  }
  st.pending = missing;
  st.unlocked = hasEdits(spec.id);
  if (conflicts.length) {
    st.notice = "保存后这些字段再次变化，请核对最新值和草稿：" + conflicts.join("、");
    pushToast(st.notice, "error");
    return;
  }
  st.notice = missing.length ? "写入结果待核实，请点击刷新核对，无需重复提交。"
    : readFailed ? "回读失败，当前显示写入接口返回的配置。" : "";
  const status = st.unlocked ? "其他编辑仍未保存" : "已重新锁定";
  const issue = st.notice || (verifySlots && !slotVerified.value ? "策略槽位待核实，请重新读取。" : "");
  pushToast(`${label}。${issue || status}`, issue ? "error" : "success");
}

async function saveCurrentPlugin() {
  if (blocked.value || !unlocked.value) return;
  if (invalidJsonCount.value > 0) {
    pushToast("存在语法错误的 JSON 对象字段，请先修正后再保存", "error");
    return;
  }
  if (!diffs.value.length) {
    unlocked.value = false;
    return;
  }
  const spec = activeSpec.value;
  const st = states[spec.id];
  const prefix = resolveSpecApiPrefix(spec);
  const keys = diffs.value.map(d => d.key);
  const patch = toPlainCloneable(Object.fromEntries(keys.map(key => [key, st.draft[key]])));
  const fields = captureFields(spec.id, st, keys, secretKeySet.value, buffers);
  const version = ++st.version;
  st.saving = true;
  try {
    if (spec.id === "core" && !await confirmCoreChange({ prefix, before: st.baseline, patch, signal })) return;
    if (signal.aborted || st.version !== version) return;
    const receipt = await apiPost(`${prefix}/config`, { config: patch, ...patch, ...versionGuard(spec.id, keys) });
    if (signal.aborted || st.version !== version) return;
    void logAudit(spec.id, "console_update_config", { changed_count: keys.length, keys });
    await verifyWrite(spec, prefix, version, fields, `已保存「${spec.title}」${keys.length} 项变更`, receipt);
  } catch (err) {
    if (!signal.aborted) pushToast(`保存失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    if (version === st.version) st.saving = false;
  }
}

async function resetGroup(group?: SchemaGroup) {
  if (blocked.value || !unlocked.value) return;
  const spec = activeSpec.value;
  const st = states[spec.id];
  const prefix = resolveSpecApiPrefix(spec);
  const targetName = group ? `${spec.title} · ${group.title}` : `${spec.title} · 全部参数`;
  const keys = group ? group.items.map(item => item.key) : Object.keys(st.baseline);
  const fields = captureFields(spec.id, st, keys, secretKeySet.value, buffers);
  const action = {
    title: group ? `重置参数组：${group.title}` : `重置模块全部参数：${spec.title}`,
    target: targetName,
    message: group
      ? `确定将「${group.title}」分组下的 ${keys.length} 项配置恢复为默认值吗？包含本组的进阶项和未显示的预留项。其他组的草稿会保留。`
      : `确定将「${spec.title}」的全部配置恢复为出厂默认值吗？`,
    warning: "重置会立即生效，所选范围内的现有草稿会被替换。",
    confirmLabel: "确认重置",
    danger: true,
    highDanger: true,
  };
  const version = ++st.version;
  st.saving = true;
  try {
    const patch = Object.fromEntries(keys.filter(k => k in st.defaults).map(k => [k, st.defaults[k]]));
    const ok = spec.id === "core" ? await confirmCoreChange({ prefix, before: st.baseline, patch, action, signal })
      : await confirmAction(action, signal);
    if (!ok || signal.aborted || st.version !== version) return;
    const endpoint = spec.resetEndpointSuffix ? `${prefix}${spec.resetEndpointSuffix}` : `${prefix}/config`;
    const guardKeys = spec.id === "game_wiki" ? ["custom_wikis_json"] : keys;
    const receipt = await apiPost(endpoint, { ...spec.resetPayload(group?.id), ...versionGuard(spec.id, guardKeys) });
    if (signal.aborted || st.version !== version) return;
    void logAudit(spec.id, "console_reset_config", { group_id: group?.id || "all" });
    await verifyWrite(spec, prefix, version, fields, `已重置 ${targetName}`, receipt);
  } catch (err) {
    if (!signal.aborted) pushToast(`重置失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    if (version === st.version) st.saving = false;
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
  if (blocked.value || importing.value) return;
  const spec = activeSpec.value;
  const st = states[spec.id];
  const prefix = resolveSpecApiPrefix(spec);
  const secrets = secretKeySet.value;
  const version = ++st.version;
  st.saving = importing.value = true;
  try {
    const text = importJsonText.value;
    const parsed: unknown = JSON.parse(text);
    if (!isRecord(parsed)) throw Error("导入内容必须为 JSON 对象");
    if (typeof parsed.plugin === "string" && parsed.plugin.trim() && parsed.plugin.trim() !== spec.id) {
      throw Error("请先切换到快照所属模块再导入");
    }
    const fullBackup = "slot_selections" in parsed || "group_profiles" in parsed;
    if (fullBackup && spec.id !== "core") throw Error("请切换至群间核心后再导入核心备份");
    const backup = fullBackup ? parseBackup(text) : undefined;
    const candidate = backup ? backup.config ?? {} : ("config" in parsed ? parsed.config : parsed);
    if (!isRecord(candidate)) throw Error("导入快照中的 config 字段必须为 JSON 对象");
    const { config } = stripConfigMetaKeys(candidate);
    const patch: Record<string, unknown> = {};
    for (const [key, value] of Object.entries(config)) {
      if (key.endsWith("__clear")) continue;
      if (isSecretKey(key, secrets) && (value === "" || isMaskedPlaceholder(value))) continue;
      patch[key] = value;
    }
    const keys = Object.keys(patch).filter(key => key in st.baseline);
    const fields = captureFields(spec.id, st, keys, secrets, buffers);
    const warning = hasEdits(spec.id) ? "同名字段的现有草稿会被覆盖，其余草稿保留。" : "";
    let receipt: unknown;
    if (backup) {
      if (backup.config) backup.config = patch;
      const result = await importBackup(prefix, backup, st.baseline, warning);
      if (!result || signal.aborted) return;
      receipt = result;
      await checkImportedSlots(result.slot_selections);
    } else {
      const action = {
        title: `导入覆盖「${spec.title}」配置`,
        target: prefix,
        message: "确定用此 JSON 快照覆盖当前模块配置吗？",
        warning: "建议导入前先导出一份当前备份。" + warning,
        confirmLabel: "确认导入覆盖",
        danger: true,
        highDanger: true,
      };
      const ok = spec.id === "core" ? await confirmCoreChange({ prefix, before: st.baseline, patch, action, signal })
        : await confirmAction(action, signal);
      if (!ok || signal.aborted || st.version !== version) return;
      receipt = await apiPost(`${prefix}/config`, { config: patch, ...patch, ...versionGuard(spec.id, Object.keys(patch)) });
    }
    if (signal.aborted || st.version !== version) return;
    void logAudit(spec.id, "console_import_config", { keys: Object.keys(patch).length });
    importModalOpen.value = false;
    importJsonText.value = "";
    await verifyWrite(spec, prefix, version, fields, `已导入「${spec.title}」配置`, receipt, fullBackup);
  } catch (err) {
    const message = err instanceof SyntaxError ? "JSON 格式无效，请检查内容" : err instanceof Error ? err.message : String(err);
    if (!signal.aborted) pushToast(`导入失败：${message}`, "error");
  } finally {
    importing.value = false;
    if (version === st.version) st.saving = false;
  }
}

async function switchPlugin(id: PluginConsoleSpec["id"]) {
  if (id === activePluginId.value || importing.value) return;
  const previous = activePluginId.value;
  const st = states[previous];
  if (!st.saving && !st.pending.length && (diffs.value.length > 0 || invalidJsonCount.value > 0)) {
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
    if (!ok || activePluginId.value !== previous) return;
    cancelEdit();
  } else if (!st.saving && !st.pending.length) {
    clearEditBuffers(previous);
    st.unlocked = false;
  }
  activePluginId.value = id;
  activeGroupId.value = "common";
  showTools.value = false;
  if (position.value.tab === "__config_console__") remember({ sub: id }, true);
  if (!states[id].loaded && !states[id].loading) {
    await loadPluginConfig(id);
  }
}

watch(visiblePluginSpecs, (specs) => {
  for (const p of specs) {
    if (!states[p.id].loaded && !states[p.id].loading) {
      void loadPluginConfig(p.id);
    }
  }
});

onMounted(async () => {
  if (requested && requested !== activePluginId.value) {
    remember({sub: activePluginId.value});
    pushToast("该模块未安装，已返回群聊核心。", "info");
  }
  registerDirtyGuard(CONSOLE_DIRTY_GUARD_ID, () => PLUGIN_SPECS.some(p => states[p.id].unlocked && hasEdits(p.id)));
  void loadProviders(true);
  await Promise.all(visiblePluginSpecs.value.map((p) => loadPluginConfig(p.id)));
});

onUnmounted(() => {
  unregisterDirtyGuard(CONSOLE_DIRTY_GUARD_ID);
});
</script>

<template>
  <div class="stack">
    <div class="settings-top">
      <label class="settings-search">
        <AppIcon name="search" :size="17" />
        <input v-model="searchQuery" type="search" aria-label="搜索所有模块" placeholder="搜索所有模块，例如白名单、主动、模型或参数名" />
      </label>
      <div class="row settings-tools">
        <button type="button" class="btn btn-sm" :aria-pressed="showKeys" @click="showKeys = !showKeys">{{ showKeys ? '隐藏参数名' : '显示参数名' }}</button>
        <button type="button" class="btn btn-sm" :aria-expanded="showPreview" @click="showPreview = !showPreview">{{ showPreview ? '收起预览' : '效果预览' }}</button>
      </div>
    </div>
    <nav class="module-switch" aria-label="设置模块">
      <button v-for="p in modules" :key="p.id" type="button" :aria-pressed="p.id === activePluginId"
        :class="{active: p.id === activePluginId}" @click="switchPlugin(p.id)">
        <AppIcon :name="p.icon" :size="15" />{{ p.title }}
        <span v-if="query">{{ p.loading ? '…' : p.loaded ? p.hits : '未加载' }}</span>
      </button>
    </nav>
    <div class="settings-body" :class="{'with-preview':showPreview}">
      <aside class="settings-nav console-pane-sticky" aria-label="设置分类">
        <template v-if="!query">
          <select class="select mobile-categories" aria-label="选择设置分类" v-model="activeGroupId">
            <option value="common">常用设置（{{common.size}}）</option>
            <option value="modified">已自定义（{{modifiedCount}}）</option>
            <option v-for="g in sidebarGroups" :key="g.id" :value="g.id">{{groupTitle(g)}}（{{g.count}}）</option>
          </select>
          <button type="button" class="tree-group-btn" :class="{active:activeGroupId==='common'}" @click="chooseGroup('common')">常用设置 <span>{{common.size}}</span></button>
          <button type="button" class="tree-group-btn" :class="{active:activeGroupId==='modified'}" @click="chooseGroup('modified')">已自定义 <span>{{modifiedCount}}</span></button>
          <div class="settings-divider"></div>
          <button v-for="g in sidebarGroups" :key="g.id" type="button" class="tree-group-btn"
            :class="{active:activeGroupId===g.id}" @click="chooseGroup(g.id)">
            {{groupTitle(g)}} <span>{{g.count}}</span>
          </button>
        </template>
        <template v-else>
          <strong>跨模块搜索</strong>
          <p class="card-desc">已包含进阶设置。上方数字是各模块的匹配数，选择模块查看结果。</p>
          <button type="button" class="btn btn-sm" @click="clearSearch">清空搜索</button>
        </template>
      </aside>
      <section class="card stack settings-panel" :class="{'show-keys':showKeys || !!query}">
        <div class="row-between settings-heading">
          <h2 class="section-heading">{{catalog[activePluginId].title}}</h2>
          <div class="row">
            <button type="button" class="btn btn-sm" :aria-expanded="showTools" @click="showTools = !showTools">备份与重置</button>
            <button type="button" class="btn btn-sm" :disabled="activeState.loading || saving" aria-label="重新读取模块配置" @click="refreshActivePlugin">
              <AppIcon name="refresh" :size="13" />
            </button>
          </div>
        </div>
        <p class="card-desc">{{catalog[activePluginId].help}}</p>
        <div v-if="showTools" class="card-subtle stack">
          <p class="card-desc">导出当前模块已保存的参数，自动排除密钥。重置整个模块会影响所有分类。</p>
          <div class="row" style="flex-wrap: wrap">
            <button type="button" class="btn btn-sm" :disabled="blocked" @click="exportPluginJson">导出参数</button>
            <button type="button" class="btn btn-sm" :disabled="blocked" @click="importModalOpen = true">导入 JSON</button>
            <button v-if="activePluginId === 'core'" type="button" class="btn btn-sm" @click="navigate({tab:'core',sub:'backup'})">预设与完整备份 ↗</button>
            <button type="button" class="btn btn-sm btn-danger" :disabled="!unlocked || blocked" @click="resetGroup()">重置整个模块</button>
          </div>
        </div>
        <p class="alert" v-if="/主人|制造者|creator_accounts/i.test(query)">主人账号在 AstrBot「插件管理 → 群间 · Chat Dynamics → 配置」中维护，保存后重载核心生效。</p>
        <div v-if="activeState.notice" role="alert" class="alert alert-warn">{{ activeState.notice }}</div>
        <div v-if="activePluginId === 'core' && slotReport.length" class="stack" role="status" style="gap: 4px; overflow-wrap: anywhere">
          <strong>策略槽位导入核对</strong>
          <span v-for="line in slotReport" :key="line">{{ line }}</span>
          <span v-if="!slotVerified">请重新读取，核对已保存的选择和当前生效项。</span>
        </div>
        <SafetyLockBar
          locked-hint="解锁后可修改。保存前可核对所有分类的变更。"
          :unlocked="unlocked"
          :diffs="diffs"
          :saving="saving"
          :disabled="blocked"
          @unlock="!blocked && (unlocked = true)"
          @cancel="cancelEdit"
          @save="saveCurrentPlugin"
        />

        <div v-if="activeState.loading && !activeState.loaded" class="stack">
          <div v-for="n in 6" :key="n" class="skeleton" style="height: 62px" />
        </div>

        <div v-else-if="!activeState.loaded" class="empty-state">未能读取模块设置，请重新读取。</div>
        <div v-else-if="visibleGroups.length">
          <div class="stack" style="gap: 18px">
            <div v-for="grp in visibleGroups" :key="grp.id" class="settings-section stack" style="gap: 12px">
              <div class="row-between">
                <div>
                  <h4 class="card-title" style="font-size: 14.5px">{{ groupTitle(grp) }}</h4>
                  <p v-if="grp.description && !query && activeGroupId === grp.id" class="card-desc" style="margin-top: 2px">{{ grp.description }}</p>
                </div>
                <button
                  type="button"
                  class="btn btn-sm btn-ghost"
                  :disabled="!unlocked || blocked"
                  v-if="!query && activeGroupId === grp.id && (!grp.topics.length || grp.current === '*')"
                  @click="resetGroup(grp)"
                >
                  <AppIcon name="undo" :size="12" /> 重置整组
                </button>
              </div>

              <div class="topic-picker" v-if="grp.topics.length" aria-label="选择子分类">
                <button type="button" v-for="t in grp.topics" :key="t.title" class="btn btn-sm"
                  :aria-pressed="grp.current === t.title" @click="selectedTopic = t.title">{{t.title}} · {{t.items.length}}</button>
                <button type="button" class="btn btn-sm" :aria-pressed="grp.current === '*'" @click="selectedTopic = '*'">整组 · {{grp.count}}</button>
              </div>
              <fieldset v-for="block in grp.blocks" :key="block.title" :disabled="!unlocked || blocked" class="safety-fieldset">
              <h5 v-if="block.title && (!grp.topics.length || grp.current === '*')" class="topic-heading">{{ block.title }}</h5>
              <div class="grid-2 settings-grid">
                <template v-for="item in block.items" :key="item.key">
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
                        <span class="mono setting-key">{{ item.key }}</span>
                        <template v-if="item.hint">{{ item.hint }}</template>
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
                      <span class="mono setting-key">{{ item.key }}</span>
                      <template v-if="item.hint">{{ item.hint }}</template>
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
                      <span class="mono setting-key">{{ item.key }}</span>
                      <template v-if="item.hint">{{ item.hint }}</template>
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
                      <span class="mono setting-key">{{ item.key }}</span>
                      <template v-if="item.hint">{{ item.hint }}</template>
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
                      <span class="mono setting-key">{{ item.key }}</span>
                      <template v-if="item.hint">{{ item.hint }}</template>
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
                    <textarea
                      :value="listAsText(item.key)"
                      rows="2"
                      class="textarea"
                      :disabled="Boolean(item.planned)"
                      placeholder="每行一项，也可用逗号分隔"
                      @input="setListFromText(item.key, ($event.target as HTMLTextAreaElement).value)"
                      @blur="normalizeListOnBlur(item.key)"
                    />
                    <span class="field-hint">
                      <span class="mono setting-key">{{ item.key }}</span>
                      <template v-if="item.hint">{{ item.hint }}</template>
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
                      <span class="mono setting-key">{{ item.key }}</span>
                      <template v-if="item.hint">{{ item.hint }}</template>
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
                      <span class="mono setting-key">{{ item.key }}</span>
                      <template v-if="item.hint">{{ item.hint }}</template>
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
                      <span class="mono setting-key">{{ item.key }}</span>
                      <template v-if="item.hint">{{ item.hint }}</template>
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
                      <span class="mono setting-key">{{ item.key }}</span>
                      <template v-if="item.hint">{{ item.hint }}</template>
                    </span>
                  </div>
                </template>
              </div>
              </fieldset>
            </div>
          </div>
        </div>

        <div v-else class="empty-state">
          <AppIcon name="search" :size="24" />
          <template v-if="query">
            <span>当前模块没有匹配项。可切换到有结果的模块，或缩短关键词。</span>
            <button v-for="p in modules.filter(m => m.hits > 0)" :key="p.id" type="button" class="btn btn-sm" @click="switchPlugin(p.id)">{{p.title}} · {{p.hits}} 项</button>

          </template>
          <span v-else>当前没有自定义项。</span>
          <button type="button" class="btn btn-sm" @click="clearSearch">返回常用设置</button>
        </div>
      </section>

      <!-- RIGHT PANE: Real-Time Effect Preview Before Saving -->
      <LivePreviewPane v-if="showPreview"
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
      @close="!importing && (importModalOpen = false)"
    >
      <textarea v-model="importJsonText" :disabled="importing" class="textarea mono" rows="10" placeholder='{"config": {...}}' />
      <template #footer>
        <button class="btn" :disabled="importing" @click="importModalOpen = false">取消</button>
        <button class="btn btn-primary" :disabled="importing || !importJsonText.trim()" @click="submitImportJson">
          {{ importing ? "导入中..." : "校验并导入" }}
        </button>
      </template>
    </BaseModal>
  </div>
</template>

<style scoped>
.mobile-categories { display: none; }
.topic-picker { display: flex; flex-wrap: wrap; gap: 6px; }
.topic-picker [aria-pressed=true] { background: var(--ds-accent); color: var(--ds-accent-fg); }
.settings-top, .settings-search, .module-switch, .module-switch button {
  display: flex;
  align-items: center;
  gap: 10px;
}
.settings-top, .settings-heading { justify-content: space-between; flex-wrap: wrap; }
.settings-search {
  flex: 1 1 320px;
  background: var(--ds-surface);
  border: 1px solid var(--ds-strong);
  border-radius: var(--ds-radius-md);
  padding: 0 14px;
  color: var(--ds-muted);
  min-width: 0;
}
.settings-search:focus-within { border-color: var(--ds-accent); box-shadow: 0 0 0 2px var(--ds-accent-soft); }
.settings-search input {
  flex: 1; min-width: 0; height: 42px; font: inherit; font-size: 14px;
  color: var(--ds-text); background: transparent; border: none; outline: none;
}
.module-switch {
  flex-wrap: wrap;
  border-bottom: 1px solid var(--ds-border);
  gap: 0 12px;
}
.module-switch button {
  padding: 9px 12px 12px;
  background: transparent;
  color: var(--ds-muted);
  border: 0; border-bottom: 3px solid transparent; font: inherit;
  font-weight: 550; font-size: 14px; cursor: pointer; gap: 7px;
}
.module-switch button:hover, .settings-tools [aria-pressed=true] { background: var(--ds-accent-soft); }
.module-switch button.active { border-color: var(--ds-accent); color: var(--ds-accent); font-weight: 700; }
.module-switch button span, .settings-nav button span { font-size: 12px; font-variant-numeric: tabular-nums; }
.settings-body { display: grid; grid-template-columns: 205px minmax(0, 1fr); gap: 20px; align-items: start; }
.settings-body.with-preview { grid-template-columns: 205px minmax(0, 1fr) minmax(280px, 26%); }
.settings-body > *, .settings-grid > * { min-width: 0; overflow-wrap: anywhere; }
.settings-panel { container-type: inline-size; gap: 14px; }
.settings-nav { display: grid; gap: 4px; }
.settings-nav .tree-group-btn { font-size: 13.5px; padding: 10px; }
.settings-divider, .settings-section + .settings-section { border-top: 1px solid var(--ds-border); }
.settings-divider { margin: 6px 10px; }
.settings-section + .settings-section { padding-top: 18px; }
.settings-section > .row-between { gap: 8px; flex-wrap: wrap; }
.settings-section .card-title { color: var(--ds-accent); }
.settings-grid { gap: 14px 20px; }
.topic-heading { font-size: 13px; margin: 4px 0 10px; color: var(--ds-text-secondary); }
.settings-grid .setting-key { display: none; }
.show-keys .setting-key { display: block; font-size: 11px; color: var(--ds-accent); margin-bottom: 3px; }
.settings-panel .safety-fieldset:disabled { opacity: 1; }
@container (max-width: 610px) { .settings-grid { grid-template-columns: minmax(0,1fr); } }
@media (max-width: 1180px) {
  .settings-body.with-preview { grid-template-columns: 190px minmax(0,1fr); }
  .settings-body.with-preview > :last-child { grid-column: 2; max-height: none; position: static; }
}
@media (max-width: 800px) {
  .settings-body, .settings-body.with-preview { display: flex; flex-direction: column; gap: 12px; align-items: stretch; }
  .settings-nav { position: static; display: flex; flex-wrap: wrap; gap: 4px; max-height: none; }
  .settings-nav .tree-group-btn { display: none; }
  .mobile-categories { display: block; }
  .settings-panel :deep(.safety-lock-icon) { display: none; }
  .settings-panel :deep(.safety-lock-bar .row) { flex-wrap: wrap; }
  .settings-divider { display: none; }
  .module-switch { display: grid; grid-template-columns: repeat(3, minmax(0,1fr)); gap: 0; }
  .module-switch button { justify-content: center; font-size: 13px; padding: 9px 0; gap: 3px; }
  .module-switch button svg { display: none; }
  .settings-top { gap: 6px; }
  .settings-search input { font-size: 13px; }
}
</style>
