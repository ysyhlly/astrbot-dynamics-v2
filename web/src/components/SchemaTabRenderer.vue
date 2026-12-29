<script setup lang="ts">
import { onMounted, reactive, ref, watch } from "vue";
import { openSettings } from "@/composables/consoleNavigation";
import { apiGet, apiRequest, unwrapWorld } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import AppIcon from "@/components/AppIcon.vue";
import WikiGameEditor from "@/components/WikiGameEditor.vue";
import type {
  SchemaActionButton,
  SchemaFormField,
  SchemaFormSection,
  SchemaTabDocument,
  TabSpec,
} from "@/types/sdk";

const props = defineProps<{ tab: TabSpec; isOfficial?: boolean }>();

const loading = ref(false);
const sectionData = reactive<Record<string, unknown>>({});
const sectionErrors = reactive<Record<string, string>>({});
const formModels = reactive<Record<string, Record<string, unknown>>>({});
const busyIds = reactive<Record<string, boolean>>({});
const wikiEditor = ref<InstanceType<typeof WikiGameEditor>["$props"] | null>(null);

function getSchema(): SchemaTabDocument {
  const schema = props.tab.schema ?? { title: props.tab.title, sections: [] };
  if (!isWiki()) return schema;
  return { ...schema, sections: schema.sections.filter(s =>
    !(s.type === "form" && s.endpoint === "/api/dynamics/wiki/config")) };
}

function isWiki() {
  return props.isOfficial && props.tab.plugin_id === "game_wiki" && props.tab.tab_id === "game_wiki";
}

function wikiSupported() {
  const payload = sectionData.games;
  if (!payload || typeof payload !== "object") return false;
  if ((payload as Record<string, unknown>).supports_custom_wikis !== true) return false;
  const rows = readTableRows("games");
  return rows.every(row => typeof row.is_builtin === "boolean" && typeof row.is_custom === "boolean");
}

function wikiWarnings(): string[] {
  const payload = sectionData.games as { warnings?: unknown } | undefined;
  return Array.isArray(payload?.warnings) ? payload.warnings.filter(item => typeof item === "string") : [];
}

function wikiSaved() {
  wikiEditor.value = null;
  void loadAllSections();
}

function validateSchemaEndpoint(endpoint: string): string {
  const raw = (endpoint || "").trim();
  if (!raw) {
    throw new Error("声明式区块缺少 endpoint 字段。");
  }
  if (/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(raw) || raw.startsWith("//")) {
    throw new Error(`已拦截绝对或跨域接口地址：${raw}`);
  }
  if (raw.includes("..")) {
    throw new Error(`已拦截非法路径穿越地址：${raw}`);
  }
  const prefix = (props.tab.api_prefix || "").trim().replace(/\/+$/, "");
  if (!prefix || !prefix.startsWith("/api/dynamics/")) {
    throw new Error(`扩展标签 '${props.tab.tab_id}' 缺少合法的 '/api/dynamics/*' api_prefix。`);
  }
  const cleanPath = raw.split("?")[0];
  if (cleanPath !== prefix && !cleanPath.startsWith(`${prefix}/`)) {
    throw new Error(`已拦截越权接口 '${raw}'（必须以 '${prefix}/' 开头）。`);
  }
  return raw;
}

function normalizeOptions(
  opts?: SchemaFormField["options"],
): Array<{ label: string; value: string }> {
  if (!opts) return [];
  return opts.map((o) => (typeof o === "string" ? { label: o, value: o } : o));
}

function initFormDefaults(sec: SchemaFormSection, loaded?: Record<string, unknown>) {
  const model: Record<string, unknown> = {};
  for (const field of sec.fields) {
    if (loaded && field.name in loaded) {
      model[field.name] = loaded[field.name];
    } else if (field.default !== undefined) {
      model[field.name] = field.default;
    } else if (field.type === "boolean") {
      model[field.name] = false;
    } else if (field.type === "number") {
      model[field.name] = 0;
    } else {
      model[field.name] = "";
    }
  }
  formModels[sec.id] = model;
}

function readCardValue(secId: string, key: string): string {
  const obj = sectionData[secId];
  if (!obj || typeof obj !== "object") return "—";
  const val = (obj as Record<string, unknown>)[key];
  if (val === undefined || val === null) return "—";
  return typeof val === "object" ? JSON.stringify(val) : String(val);
}

function readTableRows(secId: string, itemsKey?: string): Record<string, unknown>[] {
  const raw = sectionData[secId];
  if (Array.isArray(raw)) return raw as Record<string, unknown>[];
  if (raw && typeof raw === "object") {
    const rec = raw as Record<string, unknown>;
    const key = itemsKey || "items";
    if (Array.isArray(rec[key])) return rec[key] as Record<string, unknown>[];
  }
  return [];
}

async function loadAllSections() {
  loading.value = true;
  const schema = getSchema();
  await Promise.all(
    schema.sections.map(async (sec) => {
      sectionErrors[sec.id] = "";
      if (sec.type === "actions") return;
      try {
        const endpoint = validateSchemaEndpoint(sec.endpoint);
        const res = await apiGet<unknown>(endpoint);
        const unwrapped = unwrapWorld<Record<string, unknown>>(res);
        sectionData[sec.id] = unwrapped;
        if (sec.type === "form") {
          const rec =
            unwrapped && typeof unwrapped === "object"
              ? ((unwrapped.config && typeof unwrapped.config === "object"
                  ? unwrapped.config
                  : unwrapped.values && typeof unwrapped.values === "object"
                    ? unwrapped.values
                    : unwrapped) as Record<string, unknown>)
              : undefined;
          initFormDefaults(sec, rec);
        }
      } catch (err) {
        sectionErrors[sec.id] = err instanceof Error ? err.message : String(err);
        if (sec.type === "form" && !formModels[sec.id]) {
          initFormDefaults(sec);
        }
      }
    }),
  );
  loading.value = false;
}

async function submitForm(sec: SchemaFormSection) {
  busyIds[sec.id] = true;
  try {
    const endpoint = validateSchemaEndpoint(sec.endpoint);
    await apiRequest(endpoint, {
      method: sec.submit_method || "POST",
      body: { ...(formModels[sec.id] ?? {}) },
    });
    pushToast(`${sec.title || "配置"}已保存`, "success");
    await loadAllSections();
  } catch (err) {
    pushToast(`提交失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    busyIds[sec.id] = false;
  }
}

async function runAction(secId: string, btn: SchemaActionButton) {
  if (btn.confirm) {
    const ok = await confirmAction({
      title: `确认执行：${btn.label}`,
      target: props.tab.title,
      message: btn.confirm,
      confirmLabel: btn.label,
      danger: btn.variant === "danger",
    });
    if (!ok) return;
  }
  const key = `${secId}:${btn.label}`;
  busyIds[key] = true;
  try {
    const endpoint = validateSchemaEndpoint(btn.endpoint);
    const res = await apiRequest<{ message?: string }>(endpoint, {
      method: btn.method || "POST",
      body: btn.payload,
    });
    const msg =
      res && typeof res === "object" && "message" in res && res.message
        ? String(res.message)
        : `已完成操作：${btn.label}`;
    pushToast(msg, "success");
    await loadAllSections();
  } catch (err) {
    pushToast(`${btn.label}执行失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    busyIds[key] = false;
  }
}

function formatCellValue(val: unknown): string {
  if (val === undefined || val === null || val === "") return "—";
  if (typeof val === "boolean") return val ? "是" : "否";
  if (Array.isArray(val)) {
    if (!val.length) return "[]";
    return val
      .map((item) => (item !== null && typeof item === "object" ? JSON.stringify(item) : String(item)))
      .join(", ");
  }
  if (typeof val === "object") {
    try {
      return JSON.stringify(val);
    } catch {
      return String(val);
    }
  }
  return String(val);
}

function resetTabState() {
  wikiEditor.value = null;
  for (const k of Object.keys(sectionData)) delete sectionData[k];
  for (const k of Object.keys(sectionErrors)) delete sectionErrors[k];
  for (const k of Object.keys(formModels)) delete formModels[k];
  for (const k of Object.keys(busyIds)) delete busyIds[k];
}

watch(
  () => props.tab.tab_id,
  () => {
    resetTabState();
    void loadAllSections();
  },
);

onMounted(loadAllSections);
</script>

<template>
  <div class="stack">
    <div class="row-between">
      <div>
        <div class="row">
          <h2 class="section-heading">{{ getSchema().title || tab.title }}</h2>
          <span class="badge" :class="isOfficial ? 'badge-accent' : 'badge-info'">
            <AppIcon :name="isOfficial ? (tab.icon || 'book') : 'puzzle'" :size="12" />
            {{ isOfficial ? "官方模块 · 声明式面板" : "声明式扩展页" }}
          </span>
          <span class="badge mono">{{ tab.plugin_id }}</span>
        </div>
        <p v-if="getSchema().description" class="card-desc">{{ getSchema().description }}</p>
      </div>
      <button class="btn" :disabled="loading" @click="loadAllSections">
        <AppIcon name="refresh" :size="14" />
        <span>{{ loading ? "刷新中..." : "刷新" }}</span>
      </button>
    </div>

    <button v-if="isWiki()" type="button" class="btn" @click="openSettings('game_wiki')">前往插件设置调整检索与缓存 ↗</button>
    <div v-if="!getSchema().sections.length" class="empty-state">
      <AppIcon name="puzzle" :size="24" />
      <span>该扩展注册了声明式标签页，但尚未定义任何展示区块。</span>
    </div>

    <template v-for="sec in getSchema().sections" :key="sec.id">
      <!-- Cards Section -->
      <section v-if="sec.type === 'cards'" class="stack">
        <div class="row-between">
          <h3 class="card-title">{{ sec.title || "运行指标" }}</h3>
          <span v-if="sectionErrors[sec.id]" class="badge badge-danger">{{ sectionErrors[sec.id] }}</span>
        </div>
        <div class="grid-3">
          <div v-for="f in sec.fields" :key="f.key" class="kpi-card">
            <div class="stat-label">{{ f.label }}</div>
            <div class="stat-value">
              {{ readCardValue(sec.id, f.key) }}
              <span v-if="f.unit" class="muted" style="font-size: 13px; font-weight: 500">{{ f.unit }}</span>
            </div>
          </div>
        </div>
      </section>

      <!-- Table Section -->
      <section v-else-if="sec.type === 'table'" class="card">
        <div class="card-header">
          <div>
            <h3 class="card-title">{{ sec.title || "数据列表" }}</h3>
            <p v-if="sec.description" class="card-desc">{{ sec.description }}</p>
          </div>
          <div class="row">
            <button v-if="isWiki() && sec.id === 'games'" type="button" class="btn btn-sm btn-primary"
              :disabled="loading || !wikiSupported() || !!wikiEditor" @click="wikiEditor = { action: 'add' }">添加游戏</button>
            <span class="badge">{{ readTableRows(sec.id, sec.items_key).length }} 条</span>
          </div>
        </div>
        <div v-if="isWiki() && sec.id === 'games' && !loading && !sectionErrors[sec.id] && wikiWarnings().length" class="alert alert-warn">
          <div>
            <p v-for="(warning, index) in wikiWarnings()" :key="index">{{ warning }}</p>
            <button type="button" class="btn btn-sm" @click="openSettings('game_wiki')">前往高级设置修正 Wiki 列表</button>
          </div>
        </div>
        <p v-if="isWiki() && sec.id === 'games' && !loading && !sectionErrors[sec.id] && !wikiSupported()" class="alert alert-warn">
          请更新游戏百科插件以启用自定义 Wiki 管理。
        </p>
        <div v-if="sectionErrors[sec.id]" class="alert alert-danger">{{ sectionErrors[sec.id] }}</div>
        <div v-else-if="readTableRows(sec.id, sec.items_key).length" class="table-wrap">
          <table class="data-table" :class="{ 'wiki-table': isWiki() && sec.id === 'games' }">
            <thead>
              <tr>
                <th v-for="col in sec.columns" :key="col.key">{{ col.label }}</th>
                <th v-if="isWiki() && sec.id === 'games' && wikiSupported()">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(row, idx) in readTableRows(sec.id, sec.items_key)" :key="idx">
                <td v-for="col in sec.columns" :key="col.key" :data-label="col.label">
                  {{ formatCellValue(row[col.key]) }}
                </td>
                <td v-if="isWiki() && sec.id === 'games' && wikiSupported()" data-label="操作">
                  <div v-if="row.is_custom" class="row">
                    <button type="button" class="btn btn-sm" :disabled="loading || !!wikiEditor" @click="wikiEditor = { action: 'edit', row }">编辑</button>
                    <button type="button" class="btn btn-sm btn-ghost" :disabled="loading || !!wikiEditor" @click="wikiEditor = { action: 'delete', row }">
                      {{ row.is_builtin ? '恢复预设' : '删除' }}
                    </button>
                  </div>
                  <button v-else type="button" class="btn btn-sm" :disabled="loading || !!wikiEditor" @click="wikiEditor = { action: 'extend', row }">添加 Wiki</button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-else class="empty-state">暂无记录。</div>
      </section>

      <!-- Form Section -->
      <section v-else-if="sec.type === 'form'" class="card">
        <div class="card-header">
          <div>
            <h3 class="card-title">{{ sec.title || "参数配置" }}</h3>
            <p v-if="sec.description" class="card-desc">{{ sec.description }}</p>
          </div>
        </div>
        <div v-if="sectionErrors[sec.id]" class="alert alert-warn" style="margin-bottom: 12px">
          未能读取当前配置值（{{ sectionErrors[sec.id] }}），已展示 Schema 默认值。
        </div>
        <form v-if="formModels[sec.id]" class="stack" @submit.prevent="submitForm(sec)">
          <div class="grid-2">
            <template v-for="f in sec.fields" :key="f.name">
              <label v-if="f.type === 'boolean'" class="switch-row">
                <div>
                  <div style="font-weight: 600; font-size: 13px">{{ f.label }}</div>
                  <div v-if="f.help" class="muted" style="font-size: 11px">{{ f.help }}</div>
                </div>
                <span class="switch-control">
                  <input v-model="formModels[sec.id][f.name]" type="checkbox" />
                  <span class="switch-track"><span class="switch-thumb" /></span>
                </span>
              </label>
              <label v-else class="field">
                <span class="field-label">{{ f.label }}</span>
                <select
                  v-if="f.type === 'select'"
                  v-model="formModels[sec.id][f.name]"
                  class="select"
                >
                  <option
                    v-for="opt in normalizeOptions(f.options)"
                    :key="opt.value"
                    :value="opt.value"
                  >
                    {{ opt.label }}
                  </option>
                </select>
                <textarea
                  v-else-if="f.type === 'textarea'"
                  v-model="formModels[sec.id][f.name] as string"
                  :placeholder="f.placeholder"
                  class="textarea"
                />
                <input
                  v-else-if="f.type === 'number'"
                  v-model.number="formModels[sec.id][f.name]"
                  type="number"
                  step="any"
                  :placeholder="f.placeholder"
                  :required="f.required"
                  class="input"
                />
                <input
                  v-else
                  v-model="formModels[sec.id][f.name] as string"
                  :type="f.type === 'password' ? 'password' : 'text'"
                  :placeholder="f.placeholder"
                  :required="f.required"
                  class="input"
                />
                <span v-if="f.help" class="field-hint">{{ f.help }}</span>
              </label>
            </template>
          </div>
          <div class="row">
            <button type="submit" class="btn btn-primary" :disabled="busyIds[sec.id]">
              <AppIcon name="check" :size="15" />
              <span>{{ busyIds[sec.id] ? "保存中..." : "保存配置" }}</span>
            </button>
          </div>
        </form>
      </section>

      <!-- Actions Section -->
      <section v-else-if="sec.type === 'actions'" class="card">
        <div class="card-header">
          <div>
            <h3 class="card-title">{{ sec.title || "快捷操作" }}</h3>
            <p v-if="sec.description" class="card-desc">{{ sec.description }}</p>
          </div>
        </div>
        <div class="row">
          <button
            v-for="btn in sec.buttons"
            :key="btn.label"
            class="btn"
            :class="{
              'btn-primary': btn.variant === 'primary',
              'btn-danger': btn.variant === 'danger',
            }"
            :disabled="busyIds[`${sec.id}:${btn.label}`]"
            @click="runAction(sec.id, btn)"
          >
            {{ busyIds[`${sec.id}:${btn.label}`] ? "执行中..." : btn.label }}
          </button>
        </div>
      </section>
    </template>
  </div>
  <WikiGameEditor v-if="isWiki() && wikiEditor" v-bind="wikiEditor" @close="wikiEditor = null" @saved="wikiSaved" />
</template>

<style scoped>
@media (max-width: 680px) {
  .wiki-table, .wiki-table tbody, .wiki-table tr { display: block; }
  .wiki-table thead { position: absolute; clip-path: inset(50%); width: 1px; overflow: hidden; }
  .wiki-table tr { padding: 10px 0; border-bottom: 1px solid var(--ds-border); }
  .wiki-table tr:last-child { border-bottom: 0; }
  .wiki-table td {
    display: grid;
    grid-template-columns: minmax(68px, 28%) minmax(0, 1fr);
    gap: 8px;
    padding: 4px 0;
    align-items: baseline;
    justify-items: start;
    overflow-wrap: anywhere;
    border-bottom: 0;
  }
  .wiki-table td::before { content: attr(data-label); color: var(--ds-muted); }
  .wiki-table .row { flex-wrap: wrap; }
}
</style>
