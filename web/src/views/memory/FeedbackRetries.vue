<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from "vue";
import { apiGet, apiPost } from "@/api/client";
import { confirmAction } from "@/composables/useConfirm";
import { pushToast } from "@/composables/useDynamics";

type Retry = { batch: string; size: number; attempts: number; retry_at: number; code: string };
const props = defineProps<{ apiPrefix: string; umo: string; refresh: number }>();
const rows = ref<Retry[]>([]);
const failureLabel: Record<string, string> = {
  provider: "模型服务未就绪或请求失败", timeout: "模型响应超时", truncated: "模型输出被截断",
  invalid_output: "格式或证据校验未通过", write: "写入已回滚",
};
const error = ref(false);
let seq = 0;
onBeforeUnmount(() => { seq++; });
async function load() {
  const ticket = ++seq;
  rows.value = [];
  error.value = false;
  try {
    const res = await apiGet<{ items: Retry[] }>(props.apiPrefix + "/feedback/retries", { umo: props.umo });
    if (ticket === seq) rows.value = res?.items ?? [];
  } catch {
    if (ticket === seq) error.value = true;
  }
}
watch(() => [props.umo, props.refresh], load, { immediate: true });
async function resume(row: Retry) {
  const umo = props.umo;
  const ticket = seq;
  const ok = await confirmAction({ title: "解除提炼暂停", target: umo,
    message: "将重置该批次失败计数。符合样本门槛后再调度，不会立即调用模型。", confirmLabel: "解除暂停" });
  if (!ok || ticket !== seq || umo !== props.umo) return;
  try {
    await apiPost(props.apiPrefix + "/feedback/resume", { umo, batch: row.batch, confirm: true });
    pushToast("已解除暂停", "success");
  } catch {
    pushToast("批次可能已变化，请重新核对", "error");
  }
  await load();
}
</script>

<template>
  <section v-if="rows.length || error" class="card stack">
    <div class="row-between">
      <strong>提炼失败批次</strong>
      <button class="btn btn-sm" @click="load">刷新</button>
    </div>
    <p v-if="error" class="muted">暂时无法查询提炼状态</p>
    <div v-for="row in rows" :key="row.batch + row.attempts" class="row" style="flex-wrap: wrap">
      <span class="badge mono">#{{ row.batch.slice(0, 8) }}</span>
      <span>{{ row.size }} 条 · 失败 {{ row.attempts }} 次 · {{ failureLabel[row.code] ?? row.code }}</span>
      <span class="badge badge-warn">{{ row.attempts >= 4 ? "已隔离" : "最早重试 " + new Date(row.retry_at * 1000).toLocaleString() }}</span>
      <button class="btn btn-sm" @click="resume(row)">解除暂停</button>
    </div>
  </section>
</template>
