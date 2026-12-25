<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from "vue";
import { apiGet, apiPost } from "@/api/client";
import { confirmAction } from "@/composables/useConfirm";
import { pushToast } from "@/composables/useDynamics";

type Item = {
  id: number; persona_id: string; umo: string; status: string; revision: number; generation: number;
  depth: number; reason: string; source_reason: string; source_safe: boolean; injectable: boolean;
  quarantined: boolean; audience?: string; restricted: boolean; source_members?: number; span_hours?: number;
  positive?: number; negative?: number; outcome_negative: number;
};
type Page = { items: Item[]; cursor: number };
const props = defineProps<{ apiPrefix: string; umo: string; refresh: number }>();
const emit = defineEmits<{ changed: [] }>();
const page = ref<Page>();
const isolated = ref(false);
const busy = ref(false);
const error = ref(false);
const reasons: Record<string, string> = {
  quarantined: "人工隔离", private_source: "关联私聊", rating_conflict: "反馈判词冲突", redline: "人设红线",
  invalid_source: "来源格式异常", unavailable_source: "来源不可用", persona_mismatch: "人设不符",
  conversation_mismatch: "会话不符", recipient_mismatch: "成员不符", insufficient_support: "人数或时段不足",
  low_effectiveness: "效果偏低", sharing_off: "跨群关闭", injection_off: "注入关闭", inactive: "未启用",
  member: "限定成员", sole_source: "限定唯一来源成员",
};
const labels = { quarantine: "隔离", release: "解除隔离", promote: "确认为本群通用", revoke: "撤回通用确认" };
let seq = 0;
let abort = new AbortController();
onBeforeUnmount(() => { seq++; abort.abort(); });
async function load(cursor = 0) {
  const ticket = ++seq;
  abort.abort();
  abort = new AbortController();
  page.value = undefined;
  error.value = false;
  try {
    const res = await apiGet<Page>(props.apiPrefix + "/feedback/health", { umo: props.umo, cursor, isolated: isolated.value });
    if (seq === ticket) page.value = res;
  } catch {
    if (seq === ticket) error.value = true;
  }
}
watch(() => [props.umo, props.apiPrefix, props.refresh, isolated.value], () => load(), { immediate: true, flush: "sync" });
async function change(item: Item, action: keyof typeof labels) {
  if (busy.value || !page.value?.items.some(i => i.id === item.id)) return;
  const ticket = seq;
  const body = { umo: props.umo, lesson_umo: item.umo, persona_id: item.persona_id, lesson_id: item.id,
    revision: item.revision, generation: item.generation, action, confirm: true };
  busy.value = true;
  try {
    const ok = await confirmAction({
      title: labels[action] + "策略 #" + item.id, target: (item.umo || "所有群") + " · " + (item.persona_id || "默认人设"),
      message: action === "promote" ? "请先核实正文属于普适礼仪，且不含个人偏好、称呼或身份信息。确认仅适用于本群当前版本。"
        : "保留原策略、人工状态与版本记录。解除隔离后仍会核对来源和适用成员。",
      warning: !item.umo ? "此操作影响该跨群策略的所有会话。" : undefined,
      confirmLabel: labels[action], danger: true,
    }, abort.signal);
    if (!ok || ticket !== seq) return;
    await apiPost(props.apiPrefix + "/feedback/guard", body);
    if (ticket !== seq) return;
    emit("changed");
    await load();
  } catch {
    if (ticket === seq) pushToast("操作未完成，请刷新后核查策略来源与版本", "error");
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <details class="card-subtle">
    <summary>策略来源检查与隔离清单</summary>
    <div class="stack">
      <p class="muted">检查本群与跨群策略的来源链，仅显示编号和计数。群级经验需至少两位已知成员，反馈间隔至少一小时。允许注入仍受当轮预算与对象限制。</p>
      <div class="row">
        <label><input v-model="isolated" type="checkbox" :disabled="busy" /> 只看人工隔离</label>
        <button class="btn btn-sm" :disabled="busy" @click="load()">刷新首页</button>
      </div>
      <p v-if="error">无法读取，请确认已选择群。</p>
      <p v-else-if="!page">检查中…</p>
      <p v-else-if="!page.items.length">此范围暂无策略</p>
      <div v-for="item in page?.items" :key="item.id" class="card-subtle stack">
        <div class="row" style="flex-wrap: wrap">
          <strong>#{{ item.id }} · v{{ item.revision }}</strong>
          <span>{{ item.umo || "跨群" }} · {{ item.persona_id || "默认人设" }} · 保存状态 {{ item.status }}</span>
          <span class="badge" :class="item.injectable ? 'badge-accent' : 'badge-warn'">
            {{ item.injectable ? item.restricted ? "仅适用成员可注入" : "允许注入" : reasons[item.reason] || "禁止注入" }}
          </span>
          <span v-if="!item.source_safe">{{ item.depth > 1 ? "间接关联" : "直接关联" }} · {{ reasons[item.source_reason] || "来源不可用" }}</span>
          <span v-else>来源 {{ item.source_members }} 人 · 跨 {{ item.span_hours }} 小时 · 正向 {{ item.positive }} / 负向 {{ item.negative }} · 注入后负向 {{ item.outcome_negative }}</span>
        </div>
        <div class="row">
          <button class="btn btn-sm" :disabled="busy" @click="change(item, item.quarantined ? 'release' : 'quarantine')">{{ item.quarantined ? labels.release : labels.quarantine }}</button>
          <button v-if="item.audience === 'universal'" class="btn btn-sm" :disabled="busy" @click="change(item, 'revoke')">{{ labels.revoke }}</button>
          <button v-else-if="item.umo && item.source_safe && !item.quarantined && item.status === 'active' && (item.restricted || item.audience === 'insufficient_support')"
            class="btn btn-sm" :disabled="busy" @click="change(item, 'promote')">{{ labels.promote }}</button>
        </div>
      </div>
      <button v-if="page?.cursor" class="btn btn-sm" :disabled="busy" @click="load(page.cursor)">下一页</button>
    </div>
  </details>
</template>
