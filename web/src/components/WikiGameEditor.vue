<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from "vue";
import { apiGet, apiPost, assertApiPayloadOk, unwrapWorld } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import BaseDrawer from "@/components/BaseDrawer.vue";

type Entry = Record<string, unknown>;
const props = defineProps<{
  action: "add" | "edit" | "extend" | "delete";
  row?: Entry;
}>();
const emit = defineEmits<{ close: []; saved: [] }>();
const controller = new AbortController();
onBeforeUnmount(() => controller.abort());
const endpoint = "/api/dynamics/wiki/config";
const builtin = props.row?.is_builtin === true;
const editing = props.action === "edit" || props.action === "delete";
const title = { add: "添加游戏", edit: "编辑游戏 Wiki", extend: "添加 Wiki", delete: "删除游戏" }[props.action];
const error = ref("");
const saving = ref(false);
const ready = ref(false);
let originalJson = "";
let entries: Entry[] = [];
let index = -1;

function sourceDraft(original: Entry = {}) {
  return {
    url: String(original.api_url || original.url || ""),
    lang: String(original.lang || "zh"),
    label: String(original.label || ""),
    pageBase: String(original.page_base || ""),
    original,
  };
}
const draft = ref({ name: "", aliases: "", steamAppid: "", sources: [sourceDraft()] });
function addSource() {
  draft.value.sources.push(sourceDraft());
}
function removeSource(at: number) {
  if (draft.value.sources.length > 1) draft.value.sources.splice(at, 1);
}

async function readConfig() {
  const response = unwrapWorld<{ config?: Entry }>(await apiGet(endpoint));
  assertApiPayloadOk(response);
  const json = response.config?.custom_wikis_json;
  if (typeof json !== "string") throw Error("未读到自定义 Wiki 配置，请刷新并检查游戏百科版本。");
  return json;
}

function isEntry(value: unknown): value is Entry {
  return !!value && typeof value === "object" && !Array.isArray(value);
}

function loadDraft() {
  const parsed: unknown = JSON.parse(originalJson || "[]");
  if (!Array.isArray(parsed) || !parsed.every(isEntry)) throw Error("自定义 Wiki 应为 JSON 对象数组。");
  entries = parsed;
  if (!props.row) return;
  const row = props.row;
  draft.value.name = String(row.name);
  const stale = "游戏列表已更新，请刷新后重试。";
  if (!editing) {
    if (entries.some(e => String(e.id || e.game_id).toLowerCase() === row.game_id)) throw Error(stale);
    return;
  }
  if (typeof row.custom_index !== "number" || !Number.isInteger(row.custom_index)) throw Error(stale);
  index = row.custom_index;
  const current = entries[index];
  if (!current) throw Error(stale);
  const id = String(current.id || current.game_id || "").trim().toLowerCase();
  if (id ? id !== row.game_id : String(current.name || "").trim() !== row.name) throw Error(stale);
  draft.value.name = String(current.name || row.name);
  draft.value.steamAppid = String(current.steam_appid || current.appid || "");
  if (Array.isArray(current.aliases)) draft.value.aliases = current.aliases.join("，");
  const sources = current.sources ?? [current];
  if (!Array.isArray(sources) || !sources.length || !sources.every(isEntry)) throw Error("请在插件设置中检查 Wiki 来源格式。");
  draft.value.sources = sources.map(sourceDraft);
}

onMounted(async () => {
  try {
    originalJson = await readConfig();
    loadDraft();
    ready.value = true;
    if (props.action === "delete") {
      const confirmed = await confirmAction({
        title: builtin ? "恢复预设" : "删除游戏",
        target: draft.value.name,
        message: builtin ? "移除该游戏的自定义 Wiki，恢复内置来源？" : "从游戏百科移除该游戏及其全部 Wiki 来源？",
        confirmLabel: builtin ? "恢复预设" : "删除游戏",
      }, controller.signal);
      if (confirmed) await save();
      else emit("close");
    }
  } catch (err) {
    error.value = err instanceof SyntaxError ? "自定义 Wiki JSON 格式错误，请在插件设置中修正。" : String(err);
    pushToast(error.value, "error");
    emit("close");
  }
});

function serializeSource(src: ReturnType<typeof sourceDraft>) {
  const value: Entry = { ...src.original, lang: src.lang };
  const url = src.url.trim();
  if (!/^https?:\/\//i.test(url)) throw Error("请填写以 https:// 或 http:// 开头的 Wiki 网址。");
  if (value.api_url) value.api_url = url;
  else value.url = url;
  if (src.pageBase.trim()) value.page_base = src.pageBase.trim();
  else delete value.page_base;
  if (src.label.trim()) value.label = src.label.trim();
  else delete value.label;
  return value;
}

function buildEntry() {
  const { name, steamAppid, aliases, sources } = draft.value;
  if (!name.trim() || !sources.length) throw Error("请填写游戏名称和至少一个 Wiki 来源。");
  const entry: Entry = { ...entries[index], name: name.trim() };
  if (!entry.id && !entry.game_id) {
    entry.id = props.row?.game_id || "custom_" + crypto.getRandomValues(new Uint32Array(2)).join("");
  }
  if (props.action === "extend") entry.include_builtin_sources = true;
  if (!builtin) {
    if (!Array.isArray(entry.aliases) || aliases !== entry.aliases.join("，")) {
      entry.aliases = [...new Set(aliases.split(/[,，、\n]/).map(a => a.trim()).filter(Boolean))];
    }
    const appid = steamAppid.trim();
    if (appid && !/^[1-9]\d*$/.test(appid)) throw Error("Steam AppID 应为正整数。");
    if (!appid) {
      delete entry.steam_appid;
      delete entry.appid;
    } else if (appid !== String(entry.steam_appid || entry.appid || "")) {
      const key = "appid" in entry && !("steam_appid" in entry) ? "appid" : "steam_appid";
      entry[key] = appid;
    }
  }
  if (!entry.sources && (entry.url || entry.api_url)) {
    const sourceKeys = ["url", "api_url", "page_base", "lang", "label", "source_id", "kind", "is_esports"];
    for (const key of sourceKeys) delete entry[key];
    for (const source of sources) {
      source.original = Object.fromEntries(Object.entries(source.original).filter(([key]) => sourceKeys.includes(key)));
    }
  }
  entry.sources = sources.map(serializeSource);
  return entry;
}

async function save() {
  if (!ready.value || saving.value || controller.signal.aborted) return;
  saving.value = true;
  error.value = "";
  try {
    const next = [...entries];
    if (props.action === "delete") next.splice(index, 1);
    else if (editing) next[index] = buildEntry();
    else next.push(buildEntry());
    const json = JSON.stringify(next);
    const result = await apiPost(endpoint, {
      config: { custom_wikis_json: json },
      expected_custom_wikis_json: originalJson,
    });
    assertApiPayloadOk(unwrapWorld(result));
    if (await readConfig() !== json) throw Error("回读结果与提交内容不一致，请刷新核对游戏列表。");
    pushToast(props.action === "delete" ? (builtin ? "已恢复预设" : "已删除游戏") : "游戏 Wiki 已保存", "success");
    emit("saved");
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err);
    pushToast(error.value, "error");
    if (props.action === "delete") emit("close");
  } finally {
    saving.value = false;
  }
}
</script>

<template>
  <BaseDrawer v-if="action !== 'delete'" :open="true" :title="title" width="560px" @close="!saving && emit('close')">
    <div v-if="!ready" class="muted">正在读取自定义 Wiki…</div>
    <form v-else id="wiki-game-editor" class="stack" :inert="saving || undefined" @submit.prevent="save">
      <template v-if="builtin">
        <h4 class="card-title">{{ draft.name }}</h4>
        <p class="card-desc">{{ action === 'extend' || entries[index]?.include_builtin_sources
          ? '优先检索你添加的 Wiki，再查内置来源。' : '该游戏使用自定义来源，可在列表中恢复预设。' }}</p>
      </template>
      <template v-else>
        <label class="field">
          <span class="field-label">游戏名称</span>
          <input v-model="draft.name" class="input" required placeholder="例如 星露谷物语" />
        </label>
        <div class="grid-2">
          <label class="field">
            <span class="field-label">识别别名（可选）</span>
            <input v-model="draft.aliases" class="input" placeholder="多个别名用逗号分隔" />
          </label>
          <label class="field">
            <span class="field-label">Steam AppID（可选）</span>
            <input v-model="draft.steamAppid" class="input" inputmode="numeric" placeholder="例如 413150" />
          </label>
        </div>
      </template>
      <div v-for="(source, at) in draft.sources" :key="at" class="card-subtle stack">
        <label class="field">
          <span class="field-label">{{ source.original.api_url ? 'MediaWiki API 网址' : 'Wiki 网址' }}</span>
          <input v-model="source.url" class="input" type="url" required placeholder="https://example.wiki.gg/zh/wiki/" />
          <span v-if="!source.original.api_url" class="field-hint">支持 BWIKI、wiki.gg、Fandom 等开放 MediaWiki 接口的站点。</span>
        </label>
        <label v-if="source.original.api_url || source.original.page_base" class="field">
          <span class="field-label">词条地址前缀（可选）</span>
          <input v-model="source.pageBase" class="input" type="url" />
        </label>
        <div class="grid-2">
          <label class="field">
            <span class="field-label">来源名称（可选）</span>
            <input v-model="source.label" class="input" placeholder="例如 中文社区 Wiki" />
          </label>
          <label class="field">
            <span class="field-label">语言</span>
            <select v-model="source.lang" class="select">
              <option value="zh">中文</option>
              <option value="en">英文</option>
              <option v-if="source.original.lang && !['zh', 'en'].includes(String(source.original.lang))" :value="source.original.lang">{{ source.original.lang }}</option>
            </select>
          </label>
        </div>
        <button v-if="draft.sources.length > 1" type="button" class="btn btn-sm" @click="removeSource(at)">移除来源</button>
      </div>
      <button type="button" class="btn" @click="addSource">添加来源</button>
      <div v-if="error" role="alert" class="alert alert-danger">{{ error }}</div>
    </form>
    <template #footer>
      <button type="button" class="btn" :disabled="saving" @click="emit('close')">取消</button>
      <button type="submit" form="wiki-game-editor" class="btn btn-primary" :disabled="!ready || saving">{{ saving ? '保存中…' : '保存' }}</button>
    </template>
  </BaseDrawer>
</template>
