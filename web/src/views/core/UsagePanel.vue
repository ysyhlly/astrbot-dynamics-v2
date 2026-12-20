<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { apiGet, apiPost } from "@/api/client";
import { confirmAction } from "@/composables/useConfirm";
import { pushToast } from "@/composables/useDynamics";
import { registerDirtyGuard, unregisterDirtyGuard, confirmDiscardDirty } from "@/composables/useSafety";
import UsageEditor from "./UsageEditor.vue";
import UsageReport from "./UsageReport.vue";
import { makeDraft, serialize, type Policy, type Draft } from "./usagePolicy";

const props = defineProps<{ apiPrefix: string; resetVersion: number; rooms: string[] }>();
const scope = ref("");
const query = ref("");
const known = ref<string[]>([]);
const policy = ref<Policy>();
const draft = ref<Draft>();
const baseline = ref("");
const revision = ref("");
const dirty = computed(() => !!draft.value && baseline.value !== JSON.stringify(draft.value));
const rooms = computed(() => [...new Set([...known.value, ...props.rooms,
  ...Object.keys(policy.value?.settings.overrides ?? {})].filter(Boolean))]);
const loading = ref(false);
const saving = ref(false);
const error = ref("");
const endpoint = computed(() => props.apiPrefix + "/usage-policy");
let request = 0;
let disposed = false;

registerDirtyGuard("core-usage", () => dirty.value);
onBeforeUnmount(() => {
  disposed = true;
  request++;
  unregisterDirtyGuard("core-usage");
});

function reset(data: Policy) {
  revision.value = data.revision;
  draft.value = makeDraft(data.settings);
  baseline.value = JSON.stringify(draft.value);
}
function check(data: Policy, room: string) {
  if (!data?.revision || !data.settings || !data.report?.budgets?.global || data.report.umo !== room)
    throw Error("未收到对应范围的预算数据，请检查核心插件版本。");
}
async function load() {
  const seq = ++request;
  const room = scope.value;
  loading.value = true;
  error.value = "";
  try {
    const data = await apiGet<Policy>(endpoint.value, { umo: room || undefined });
    if (seq !== request) return;
    check(data, room);
    if (!room) known.value = data.report.by_umo.map(r => r.umo);
    if (!dirty.value) reset(data);
    policy.value = data;
  } catch (e) {
    if (seq === request) error.value = "今日用量加载失败。" + (e instanceof Error ? e.message : String(e));
  } finally {
    if (seq === request) loading.value = false;
  }
}
function select(room: string) {
  query.value = room.trim();
  if (scope.value === query.value) return void load();
  scope.value = query.value;
}
watch([scope, endpoint, () => props.resetVersion], load, { immediate: true });

async function discard() {
  if (policy.value && await confirmDiscardDirty("放弃预算修改")) {
    reset(policy.value);
    await load();
  }
}
async function save() {
  if (!draft.value || saving.value || !dirty.value || revision.value !== policy.value?.revision) return;
  saving.value = true;
  try {
    const settings = serialize(draft.value);
    const payload = { settings, revision: revision.value, confirm: true };
    const ok = await confirmAction({
      title: "保存后台日预算与模型价目表？",
      target: "全部会话 · " + Object.keys(settings.overrides).length + " 项单独设置 · " + settings.prices.length + " 条模型价格",
      message: "全局与每群默认限额适用于整个实例。预算立即生效，新单价只影响之后的调用。",
      warning: "达到任一限额将暂停可延后的后台任务。前台回复不受限制。",
      confirmLabel: "确认保存",
    });
    if (!ok || disposed) return;
    const result = await apiPost<Policy>(endpoint.value, payload);
    check(result, "");
    if (disposed) return;
    reset(result);
    policy.value = result;
    known.value = result.report.by_umo.map(r => r.umo);
    pushToast("预算与价目表已保存", "success");
    await load();
  } catch (e) {
    error.value = "未能确认保存结果，草稿已保留。请刷新核对版本。" + (e instanceof Error ? e.message : String(e));
    pushToast(error.value, "error");
  } finally {
    saving.value = false;
  }
}
</script>

<template>
  <section class="card stack usage" aria-label="今日用量与后台预算">
    <form class="controls" @submit.prevent="select(query)">
      <h3 class="card-title">今日用量与后台预算</h3>
      <input v-model="query" list="usage-rooms" class="input" aria-label="按会话 UMO 查询今日用量" placeholder="全部会话或输入 UMO" :disabled="saving" />
      <datalist id="usage-rooms"><option v-for="room in rooms" :key="room" :value="room" /></datalist>
      <button type="submit" class="btn" :disabled="saving">{{ query.trim() === scope ? "刷新" : "查看" }}</button>
      <button v-if="scope" type="button" class="btn" :disabled="saving" @click="select('')">全部会话</button>
    </form>
    <div role="status" aria-live="polite">
      <strong>{{ scope || "全部会话" }}</strong>
      <span v-if="loading"> · 正在读取今日用量…</span>
      <span v-else-if="policy?.report.umo === scope" class="muted"> · {{ policy.report.day }}（服务端日期）</span>
    </div>
    <div v-if="error" role="alert">{{ error }} <button class="btn" :disabled="saving" @click="load">重新读取</button></div>
    <UsageReport v-if="!loading && !error && policy?.report.umo === scope" :report="policy.report"
      :settings="policy.settings" :busy="saving" @select="select" />
    <UsageEditor v-if="draft" v-model="draft" :dirty="dirty" :scope="scope" :busy="saving || loading"
      :stale="revision !== policy?.revision" @save="save" @discard="discard" />
  </section>
</template>

<style scoped>
.usage { min-width: 0; overflow-wrap: anywhere; font-variant-numeric: tabular-nums; }
.controls { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
.controls input { flex: 1 1 180px; min-width: 0; max-width: 26rem; }
.controls h3 { margin-right: auto; }
.usage :deep(summary) { cursor: pointer; font-weight: 600; padding: 12px 0; }
.usage :deep(details) { border-top: 1px solid var(--ds-border); }
.usage :deep(:focus-visible) { outline: 2px solid var(--ds-accent); outline-offset: 2px; }
.usage :deep(p) { margin: 0; line-height: 1.65; }
[role="alert"] { color: var(--ds-danger); }
@media (max-width: 600px) {
  .controls h3 { width: 100%; }
  .usage :deep(input) { font-size: 16px; }
}
</style>
