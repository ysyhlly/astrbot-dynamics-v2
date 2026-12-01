<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { apiGet, apiPost, unwrapWorld } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import { computeConfigDiff, logAudit } from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import SafetyLockBar from "@/components/SafetyLockBar.vue";
import ProviderSelectInput from "@/components/ProviderSelectInput.vue";
import { detectProviderPool, loadProviders, type ProviderPool } from "@/composables/useProviders";

interface SchemaFieldMeta {
  description?: string;
  hint?: string;
  type?: string;
  default?: unknown;
  options?: string[];
  labels?: string[];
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

const fieldKeys = computed(() => {
  const keys = new Set<string>([...Object.keys(schema.value), ...Object.keys(draft.value)]);
  return Array.from(keys).filter((k) => !k.startsWith("_"));
});

const fieldLabels = computed(() => {
  const map: Record<string, string> = {};
  for (const k of fieldKeys.value) {
    map[k] = schema.value[k]?.description || k;
  }
  return map;
});

const diffs = computed(() => computeConfigDiff(baseline.value, draft.value, fieldLabels.value));

function cloneObj<T>(v: T): T {
  return JSON.parse(JSON.stringify(v ?? {})) as T;
}

function fieldProviderPool(key: string): ProviderPool | null {
  const meta = schema.value[key];
  const hasOpts = Boolean(meta?.options && meta.options.length > 0);
  const t = (meta?.type || "").toLowerCase();
  if (t && t !== "string" && t !== "str" && t !== "text") return null;
  return detectProviderPool(key, hasOpts);
}

function fieldType(key: string): "bool" | "int" | "float" | "select" | "provider" | "list" | "text" | "string" {
  const meta = schema.value[key];
  const val = draft.value[key];
  if (meta?.options && meta.options.length > 0) return "select";
  const t = (meta?.type || "").toLowerCase();
  if (t === "bool" || t === "boolean" || typeof val === "boolean") return "bool";
  if (t === "int" || t === "integer") return "int";
  if (t === "float" || t === "number" || typeof val === "number") return "float";
  if (t === "list" || t === "array" || Array.isArray(val)) return "list";
  if (fieldProviderPool(key)) return "provider";
  if (t === "text") return "text";
  return "string";
}

function listAsText(key: string): string {
  const v = draft.value[key];
  return Array.isArray(v) ? v.map((x) => String(x)).join(", ") : String(v ?? "");
}

function updateListFromText(key: string, text: string) {
  draft.value[key] = text
    .split(/[,，\n]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

async function loadConfig() {
  loading.value = true;
  try {
    const raw = await apiGet(`${props.apiPrefix}/config`);
    const data = unwrapWorld<{ config?: Record<string, unknown>; schema?: Record<string, SchemaFieldMeta> }>(raw);
    const cfg = data.config && typeof data.config === "object" ? data.config : (data as Record<string, unknown>);
    const cleanCfg: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(cfg)) {
      if (k === "schema" || k === "ok" || k === "warnings" || k === "defaults" || k === "options") continue;
      if (k === "image_api_key_set" || k === "image_api_key_masked") continue;
      cleanCfg[k] = v;
    }
    schema.value = data.schema && typeof data.schema === "object" ? data.schema : {};
    for (const [k, meta] of Object.entries(schema.value)) {
      if (!(k in cleanCfg) && meta.default !== undefined) {
        cleanCfg[k] = meta.default;
      }
    }
    baseline.value = cloneObj(cleanCfg);
    draft.value = cloneObj(cleanCfg);
    unlocked.value = false;
  } catch (err) {
    pushToast(`加载配置失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    loading.value = false;
  }
}

function cancelEdit() {
  draft.value = cloneObj(baseline.value);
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
    await loadConfig();
    emit("saved");
  } catch (err) {
    pushToast(`恢复默认失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    saving.value = false;
  }
}

async function saveConfig() {
  if (!diffs.value.length) {
    unlocked.value = false;
    return;
  }
  saving.value = true;
  try {
    const patch: Record<string, unknown> = {};
    for (const d of diffs.value) {
      patch[d.key] = draft.value[d.key];
    }
    await apiPost(`${props.apiPrefix}/config`, { config: patch, ...patch });
    void logAudit(props.domain, "update_config", {
      changed: diffs.value.map((d) => `${d.key}: ${d.before} -> ${d.after}`),
    });
    pushToast(`已保存 ${diffs.value.length} 项配置变更并重新锁定`, "success");
    await loadConfig();
    emit("saved");
  } catch (err) {
    pushToast(`保存配置失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    saving.value = false;
  }
}

onMounted(() => {
  void loadProviders();
  void loadConfig();
});
</script>

<template>
  <section class="card stack">
    <div class="row-between">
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
        <button type="button" class="btn btn-sm" :disabled="loading" @click="loadConfig">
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

    <div v-if="loading && !fieldKeys.length" class="grid-2">
      <div v-for="n in 6" :key="n" class="skeleton" style="height: 62px" />
    </div>

    <fieldset v-else-if="fieldKeys.length" :disabled="!unlocked" class="safety-fieldset">
      <div class="grid-2" style="gap: 12px">
        <template v-for="key in fieldKeys" :key="key">
          <!-- Boolean switch -->
          <label v-if="fieldType(key) === 'bool'" class="switch-row">
            <div style="min-width: 0">
              <div class="field-label">{{ schema[key]?.description || key }}</div>
              <div class="field-hint">
                <span class="mono">{{ key }}</span>
                <template v-if="schema[key]?.hint"> · {{ schema[key]?.hint }}</template>
              </div>
            </div>
            <span class="switch-control">
              <input v-model="draft[key]" type="checkbox" />
              <span class="switch-track"><span class="switch-thumb" /></span>
            </span>
          </label>

          <!-- Select options -->
          <div v-else-if="fieldType(key) === 'select'" class="field">
            <label class="field-label">{{ schema[key]?.description || key }}</label>
            <select v-model="draft[key]" class="select">
              <option v-for="(opt, idx) in schema[key]?.options || []" :key="opt" :value="opt">
                {{ schema[key]?.labels?.[idx] || opt }}
              </option>
            </select>
            <span class="field-hint mono">{{ key }}<template v-if="schema[key]?.hint"> · {{ schema[key]?.hint }}</template></span>
          </div>

          <!-- Provider Dropdown -->
          <div v-else-if="fieldType(key) === 'provider'" class="field">
            <label class="field-label">{{ schema[key]?.description || key }}</label>
            <ProviderSelectInput
              :model-value="draft[key]"
              :pool="fieldProviderPool(key) || 'chat'"
              @update:model-value="(v) => (draft[key] = v)"
            />
            <span class="field-hint mono">{{ key }}<template v-if="schema[key]?.hint"> · {{ schema[key]?.hint }}</template></span>
          </div>

          <!-- Integer -->
          <div v-else-if="fieldType(key) === 'int'" class="field">
            <label class="field-label">{{ schema[key]?.description || key }}</label>
            <input v-model.number="draft[key]" type="number" step="1" class="input" />
            <span class="field-hint mono">{{ key }}<template v-if="schema[key]?.hint"> · {{ schema[key]?.hint }}</template></span>
          </div>

          <!-- Float -->
          <div v-else-if="fieldType(key) === 'float'" class="field">
            <label class="field-label">{{ schema[key]?.description || key }}</label>
            <input v-model.number="draft[key]" type="number" step="any" class="input" />
            <span class="field-hint mono">{{ key }}<template v-if="schema[key]?.hint"> · {{ schema[key]?.hint }}</template></span>
          </div>

          <!-- List -->
          <div v-else-if="fieldType(key) === 'list'" class="field">
            <label class="field-label">{{ schema[key]?.description || key }}</label>
            <input
              :value="listAsText(key)"
              type="text"
              class="input"
              placeholder="逗号分隔多项..."
              @input="updateListFromText(key, ($event.target as HTMLInputElement).value)"
            />
            <span class="field-hint mono">{{ key }}<template v-if="schema[key]?.hint"> · {{ schema[key]?.hint }}</template></span>
          </div>

          <!-- Long text -->
          <div v-else-if="fieldType(key) === 'text'" class="field" style="grid-column: 1 / -1">
            <label class="field-label">{{ schema[key]?.description || key }}</label>
            <textarea v-model="(draft[key] as string)" class="textarea" rows="3" />
            <span class="field-hint mono">{{ key }}<template v-if="schema[key]?.hint"> · {{ schema[key]?.hint }}</template></span>
          </div>

          <!-- String -->
          <div v-else class="field">
            <label class="field-label">{{ schema[key]?.description || key }}</label>
            <input v-model="(draft[key] as string)" type="text" class="input" />
            <span class="field-hint mono">{{ key }}<template v-if="schema[key]?.hint"> · {{ schema[key]?.hint }}</template></span>
          </div>
        </template>
      </div>
    </fieldset>

    <div v-else class="empty-state">
      <AppIcon name="sliders" :size="22" />
      <span>暂未读取到可编辑的配置项。</span>
    </div>
  </section>
</template>
