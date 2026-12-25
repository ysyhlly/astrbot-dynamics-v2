<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from "vue";
import { apiGet, apiPost } from "@/api/client";
import { confirmAction } from "@/composables/useConfirm";
import { pushToast } from "@/composables/useDynamics";

type Signal = { id: number; persona_id: string; category: string; available: boolean; evidence: number; created_at: number };
type Page = { waiting: number; incoming: number; submitted: number; oldest: number | null; items: Signal[]; cursor: number };
const props = defineProps<{ apiPrefix: string; umo: string }>();
const emit = defineEmits<{ submitted: [id: number] }>();
const page = ref<Page>();
const busy = ref(false);
const error = ref(false);
let seq = 0;
let abort = new AbortController();
function reset() {
  seq++;
  abort.abort();
  abort = new AbortController();
}
onBeforeUnmount(reset);
async function load(cursor = 0) {
  const ticket = ++seq;
  error.value = false;
  page.value = undefined;
  try {
    const res = await apiGet<Page>(props.apiPrefix + "/reviews/signals", { umo: props.umo, cursor });
    if (ticket === seq) page.value = res;
  } catch {
    if (ticket === seq) error.value = true;
  }
}
watch(() => [props.umo, props.apiPrefix], () => { reset(); void load(); }, { immediate: true, flush: "sync" });
async function submit(item: Signal) {
  if (busy.value || !item.available || !page.value?.items.some(i => i.id === item.id)) return;
  const ticket = seq;
  const body = { umo: props.umo, persona_id: item.persona_id, signal_id: item.id, confirm: true };
  busy.value = true;
  try {
    const ok = await confirmAction({
      title: "单条提交审核", target: body.umo + " · #" + item.id, danger: false,
      message: "将此候选送入单条人工审核，保留原始证据，不会自动批准。", confirmLabel: "提交审核",
    }, abort.signal);
    if (!ok || ticket !== seq) return;
    const res = await apiPost<{ review_id: number }>(props.apiPrefix + "/reviews/signals/submit", body);
    if (ticket !== seq) return;
    emit("submitted", res.review_id);
    await load();
  } catch {
    if (ticket === seq) pushToast("提审失败，请刷新并检查来源", "error");
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <details class="card-subtle">
    <summary>弱信号聚合 · {{ page ? "等待补证 " + page.waiting + " 项" : error ? "加载失败" : "加载中…" }}</summary>
    <div class="stack">
      <p class="muted">同群、同人设、同键同义的群聊用语和表达风格积累两条不同证据后提审。明确纠正和冲突单独审核。</p>
      <p v-if="page">近 7 天收到 {{ page.incoming }} 项，对应 {{ page.submitted }} 条审核记录。
        <template v-if="page.oldest">最早待补证时间 {{ new Date(page.oldest * 1000).toLocaleString() }}</template>
      </p>
      <div v-for="item in page?.items" :key="item.id" class="row" style="flex-wrap: wrap">
        <span>#{{ item.id }} · {{ item.category === "slang" ? "群聊用语" : "表达风格" }} · {{ item.persona_id || "默认人设" }}</span>
        <span>{{ item.available ? item.evidence + " 条证据" : "来源受限" }}</span>
        <button class="btn btn-sm" :disabled="busy || !item.available" @click="submit(item)">单条提审</button>
      </div>
      <div class="row">
        <button class="btn btn-sm" :disabled="busy" @click="load()">刷新聚合首页</button>
        <button v-if="page?.cursor" class="btn btn-sm" :disabled="busy" @click="load(page.cursor)">下一页</button>
      </div>
    </div>
  </details>
</template>
