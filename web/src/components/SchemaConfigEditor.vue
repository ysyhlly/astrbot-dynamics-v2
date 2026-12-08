<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref, watch } from "vue";
import { apiGet, apiPost, unwrapWorld } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import {
  computeConfigDiff,
  confirmDiscardDirty,
  formatAuditDiffSummary,
  formatListText,
  isSecretKey,
  logAudit,
  parseListText,
  registerDirtyGuard,
  stripConfigMetaKeys,
  unregisterDirtyGuard,
} from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import SafetyLockBar from "@/components/SafetyLockBar.vue";
import ProviderSelectInput from "@/components/ProviderSelectInput.vue";
import { detectProviderPool, loadProviders, type ProviderPool } from "@/composables/useProviders";
import { imageFieldPlaceholder, resolveImageModelForProvider } from "@/composables/visualProtocols";

interface SchemaFieldMeta {
  description?: string;
  label?: string;
  hint?: string;
  type?: string;
  tier?: "basic" | "advanced";
  default?: unknown;
  options?: string[];
  labels?: string[] | Record<string, string>;
  secret?: boolean;
  planned?: boolean;
}

interface SchemaGroupSection {
  id: string;
  title: string;
  description?: string;
  keys: string[];
}

const props = defineProps<{
  apiPrefix: string;
  domain: string;
  title: string;
  subtitle?: string;
  resetBody?: Record<string, unknown>;
}>();

const emit = defineEmits<{ saved: [] }>();

const loading = ref(false);
const saving = ref(false);
const unlocked = ref(false);
const baseline = ref<Record<string, unknown>>({});
const draft = ref<Record<string, unknown>>({});
const schema = ref<Record<string, SchemaFieldMeta>>({});
const groupSections = ref<SchemaGroupSection[]>([]);
const secretSetFlags = ref<Record<string, boolean>>({});
const secretMaskedMap = ref<Record<string, string>>({});
const listBuffers = reactive<Record<string, string>>({});
const jsonBuffers = reactive<Record<string, string>>({});
const jsonErrors = reactive<Record<string, string>>({});

const searchQuery = ref("");
const filterMode = ref<"basic" | "all">("basic");
const showPlanned = ref(false);

const guardId = `schema-editor:${props.domain}:${props.apiPrefix}`;

const fieldKeys = computed(() => {
  const keys = new Set<string>([...Object.keys(schema.value), ...Object.keys(draft.value)]);
  return Array.from(keys).filter((k) => !k.startsWith("_") && !k.endsWith("__clear"));
});

const plannedCount = computed(() =>
  fieldKeys.value.filter((k) => Boolean(schema.value[k]?.planned)).length,
);

const hasTierSplit = computed(() =>
  fieldKeys.value.some((k) => schema.value[k]?.tier === "advanced"),
);

const secretKeySet = computed(() => {
  const set = new Set<string>();
  for (const [k, meta] of Object.entries(schema.value)) {
    if (meta?.secret || isSecretKey(k)) set.add(k);
  }
  for (const k of Object.keys(secretSetFlags.value)) set.add(k);
  for (const k of Object.keys(secretMaskedMap.value)) set.add(k);
  return set;
});

const fieldLabels = computed(() => {
  const map: Record<string, string> = {};
  for (const k of fieldKeys.value) {
    map[k] = schema.value[k]?.label || schema.value[k]?.description || k;
  }
  return map;
});

const invalidJsonCount = computed(() => Object.values(jsonErrors).filter(Boolean).length);

function optionLabel(key: string, opt: string, idx: number): string {
  const labels = schema.value[key]?.labels;
  if (!labels) return opt;
  if (Array.isArray(labels)) return labels[idx] || opt;
  return labels[opt] || opt;
}

const diffs = computed(() =>
  computeConfigDiff(baseline.value, draft.value, fieldLabels.value, secretKeySet.value),
);

function cloneObj<T>(v: T): T {
  return JSON.parse(JSON.stringify(v ?? {})) as T;
}

function fieldProviderPool(key: string): ProviderPool | null {
  const meta = schema.value[key];
  if (meta?.secret) return null;
  const hasOpts = Boolean(meta?.options && meta.options.length > 0);
  const t = (meta?.type || "").toLowerCase();
  if (t && t !== "string" && t !== "str" && t !== "text") return null;
  return detectProviderPool(key, hasOpts);
}

function fieldType(
  key: string,
): "bool" | "int" | "float" | "select" | "provider" | "secret" | "list" | "object" | "text" | "string" {
  const meta = schema.value[key];
  const val = draft.value[key];
  if (isSecretKey(key, secretKeySet.value)) return "secret";
  if (meta?.options && meta.options.length > 0) return "select";
  const t = (meta?.type || "").toLowerCase();
  if (t === "bool" || t === "boolean" || typeof val === "boolean") return "bool";
  if (t === "int" || t === "integer") return "int";
  if (t === "float" || t === "number" || typeof val === "number") return "float";
  if (t === "list" || t === "array" || Array.isArray(val)) return "list";
  if (t === "object" || (val !== null && typeof val === "object" && !Array.isArray(val))) return "object";
  if (fieldProviderPool(key)) return "provider";
  if (t === "text") return "text";
  return "string";
}

function keyMatchesFilter(key: string): boolean {
  const meta = schema.value[key];
  if (meta?.planned && !showPlanned.value) return false;
  const q = searchQuery.value.trim().toLowerCase();
  if (q) {
    const hay = `${key} ${fieldLabels.value[key] || ""} ${meta?.hint || ""}`.toLowerCase();
    if (!hay.includes(q)) return false;
  }
  if (hasTierSplit.value && filterMode.value === "basic") {
    return (meta?.tier || "basic") === "basic";
  }
  return true;
}

const visibleSections = computed(() => {
  const sections = groupSections.value.length
    ? groupSections.value
    : [{ id: "general", title: "全部参数", keys: fieldKeys.value }];
  return sections
    .map((sec) => ({
      ...sec,
      visibleKeys: sec.keys.filter(keyMatchesFilter),
    }))
    .filter((sec) => sec.visibleKeys.length > 0);
});

function resetEditBuffers() {
  for (const k of Object.keys(listBuffers)) delete listBuffers[k];
  for (const k of Object.keys(jsonBuffers)) delete jsonBuffers[k];
  for (const k of Object.keys(jsonErrors)) delete jsonErrors[k];
  for (const k of fieldKeys.value) {
    if (fieldType(k) === "list") {
      listBuffers[k] = formatListText(draft.value[k]);
    }
  }
}

function listInputValue(key: string): string {
  if (!(key in listBuffers)) {
    listBuffers[key] = formatListText(draft.value[key]);
  }
  return listBuffers[key];
}

function onListInput(key: string, text: string) {
  listBuffers[key] = text;
  draft.value[key] = parseListText(text);
}

function onListBlur(key: string) {
  listBuffers[key] = formatListText(draft.value[key]);
}

function objAsText(key: string): string {
  if (key in jsonBuffers) return jsonBuffers[key];
  const v = draft.value[key];
  if (typeof v === "string") return v;
  try {
    return JSON.stringify(v ?? {}, null, 2);
  } catch {
    return "{}";
  }
}

function onObjInput(key: string, text: string) {
  jsonBuffers[key] = text;
  try {
    const parsed = JSON.parse(text);
    if (parsed !== null && typeof parsed === "object" && !Array.isArray(parsed)) {
      draft.value[key] = parsed;
      delete jsonErrors[key];
    } else {
      jsonErrors[key] = "必须为合法的 JSON 对象（例如 {\"key\": \"value\"}）";
    }
  } catch (err) {
    jsonErrors[key] = `JSON 语法错误：${err instanceof Error ? err.message : String(err)}`;
  }
}

function onSelectChanged(key: string) {
  if (key === "image_provider" && "image_model" in draft.value) {
    const nextModel = resolveImageModelForProvider(draft.value.image_provider, draft.value.image_model);
    if (nextModel !== draft.value.image_model) {
      draft.value.image_model = nextModel;
    }
  }
}

function onSecretInput(key: string, val: string) {
  draft.value[key] = val;
  if (val.trim()) {
    delete draft.value[`${key}__clear`];
  }
}

function toggleClearSecret(key: string) {
  const clearKey = `${key}__clear`;
  if (draft.value[clearKey] === true) {
    delete draft.value[clearKey];
  } else {
    draft.value[key] = "";
    draft.value[clearKey] = true;
  }
}

async function loadConfig(skipConfirm = false) {
  if (!skipConfirm && unlocked.value && (diffs.value.length > 0 || invalidJsonCount.value > 0)) {
    const ok = await confirmDiscardDirty("刷新配置");
    if (!ok) return;
  }
  loading.value = true;
  try {
    const raw = await apiGet(`${props.apiPrefix}/config`);
    const data = unwrapWorld<{
      config?: Record<string, unknown>;
      schema?: Record<string, SchemaFieldMeta>;
      groups?: Array<{
        id?: string;
        title?: string;
        description?: string;
        items?: Array<SchemaFieldMeta & { key: string }>;
      }>;
    }>(raw);

    const mergedSchema: Record<string, SchemaFieldMeta> =
      data.schema && typeof data.schema === "object" ? { ...data.schema } : {};
    const detectedSecrets = new Set<string>();
    const sections: SchemaGroupSection[] = [];
    const groupedKeys = new Set<string>();

    if (Array.isArray(data.groups)) {
      for (let idx = 0; idx < data.groups.length; idx++) {
        const grp = data.groups[idx];
        const secKeys: string[] = [];
        for (const item of grp.items ?? []) {
          if (!item?.key) continue;
          if (item.secret) detectedSecrets.add(item.key);
          secKeys.push(item.key);
          groupedKeys.add(item.key);
          if (!mergedSchema[item.key]) {
            mergedSchema[item.key] = {
              description: item.label || item.description,
              label: item.label,
              hint: item.hint,
              type: item.type,
              tier: item.tier,
              default: item.default,
              options: item.options,
              labels: item.labels,
              secret: item.secret,
              planned: item.planned,
            };
          } else {
            mergedSchema[item.key] = {
              ...mergedSchema[item.key],
              label: mergedSchema[item.key].label || item.label,
              tier: mergedSchema[item.key].tier || item.tier,
              secret: Boolean(mergedSchema[item.key].secret || item.secret),
              planned: Boolean(mergedSchema[item.key].planned || item.planned),
            };
          }
        }
        if (secKeys.length) {
          sections.push({
            id: grp.id || `group-${idx}`,
            title: grp.title || `参数组 ${idx + 1}`,
            description: grp.description,
            keys: secKeys,
          });
        }
      }
    }
    for (const [k, meta] of Object.entries(mergedSchema)) {
      if (meta?.secret) detectedSecrets.add(k);
    }

    const cfg =
      data.config && typeof data.config === "object"
        ? data.config
        : (data as Record<string, unknown>);
    const stripped = stripConfigMetaKeys(cfg, detectedSecrets);
    const cleanCfg = { ...stripped.config };

    schema.value = mergedSchema;
    secretSetFlags.value = stripped.secretSetFlags;
    secretMaskedMap.value = stripped.secretMaskedMap;

    for (const [k, meta] of Object.entries(schema.value)) {
      if (!(k in cleanCfg) && meta.default !== undefined) {
        cleanCfg[k] = meta.default;
      }
      if (meta.secret || isSecretKey(k, detectedSecrets)) {
        cleanCfg[k] = "";
      }
    }

    const extraKeys = Object.keys(cleanCfg).filter(
      (k) => !k.startsWith("_") && !k.endsWith("__clear") && !groupedKeys.has(k),
    );
    if (sections.length && extraKeys.length) {
      sections.push({ id: "__other__", title: "其他参数", keys: extraKeys });
    }
    groupSections.value = sections;

    baseline.value = cloneObj(cleanCfg);
    draft.value = cloneObj(cleanCfg);
    resetEditBuffers();
    unlocked.value = false;
  } catch (err) {
    pushToast(`加载配置失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    loading.value = false;
  }
}

function cancelEdit() {
  draft.value = cloneObj(baseline.value);
  resetEditBuffers();
  unlocked.value = false;
}

async function resetDefaults() {
  if (!props.resetBody) return;
  const ok = await confirmAction({
    title: "恢复默认配置",
    target: props.title,
    message: "此操作会将当前模块的全部配置项重置为默认出厂值，已修改的自定义参数将被覆盖。",
    warning: "重置后立即生效，建议先确认关键参数。",
    confirmLabel: "确认恢复默认",
    danger: true,
    highDanger: true,
  });
  if (!ok) return;
  saving.value = true;
  try {
    await apiPost(`${props.apiPrefix}/config`, props.resetBody);
    void logAudit(props.domain, "reset_config", props.title);
    pushToast("已恢复模块默认配置并重新锁定", "success");
    await loadConfig(true);
    emit("saved");
  } catch (err) {
    pushToast(`恢复默认失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    saving.value = false;
  }
}

async function saveConfig() {
  if (invalidJsonCount.value > 0) {
    pushToast("存在语法错误的 JSON 对象字段，请先修正后再保存", "error");
    return;
  }
  if (!diffs.value.length) {
    unlocked.value = false;
    return;
  }
  saving.value = true;
  try {
    const changedCount = diffs.value.length;
    const summary = formatAuditDiffSummary(diffs.value, secretKeySet.value);
    const patch: Record<string, unknown> = {};
    for (const d of diffs.value) {
      patch[d.key] = draft.value[d.key];
    }
    await apiPost(`${props.apiPrefix}/config`, { config: patch, ...patch });
    void logAudit(props.domain, "update_config", { changed: summary });
    for (const k of Object.keys(draft.value)) {
      if (k.endsWith("__clear")) {
        const baseKey = k.slice(0, -7);
        delete draft.value[k];
        draft.value[baseKey] = "";
        secretSetFlags.value[baseKey] = false;
        delete secretMaskedMap.value[baseKey];
      } else if (secretKeySet.value.has(k) && String(draft.value[k] ?? "").trim()) {
        draft.value[k] = "";
        secretSetFlags.value[k] = true;
      }
    }
    baseline.value = cloneObj(draft.value);
    resetEditBuffers();
    unlocked.value = false;
    pushToast(`已保存 ${changedCount} 项配置变更并重新锁定`, "success");
    await loadConfig(true);
    emit("saved");
  } catch (err) {
    pushToast(`保存配置失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    saving.value = false;
  }
}

watch(
  () => props.apiPrefix,
  () => {
    void loadConfig(true);
  },
);

onMounted(() => {
  registerDirtyGuard(guardId, () => unlocked.value && (diffs.value.length > 0 || invalidJsonCount.value > 0));
  void loadProviders();
  void loadConfig(true);
});

onUnmounted(() => {
  unregisterDirtyGuard(guardId);
});
</script>

<template>
  <section class="card stack">
    <div class="row-between" style="flex-wrap: wrap; gap: 10px">
      <div>
        <h3 class="card-title">{{ title }}</h3>
        <p v-if="subtitle" class="card-desc">{{ subtitle }}</p>
      </div>
      <div class="row">
        <button
          v-if="resetBody"
          type="button"
          class="btn btn-sm btn-danger"
          :disabled="!unlocked || saving"
          @click="resetDefaults"
        >
          <AppIcon name="undo" :size="13" />
          <span>恢复默认</span>
        </button>
        <button type="button" class="btn btn-sm" :disabled="loading" @click="loadConfig()">
          <AppIcon name="refresh" :size="13" />
          <span>刷新配置</span>
        </button>
      </div>
    </div>

    <SafetyLockBar
      :unlocked="unlocked"
      :diffs="diffs"
      :saving="saving"
      @unlock="unlocked = true"
      @cancel="cancelEdit"
      @save="saveConfig"
    />

    <!-- Search & Filter Bar -->
    <div v-if="fieldKeys.length" class="row-between" style="flex-wrap: wrap; gap: 8px">
      <input
        v-model="searchQuery"
        type="text"
        class="input"
        style="flex: 1; min-width: 200px; max-width: 360px; padding: 6px 10px; font-size: 12.5px"
        placeholder="搜索参数名、中文标题或说明..."
      />
      <div class="chip-bar" style="gap: 5px">
        <template v-if="hasTierSplit">
          <button
            type="button"
            class="chip"
            style="padding: 3px 9px; font-size: 11.5px"
            :class="{ active: filterMode === 'basic' }"
            @click="filterMode = 'basic'"
          >
            仅看常用
          </button>
          <button
            type="button"
            class="chip"
            style="padding: 3px 9px; font-size: 11.5px"
            :class="{ active: filterMode === 'all' }"
            @click="filterMode = 'all'"
          >
            全部含进阶
          </button>
        </template>
        <button
          v-if="plannedCount > 0"
          type="button"
          class="chip"
          style="padding: 3px 9px; font-size: 11.5px"
          :class="{ active: showPlanned }"
          title="规划中参数当前暂未在后端生效，仅支持只读查看"
          @click="showPlanned = !showPlanned"
        >
          {{ showPlanned ? `隐藏规划中 (${plannedCount})` : `显示规划中 (${plannedCount})` }}
        </button>
      </div>
    </div>

    <div v-if="loading && !fieldKeys.length" class="grid-2">
      <div v-for="n in 6" :key="n" class="skeleton" style="height: 62px" />
    </div>

    <fieldset v-else-if="visibleSections.length" :disabled="!unlocked" class="safety-fieldset">
      <div class="stack" style="gap: 16px">
        <div v-for="sec in visibleSections" :key="sec.id" class="card-subtle stack" style="gap: 12px">
          <div v-if="visibleSections.length > 1 || sec.title !== '全部参数'" class="row-between">
            <div>
              <h4 class="card-title" style="font-size: 14px">{{ sec.title }}</h4>
              <p v-if="sec.description" class="card-desc" style="margin-top: 2px">{{ sec.description }}</p>
            </div>
            <span class="badge mono" style="font-size: 10.5px">{{ sec.visibleKeys.length }} 项</span>
          </div>

          <div class="grid-2" style="gap: 12px">
            <template v-for="key in sec.visibleKeys" :key="key">
              <!-- Boolean switch -->
              <label
                v-if="fieldType(key) === 'bool'"
                class="switch-row"
                :class="{ 'is-planned-field': schema[key]?.planned }"
              >
                <div style="min-width: 0">
                  <div class="field-label row" style="gap: 6px; flex-wrap: wrap">
                    <span>{{ fieldLabels[key] }}</span>
                    <span v-if="schema[key]?.planned" class="badge badge-warn" style="font-size: 10px" title="该参数尚在规划中，当前版本暂未在后端生效">
                      规划中 · 暂未生效
                    </span>
                  </div>
                  <div class="field-hint">
                    <span class="mono">{{ key }}</span>
                    <template v-if="schema[key]?.hint"> · {{ schema[key]?.hint }}</template>
                  </div>
                </div>
                <span class="switch-control">
                  <input v-model="draft[key]" type="checkbox" :disabled="Boolean(schema[key]?.planned)" />
                  <span class="switch-track"><span class="switch-thumb" /></span>
                </span>
              </label>

              <!-- Select options -->
              <div
                v-else-if="fieldType(key) === 'select'"
                class="field"
                :class="{ 'is-planned-field': schema[key]?.planned }"
              >
                <label class="field-label row" style="gap: 6px; flex-wrap: wrap">
                  <span>{{ fieldLabels[key] }}</span>
                  <span v-if="schema[key]?.planned" class="badge badge-warn" style="font-size: 10px" title="该参数尚在规划中，当前版本暂未在后端生效">
                    规划中 · 暂未生效
                  </span>
                </label>
                <select
                  v-model="draft[key]"
                  class="select"
                  :disabled="Boolean(schema[key]?.planned)"
                  @change="onSelectChanged(key)"
                >
                  <option v-for="(opt, idx) in schema[key]?.options || []" :key="opt" :value="opt">
                    {{ optionLabel(key, opt, idx) }}
                  </option>
                </select>
                <span class="field-hint mono">{{ key }}<template v-if="schema[key]?.hint"> · {{ schema[key]?.hint }}</template></span>
              </div>

              <!-- Secret / Masked API Key -->
              <div
                v-else-if="fieldType(key) === 'secret'"
                class="field"
                :class="{ 'is-planned-field': schema[key]?.planned }"
              >
                <div class="row-between" style="gap: 6px; flex-wrap: wrap">
                  <label class="field-label row" style="gap: 6px">
                    <span>{{ fieldLabels[key] }}</span>
                    <span v-if="schema[key]?.planned" class="badge badge-warn" style="font-size: 10px">规划中 · 暂未生效</span>
                  </label>
                  <div class="row" style="gap: 6px">
                    <span v-if="draft[`${key}__clear`] === true" class="badge badge-danger" style="font-size: 10.5px">
                      保存后清空密钥
                    </span>
                    <span v-else-if="secretSetFlags[key]" class="badge badge-accent" style="font-size: 10.5px">
                      已配置 {{ secretMaskedMap[key] ? `(${secretMaskedMap[key]})` : "" }}
                    </span>
                    <span v-else class="badge" style="font-size: 10.5px">未配置</span>
                    <button
                      v-if="secretSetFlags[key]"
                      type="button"
                      class="btn btn-sm"
                      :class="draft[`${key}__clear`] === true ? 'btn-primary' : 'btn-danger'"
                      style="padding: 2px 7px; font-size: 11px"
                      :disabled="Boolean(schema[key]?.planned)"
                      @click="toggleClearSecret(key)"
                    >
                      {{ draft[`${key}__clear`] === true ? "撤销清空" : "清空密钥" }}
                    </button>
                  </div>
                </div>
                <input
                  :value="String(draft[key] ?? '')"
                  type="password"
                  autocomplete="off"
                  class="input mono"
                  :disabled="Boolean(schema[key]?.planned) || draft[`${key}__clear`] === true"
                  :placeholder="
                    draft[`${key}__clear`] === true
                      ? '已标记保存后清空密钥'
                      : secretSetFlags[key]
                        ? '留空保持当前密钥不变，输入新值即覆盖'
                        : '请输入密钥...'
                  "
                  @input="onSecretInput(key, ($event.target as HTMLInputElement).value)"
                />
                <span class="field-hint mono">{{ key }}<template v-if="schema[key]?.hint"> · {{ schema[key]?.hint }}</template></span>
              </div>

              <!-- Provider Dropdown -->
              <div
                v-else-if="fieldType(key) === 'provider'"
                class="field"
                :class="{ 'is-planned-field': schema[key]?.planned }"
              >
                <label class="field-label row" style="gap: 6px; flex-wrap: wrap">
                  <span>{{ fieldLabels[key] }}</span>
                  <span v-if="schema[key]?.planned" class="badge badge-warn" style="font-size: 10px">规划中 · 暂未生效</span>
                </label>
                <ProviderSelectInput
                  :model-value="draft[key]"
                  :pool="fieldProviderPool(key) || 'chat'"
                  :disabled="Boolean(schema[key]?.planned)"
                  @update:model-value="(v) => (draft[key] = v)"
                />
                <span class="field-hint mono">{{ key }}<template v-if="schema[key]?.hint"> · {{ schema[key]?.hint }}</template></span>
              </div>

              <!-- Integer -->
              <div
                v-else-if="fieldType(key) === 'int'"
                class="field"
                :class="{ 'is-planned-field': schema[key]?.planned }"
              >
                <label class="field-label row" style="gap: 6px; flex-wrap: wrap">
                  <span>{{ fieldLabels[key] }}</span>
                  <span v-if="schema[key]?.planned" class="badge badge-warn" style="font-size: 10px">规划中 · 暂未生效</span>
                </label>
                <input
                  v-model.number="draft[key]"
                  type="number"
                  step="1"
                  class="input"
                  :disabled="Boolean(schema[key]?.planned)"
                />
                <span class="field-hint mono">{{ key }}<template v-if="schema[key]?.hint"> · {{ schema[key]?.hint }}</template></span>
              </div>

              <!-- Float -->
              <div
                v-else-if="fieldType(key) === 'float'"
                class="field"
                :class="{ 'is-planned-field': schema[key]?.planned }"
              >
                <label class="field-label row" style="gap: 6px; flex-wrap: wrap">
                  <span>{{ fieldLabels[key] }}</span>
                  <span v-if="schema[key]?.planned" class="badge badge-warn" style="font-size: 10px">规划中 · 暂未生效</span>
                </label>
                <input
                  v-model.number="draft[key]"
                  type="number"
                  step="any"
                  class="input"
                  :disabled="Boolean(schema[key]?.planned)"
                />
                <span class="field-hint mono">{{ key }}<template v-if="schema[key]?.hint"> · {{ schema[key]?.hint }}</template></span>
              </div>

              <!-- List -->
              <div
                v-else-if="fieldType(key) === 'list'"
                class="field"
                :class="{ 'is-planned-field': schema[key]?.planned }"
              >
                <label class="field-label row" style="gap: 6px; flex-wrap: wrap">
                  <span>{{ fieldLabels[key] }}</span>
                  <span v-if="schema[key]?.planned" class="badge badge-warn" style="font-size: 10px">规划中 · 暂未生效</span>
                </label>
                <input
                  :value="listInputValue(key)"
                  type="text"
                  class="input"
                  :disabled="Boolean(schema[key]?.planned)"
                  placeholder="逗号分隔多项..."
                  @input="onListInput(key, ($event.target as HTMLInputElement).value)"
                  @blur="onListBlur(key)"
                />
                <span class="field-hint mono">{{ key }}<template v-if="schema[key]?.hint"> · {{ schema[key]?.hint }}</template></span>
              </div>

              <!-- JSON Object -->
              <div
                v-else-if="fieldType(key) === 'object'"
                class="field"
                :class="{ 'is-planned-field': schema[key]?.planned }"
                style="grid-column: 1 / -1"
              >
                <div class="row-between" style="gap: 6px; flex-wrap: wrap">
                  <label class="field-label row" style="gap: 6px">
                    <span>{{ fieldLabels[key] }}</span>
                    <span v-if="schema[key]?.planned" class="badge badge-warn" style="font-size: 10px">规划中 · 暂未生效</span>
                  </label>
                  <span class="badge mono" style="font-size: 10px">JSON Object</span>
                </div>
                <textarea
                  :value="objAsText(key)"
                  class="textarea mono"
                  :disabled="Boolean(schema[key]?.planned)"
                  :style="jsonErrors[key] ? 'border-color: var(--ds-danger)' : ''"
                  rows="3"
                  @input="onObjInput(key, ($event.target as HTMLTextAreaElement).value)"
                />
                <span v-if="jsonErrors[key]" style="color: var(--ds-danger); font-size: 11.5px">
                  {{ jsonErrors[key] }}
                </span>
                <span class="field-hint mono">{{ key }}<template v-if="schema[key]?.hint"> · {{ schema[key]?.hint }}</template></span>
              </div>

              <!-- Long text -->
              <div
                v-else-if="fieldType(key) === 'text'"
                class="field"
                :class="{ 'is-planned-field': schema[key]?.planned }"
                style="grid-column: 1 / -1"
              >
                <label class="field-label row" style="gap: 6px; flex-wrap: wrap">
                  <span>{{ fieldLabels[key] }}</span>
                  <span v-if="schema[key]?.planned" class="badge badge-warn" style="font-size: 10px">规划中 · 暂未生效</span>
                </label>
                <textarea
                  v-model="(draft[key] as string)"
                  class="textarea"
                  :disabled="Boolean(schema[key]?.planned)"
                  rows="3"
                />
                <span class="field-hint mono">{{ key }}<template v-if="schema[key]?.hint"> · {{ schema[key]?.hint }}</template></span>
              </div>

              <!-- String -->
              <div
                v-else
                class="field"
                :class="{ 'is-planned-field': schema[key]?.planned }"
              >
                <label class="field-label row" style="gap: 6px; flex-wrap: wrap">
                  <span>{{ fieldLabels[key] }}</span>
                  <span v-if="schema[key]?.planned" class="badge badge-warn" style="font-size: 10px">规划中 · 暂未生效</span>
                </label>
                <input
                  v-model="(draft[key] as string)"
                  type="text"
                  class="input"
                  :disabled="Boolean(schema[key]?.planned)"
                  :placeholder="imageFieldPlaceholder(key, draft.image_provider)"
                />
                <span class="field-hint mono">{{ key }}<template v-if="schema[key]?.hint"> · {{ schema[key]?.hint }}</template></span>
              </div>
            </template>
          </div>
        </div>
      </div>
    </fieldset>

    <div v-else class="empty-state">
      <AppIcon name="sliders" :size="22" />
      <span>{{ fieldKeys.length ? "当前筛选条件下暂无匹配的配置项，可切换「全部含进阶」或清空搜索词。" : "暂未读取到可编辑的配置项。" }}</span>
    </div>
  </section>
</template>
