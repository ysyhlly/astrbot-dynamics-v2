<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from "vue";
import { apiGet, apiPost, unwrapWorld } from "@/api/client";
import { pushToast, useDynamics } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import { computeConfigDiff, downloadTextFile, logAudit } from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import BaseModal from "@/components/BaseModal.vue";
import SafetyLockBar from "@/components/SafetyLockBar.vue";
import ProviderSelectInput from "@/components/ProviderSelectInput.vue";
import LivePreviewPane from "@/views/console/LivePreviewPane.vue";
import { detectProviderPool, loadProviders, type ProviderPool } from "@/composables/useProviders";
import { imageFieldPlaceholder } from "@/composables/visualProtocols";

interface SchemaItem {
  key: string;
  type: string;
  default?: unknown;
  label: string;
  hint?: string;
  tier?: "basic" | "advanced";
  min?: number;
  max?: number;
  step?: number;
  options?: string[];
  labels?: string[] | Record<string, string>;
  secret?: boolean;
}

interface SchemaGroup {
  id: string;
  title: string;
  description?: string;
  icon?: string;
  items: SchemaItem[];
}

interface PluginConsoleSpec {
  id: "core" | "memory" | "world" | "visual" | "steam";
  title: string;
  eyebrow: string;
  icon: string;
  apiPrefix: string;
  optional?: boolean;
  resetEndpoint?: string;
  resetPayload: (groupId?: string) => Record<string, unknown>;
}

const PLUGIN_SPECS: PluginConsoleSpec[] = [
  {
    id: "core",
    title: "对话调度核心",
    eyebrow: "CHAT DYNAMICS",
    icon: "activity",
    apiPrefix: "/api/dynamics/core",
    resetEndpoint: "/api/dynamics/core/config/reset",
    resetPayload: (groupId) => (groupId ? { group_id: groupId } : { include_profiles: false }),
  },
  {
    id: "memory",
    title: "记忆学习与群史",
    eyebrow: "MEMORY & CHRONICLE",
    icon: "brain",
    apiPrefix: "/api/dynamics/memory",
    resetPayload: (groupId) => (groupId ? { reset: true, group_id: groupId } : { reset: true }),
  },
  {
    id: "world",
    title: "世界书与视野",
    eyebrow: "WORLD & HORIZONS",
    icon: "globe",
    apiPrefix: "/api/dynamics/world",
    resetPayload: (groupId) => (groupId ? { action: "reset", group_id: groupId } : { action: "reset" }),
  },
  {
    id: "visual",
    title: "视觉工坊与表情",
    eyebrow: "VISUAL MEDIA",
    icon: "image",
    apiPrefix: "/api/dynamics/visual",
    resetPayload: (groupId) => (groupId ? { reset: true, group_id: groupId } : { reset: true }),
  },
  {
    id: "steam",
    title: "Steam 状态监控",
    eyebrow: "STEAM MONITOR",
    icon: "gamepad",
    apiPrefix: "/api/dynamics/steam",
    optional: true,
    resetPayload: (groupId) => (groupId ? { reset: true, group_id: groupId } : { reset: true }),
  },
];

const { officialTabs, plugins: installedPlugins } = useDynamics();

const visiblePluginSpecs = computed(() =>
  PLUGIN_SPECS.filter((p) => {
    if (!p.optional) return true;
    return (
      officialTabs.value.some((t) => t.tab_id === p.id) ||
      installedPlugins.value.some((pl) => pl.plugin_id === "steam_monitor" || pl.plugin_id === p.id) ||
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
  };
}

const activePluginId = ref<"core" | "memory" | "world" | "visual" | "steam">("core");
const activeGroupId = ref<string>("__all__");
const searchQuery = ref("");
const filterMode = ref<"basic" | "all" | "modified">("basic");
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

const diffs = computed(() =>
  computeConfigDiff(activeState.value.baseline, activeState.value.draft, labelMap.value),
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
} {
  const rawCfg =
    data.config && typeof data.config === "object" ? (data.config as Record<string, unknown>) : data;
  const cleanCfg: Record<string, unknown> = {};
  const secretSetFlags: Record<string, boolean> = {};
  for (const [k, v] of Object.entries(rawCfg)) {
    if (k.endsWith("_set") && typeof v === "boolean") {
      secretSetFlags[k.slice(0, -4)] = v;
      continue;
    }
    if (["schema", "groups", "defaults", "modified_keys", "total_keys", "warnings", "options", "ok"].includes(k)) {
      continue;
    }
    cleanCfg[k] = v;
  }

  let groups: SchemaGroup[] = [];
  if (Array.isArray(data.groups) && data.groups.length) {
    groups = (data.groups as SchemaGroup[]).map((g) => ({
      ...g,
      items: Array.isArray(g.items) ? g.items : [],
    }));
  } else if (data.schema && typeof data.schema === "object") {
    const schemaEntries = Object.entries(data.schema as Record<string, Record<string, unknown>>);
    groups = [
      {
        id: "general",
        title: "核心参数",
        description: "模块运行时基础配置",
        items: schemaEntries.map(([key, meta]) => ({
          key,
          type: String(meta.type || typeof cleanCfg[key] || "string"),
          default: meta.default,
          label: String(meta.description || meta.label || key),
          hint: meta.hint ? String(meta.hint) : undefined,
          tier: "basic",
          options: Array.isArray(meta.options) ? (meta.options as string[]) : undefined,
          labels: Array.isArray(meta.labels) ? (meta.labels as string[]) : undefined,
        })),
      },
    ];
  } else {
    groups = [
      {
        id: "general",
        title: "全部参数",
        items: Object.keys(cleanCfg).map((key) => ({
          key,
          type: Array.isArray(cleanCfg[key]) ? "list" : typeof cleanCfg[key],
          label: key,
          tier: "basic",
        })),
      },
    ];
  }

  for (const g of groups) {
    for (const item of g.items) {
      if (!(item.key in cleanCfg) && item.default !== undefined) {
        cleanCfg[item.key] = item.default;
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

  return { groups, config: cleanCfg, defaults, modifiedKeys, totalKeys, secretSetFlags };
}

async function loadPluginConfig(pluginId: PluginConsoleSpec["id"]) {
  const spec = PLUGIN_SPECS.find((p) => p.id === pluginId);
  if (!spec) return;
  const st = states[pluginId];
  st.loading = true;
  try {
    const raw = await apiGet(`${spec.apiPrefix}/config`);
    const unwrapped = unwrapWorld<Record<string, unknown>>(raw);
    const parsed = normalizeGroupsFromResponse(unwrapped);
    st.groups = parsed.groups;
    st.baseline = cloneObj(parsed.config);
    st.draft = cloneObj(parsed.config);
    st.defaults = cloneObj(parsed.defaults);
    st.modifiedKeys = parsed.modifiedKeys;
    st.totalKeys = parsed.totalKeys;
    st.secretSetFlags = parsed.secretSetFlags;
    st.loaded = true;
  } catch (err) {
    if (!spec.optional) {
      pushToast(`加载 ${spec.title} 配置失败：${err instanceof Error ? err.message : String(err)}`, "error");
    }
  } finally {
    st.loading = false;
  }
}

function itemMatches(item: SchemaItem): boolean {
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
    const inDraftMod = diffs.value.some((d) => d.key === item.key);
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

function groupChangedCount(g: SchemaGroup): number {
  const diffKeys = new Set(diffs.value.map((d) => d.key));
  return g.items.filter((i) => diffKeys.has(i.key) || activeState.value.modifiedKeys.includes(i.key)).length;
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
  if (item.secret) return "secret";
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

function objAsText(key: string): string {
  const v = activeState.value.draft[key];
  if (typeof v === "string") return v;
  try {
    return JSON.stringify(v ?? {}, null, 2);
  } catch {
    return "{}";
  }
}

function setObjFromText(key: string, text: string) {
  try {
    const parsed = JSON.parse(text);
    if (parsed && typeof parsed === "object") activeState.value.draft[key] = parsed;
  } catch {
    // keep previous valid object until JSON is complete
  }
}

function listAsText(key: string): string {
  const v = activeState.value.draft[key];
  return Array.isArray(v) ? v.map((x) => String(x)).join(", ") : String(v ?? "");
}

function setListFromText(key: string, text: string) {
  activeState.value.draft[key] = text
    .split(/[,，\n]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

function cancelEdit() {
  activeState.value.draft = cloneObj(activeState.value.baseline);
  unlocked.value = false;
}

async function saveCurrentPlugin() {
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
    const patch: Record<string, unknown> = {};
    for (const d of diffs.value) {
      patch[d.key] = activeState.value.draft[d.key];
    }
    await apiPost(`${spec.apiPrefix}/config`, { config: patch, ...patch });
    void logAudit(spec.id, "console_update_config", {
      changed_count: diffs.value.length,
      keys: diffs.value.map((d) => d.key),
    });
    pushToast(`已保存「${spec.title}」${diffs.value.length} 项变更并重新锁定`, "success");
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
    const endpoint = spec.resetEndpoint || `${spec.apiPrefix}/config`;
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
  const payload = {
    plugin: spec.id,
    exported_at: new Date().toISOString(),
    config: activeState.value.baseline,
  };
  downloadTextFile(
    `dynamics-${spec.id}-config-${new Date().toISOString().slice(0, 10)}.json`,
    JSON.stringify(payload, null, 2),
    "application/json;charset=utf-8",
  );
  pushToast(`已导出「${spec.title}」JSON 配置快照`, "success");
}

async function submitImportJson() {
  let parsed: Record<string, unknown>;
  try {
    parsed = JSON.parse(importJsonText.value);
  } catch {
    pushToast("JSON 格式无效，请检查内容", "error");
    return;
  }
  const spec = activeSpec.value;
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
    const cfgObj = (parsed.config && typeof parsed.config === "object" ? parsed.config : parsed) as Record<
      string,
      unknown
    >;
    await apiPost(`${spec.apiPrefix}/config`, { config: cfgObj, ...cfgObj });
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
  if (diffs.value.length > 0) {
    const ok = await confirmAction({
      title: "存在未保存的草稿变更",
      target: `${activeSpec.value.title} (${diffs.value.length} 项修改)`,
      message: "切换模块将丢弃当前未保存的草稿修改并恢复锁定，是否继续？",
      confirmLabel: "丢弃并切换",
      danger: true,
    });
    if (!ok) return;
    cancelEdit();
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

onMounted(async () => {
  void loadProviders(true);
  await Promise.all(visiblePluginSpecs.value.map((p) => loadPluginConfig(p.id)));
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
            <span class="muted mono" style="font-size: 11px">{{ activeState.groups.length }} 组</span>
          </button>
          <button
            v-for="g in activeState.groups"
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
              <span class="muted mono" style="font-size: 10.5px">{{ g.items.length }}</span>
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
              @click="
                loadProviders(true);
                loadPluginConfig(activePluginId);
              "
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
                    :style="
                      diffs.some((d) => d.key === item.key)
                        ? 'border-color: var(--ds-warning); background: var(--ds-warning-soft)'
                        : ''
                    "
                  >
                    <div style="min-width: 0">
                      <div class="row" style="gap: 5px">
                        <span class="field-label">{{ item.label }}</span>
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
                      <input v-model="activeState.draft[item.key]" type="checkbox" />
                      <span class="switch-track"><span class="switch-thumb" /></span>
                    </span>
                  </label>

                  <!-- Select -->
                  <div v-else-if="resolveControlKind(item) === 'select'" class="field">
                    <div class="row-between">
                      <label class="field-label">{{ item.label }}</label>
                      <span v-if="item.tier === 'advanced'" class="badge" style="font-size: 10px">进阶</span>
                    </div>
                    <select v-model="activeState.draft[item.key]" class="select">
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
                  <div v-else-if="resolveControlKind(item) === 'provider'" class="field">
                    <div class="row-between">
                      <label class="field-label">{{ item.label }}</label>
                      <div class="row" style="gap: 4px">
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
                      @update:model-value="(v) => (activeState.draft[item.key] = v)"
                    />
                    <span class="field-hint">
                      <span class="mono">{{ item.key }}</span>
                      <template v-if="item.hint"> · {{ item.hint }}</template>
                    </span>
                  </div>

                  <!-- Int -->
                  <div v-else-if="resolveControlKind(item) === 'int'" class="field">
                    <div class="row-between">
                      <label class="field-label">{{ item.label }}</label>
                      <span v-if="item.tier === 'advanced'" class="badge" style="font-size: 10px">进阶</span>
                    </div>
                    <input
                      v-model.number="activeState.draft[item.key]"
                      type="number"
                      :step="item.step ?? 1"
                      :min="item.min"
                      :max="item.max"
                      class="input"
                    />
                    <span class="field-hint">
                      <span class="mono">{{ item.key }}</span>
                      <template v-if="item.hint"> · {{ item.hint }}</template>
                    </span>
                  </div>

                  <!-- Float -->
                  <div v-else-if="resolveControlKind(item) === 'float'" class="field">
                    <div class="row-between">
                      <label class="field-label">{{ item.label }}</label>
                      <span v-if="item.tier === 'advanced'" class="badge" style="font-size: 10px">进阶</span>
                    </div>
                    <input
                      v-model.number="activeState.draft[item.key]"
                      type="number"
                      step="any"
                      :min="item.min"
                      :max="item.max"
                      class="input"
                    />
                    <span class="field-hint">
                      <span class="mono">{{ item.key }}</span>
                      <template v-if="item.hint"> · {{ item.hint }}</template>
                    </span>
                  </div>

                  <!-- List -->
                  <div v-else-if="resolveControlKind(item) === 'list'" class="field">
                    <div class="row-between">
                      <label class="field-label">{{ item.label }}</label>
                      <span v-if="item.tier === 'advanced'" class="badge" style="font-size: 10px">进阶</span>
                    </div>
                    <input
                      :value="listAsText(item.key)"
                      type="text"
                      class="input"
                      placeholder="多项用逗号分隔..."
                      @input="setListFromText(item.key, ($event.target as HTMLInputElement).value)"
                    />
                    <span class="field-hint">
                      <span class="mono">{{ item.key }}</span>
                      <template v-if="item.hint"> · {{ item.hint }}</template>
                    </span>
                  </div>

                  <!-- Secret -->
                  <div v-else-if="resolveControlKind(item) === 'secret'" class="field">
                    <div class="row-between">
                      <label class="field-label">{{ item.label }}</label>
                      <span v-if="activeState.secretSetFlags[item.key]" class="badge badge-accent" style="font-size: 10px">
                        已设置 · 留空保持
                      </span>
                    </div>
                    <input
                      v-model="(activeState.draft[item.key] as string)"
                      type="password"
                      autocomplete="off"
                      class="input mono"
                      placeholder="留空则保持原密钥不变"
                    />
                    <span class="field-hint">
                      <span class="mono">{{ item.key }}</span>
                      <template v-if="item.hint"> · {{ item.hint }}</template>
                    </span>
                  </div>

                  <!-- Object JSON -->
                  <div v-else-if="resolveControlKind(item) === 'object'" class="field" style="grid-column: 1 / -1">
                    <div class="row-between">
                      <label class="field-label">{{ item.label }}</label>
                      <span class="badge mono" style="font-size: 10px">JSON Object</span>
                    </div>
                    <textarea
                      :value="objAsText(item.key)"
                      class="textarea mono"
                      rows="3"
                      @change="setObjFromText(item.key, ($event.target as HTMLTextAreaElement).value)"
                    />
                    <span class="field-hint">
                      <span class="mono">{{ item.key }}</span>
                      <template v-if="item.hint"> · {{ item.hint }}</template>
                    </span>
                  </div>

                  <!-- Text -->
                  <div v-else-if="resolveControlKind(item) === 'text'" class="field" style="grid-column: 1 / -1">
                    <div class="row-between">
                      <label class="field-label">{{ item.label }}</label>
                      <span v-if="item.tier === 'advanced'" class="badge" style="font-size: 10px">进阶</span>
                    </div>
                    <textarea v-model="(activeState.draft[item.key] as string)" class="textarea" rows="3" />
                    <span class="field-hint">
                      <span class="mono">{{ item.key }}</span>
                      <template v-if="item.hint"> · {{ item.hint }}</template>
                    </span>
                  </div>

                  <!-- String -->
                  <div v-else class="field">
                    <div class="row-between">
                      <label class="field-label">{{ item.label }}</label>
                      <span v-if="item.tier === 'advanced'" class="badge" style="font-size: 10px">进阶</span>
                    </div>
                    <input
                      v-model="(activeState.draft[item.key] as string)"
                      type="text"
                      class="input"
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
        :api-prefix="activeSpec.apiPrefix"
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
