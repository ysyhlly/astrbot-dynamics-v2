<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { apiGet, apiPost } from "@/api/client";
import { confirmAction } from "@/composables/useConfirm";
import { pushToast } from "@/composables/useDynamics";

import LearningSignals from "./LearningSignals.vue";

type Group = { category: string; manual: boolean; evidence: number; ids: number[]; eligible: number[] };
type Page = { total?: number; individual?: number; oldest_days?: number; groups: Group[]; cursor: number; daily: number[] };
const props = defineProps<{ apiPrefix: string; umo: string }>();
const emit = defineEmits<{ inspect: [id: number]; changed: [] }>();
const mode = ref("pending");
const page = ref<Page>();
const busy = ref(false);
const error = ref(false);
const cursor = ref(0);
const expanded = ref(false);
const eligible = computed(() => page.value?.groups.flatMap(g => g.eligible).slice(0, 50) ?? []);
const labels: Record<string, string> = { slang: "群聊黑话", expression_style: "表达风格", preference: "偏好",
  typing_habit: "打字习惯", relationship: "关系", impression: "印象", other: "其他学习项" };
let seq = 0;
onBeforeUnmount(() => { seq++; });

async function load(after = 0) {
  const ticket = ++seq;
  page.value = undefined;
  cursor.value = after;
  expanded.value = false;
  error.value = false;
  try {
    const data = await apiGet<Page>(props.apiPrefix + "/reviews/board", {
      umo: props.umo, mode: mode.value, order: "priority", cursor: after || undefined,
    });
    if (seq !== ticket) return;
    if (!Array.isArray(data?.groups) || !Array.isArray(data.daily)) throw Error("审核工作台数据无效");
    page.value = data;
  } catch {
    if (seq === ticket) error.value = true;
  }
}
watch(() => [props.umo, props.apiPrefix, mode.value], () => load(), { immediate: true, flush: "sync" });
function submitted(id: number) {
  emit("inspect", id);
  void load();
}
async function preview(ids: number[]) {
  const action = mode.value === "archived" ? "restore" : "archive";
  const label = action === "restore" ? "恢复待审" : "归档";
  const url = props.apiPrefix + "/reviews/change";
  const ticket = seq;
  const body = { umo: props.umo, action, ids: ids.slice(0, 50) };
  busy.value = true;
  try {
    const res = await apiPost<{ token: string; ids: number[] }>(url, body);
    if (ticket !== seq || !res?.token) return;
    const ok = await confirmAction({
      title: label + "预览 · " + res.ids.length + " 条", target: body.umo,
      message: "候选编号 " + res.ids.join("、"),
      warning: "仅变更审核状态，保留原始记录，不会通过提案。预览五分钟有效。",
      confirmLabel: "确认" + label, danger: action === "archive",
    });
    if (!ok || ticket !== seq) return;
    await apiPost(url, { ...body, token: res.token, confirm: true });
    if (ticket !== seq) return;
    pushToast(label + "完成", "success");
    emit("changed");
    await load(cursor.value);
  } catch {
    pushToast("操作未完成，请刷新后重新预览", "error");
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <div class="card-subtle stack">
    <div class="row-between" style="flex-wrap: wrap">
      <strong>学习审核工作台</strong>
      <div class="row">
        <select v-model="mode" class="select" aria-label="工作台范围" :disabled="busy">
          <option value="pending">待审</option>
          <option value="expired">已满 30 天</option>
          <option value="archived">已归档</option>
        </select>
        <button class="btn btn-sm" :disabled="busy" @click="load()">刷新首页</button>
      </div>
    </div>
    <LearningSignals :api-prefix="apiPrefix" :umo="umo" @submitted="submitted" />
    <p class="muted">待审项跨页排序。先核查需单审的画像、冲突和风险项，再按去重证据数排序，每页最多 120 条。</p>
    <p v-if="page && mode === 'pending'">待审 {{ page.total }} 项 · 单审 {{ page.individual }} 项 · 最早已等待 {{ page.oldest_days }} 天</p>
    <p v-if="error" class="muted">工作台不可用，请确认已选择群并刷新。</p>
    <p v-else-if="!page" class="muted">正在整理候选…</p>
    <template v-else>
      <div v-if="page.daily.length" class="row" style="flex-wrap: wrap">
        <strong>每日精选 · 全群待审</strong>
        <button v-for="id in page.daily" :key="id" class="btn btn-sm" @click="emit('inspect', id)">查看 #{{ id }}</button>
      </div>
      <p v-if="!page.groups.length" class="muted">当前范围暂无候选</p>
      <div v-for="g in page.groups.slice(0, expanded ? 120 : 5)" :key="g.ids[0]" class="row" style="flex-wrap: wrap">
        <span class="badge">{{ labels[g.category] }}</span>
        <span>{{ g.ids.length }} 项 · {{ g.evidence }} 条证据</span>
        <span v-if="g.manual" class="badge badge-warn">仅人工</span>
        <button v-for="id in g.ids" :key="id" class="btn btn-sm" :disabled="mode === 'archived'" @click="emit('inspect', id)">#{{ id }}</button>
        <button v-if="g.eligible.length" class="btn btn-sm" :disabled="busy" @click="preview(g.eligible)">预览{{ mode === 'archived' ? '恢复' : '归档' }}本组</button>
      </div>
      <div class="row" style="flex-wrap: wrap">
        <button v-if="page.groups.length > 5" class="btn btn-sm" @click="expanded = !expanded">{{ expanded ? "收起" : "展开本页全部分组" }}</button>
        <button v-if="eligible.length" class="btn btn-sm" :disabled="busy" @click="preview(eligible)">预览{{ mode === 'archived' ? "恢复" : "过期归档" }} · {{ eligible.length }} 条</button>
        <button v-if="page.cursor" class="btn btn-sm" :disabled="busy" @click="load(page.cursor)">下一页</button>
      </div>
    </template>
  </div>
</template>
