<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { apiGet, apiPost } from "@/api/client";
import { DECISION_LABEL_SPECS, DECISION_LABEL_MAP, formatDecisionAction } from "@/composables/decisionSnapshots";

type Stats = {
  total: number; reviewed: number; errors: number; coverage: number | null;
  error_rate: number | null; label_counts: Record<string, number>;
};
type Item = {
  decision_id: number; room: string; time: string; action: string;
  stratum: string; speaks: boolean; text?: string; label: string;
};
type Batch = {
  date: string; population: Stats; sample: Stats; items: Item[]; warning: string; show_content: boolean;
};
const props = defineProps<{ apiPrefix: string }>();
const path = computed(() => props.apiPrefix + "/quality-sample");
const batch = ref<Batch>();
const index = ref(0);
const current = computed(() => batch.value?.items[index.value]);
const day = ref("");
const busy = ref(false);
const opened = ref(false);
const message = ref("");
const cues: Record<string, string> = {
  target: "可能指向其他成员", miss: "被点名或判为对话对象后沉默",
  direct: "被点名后接话", interject: "未被点名时接话", silence: "未被点名时沉默",
};
const options = computed(() => DECISION_LABEL_SPECS.filter(spec =>
  ["good_reply", "wrong_target", "should_not_reply"].includes(spec.value) === current.value?.speaks
));
const percent = (value: number | null) => value === null ? "暂无" : (100 * value).toFixed(1) + "%";
let version = 0;

async function load(saved = "") {
  const request = ++version;
  busy.value = true;
  message.value = "";
  batch.value = undefined;
  try {
    const result = await apiGet<Batch>(path.value, day.value ? { date: day.value } : {});
    if (request !== version) return;
    batch.value = result;
    day.value = result.date;
    index.value = Math.max(0, result.items.findIndex(i => !i.label));
    message.value = saved;
  } catch {
    if (request === version) message.value = saved + " 抽查读取失败，请核对接管和隐私设置后刷新。";
  } finally {
    if (request === version) busy.value = false;
  }
}

function toggle(event: Event) {
  opened.value = (event.target as HTMLDetailsElement).open;
  if (opened.value) void load();
  else {
    ++version;
    batch.value = undefined;
    busy.value = false;
    message.value = "";
  }
}
watch(path, () => {
  if (opened.value) void load();
});

async function mark(label: string) {
  const item = current.value;
  if (!item || item.label || busy.value || !batch.value) return;
  const request = ++version;
  busy.value = true;
  message.value = "";
  try {
    const result = await apiPost<{ ok: boolean }>(path.value + "/label", {
      date: batch.value.date, decision_id: item.decision_id, action: item.action, label, confirmed: true,
    });
    if (!result.ok) throw new Error();
    if (request === version) await load("已确认「" + DECISION_LABEL_MAP[label]?.label + "」。");
  } catch {
    if (request === version) {
      batch.value = undefined;
      busy.value = false;
      message.value = "未能确认保存结果，请刷新核对。";
    }
  }
}
</script>

<template>
  <details class="card-subtle quality" @toggle="toggle">
    <summary>每日参与抽查 <span v-if="batch">已核 {{ batch.sample.reviewed }} / {{ batch.sample.total }}</span></summary>
    <div class="line controls">
      <label>北京时间 <input type="date" v-model="day" :disabled="busy" @change="load()" /></label>
      <button type="button" :disabled="busy" @click="load()">刷新</button>
    </div>
    <div role="status" aria-live="polite">{{ busy ? "正在处理…" : message }}</div>
    <template v-if="batch">
      <div class="line">
        <strong>抽查覆盖率 {{ percent(batch.sample.coverage) }}</strong>
        <span>人工判错 {{ batch.sample.errors }} / {{ batch.sample.reviewed }}（{{ percent(batch.sample.error_rate) }}）</span>
        <span>当天可审快照已标 {{ batch.population.reviewed }} / {{ batch.population.total }}（{{ percent(batch.population.coverage) }}）</span>
      </div>
      <p class="warning">{{ batch.warning }}</p>
      <template v-if="current">
        <div class="line muted">
          <span v-for="spec in DECISION_LABEL_SPECS" :key="spec.value">{{ spec.label }} {{ batch.sample.label_counts[spec.value] }}</span>
        </div>
        <section :aria-label="'第 ' + (index + 1) + ' 条抽查'">
          <div class="line">
            <strong>{{ cues[current.stratum] }}</strong>
            <span>{{ formatDecisionAction(current.action, current.speaks).text }}</span>
            <span class="muted">群 {{ current.room }}　{{ current.time }}　快照 #{{ current.decision_id }}</span>
          </div>
          <p v-if="current.text" class="excerpt">{{ current.text }}</p>
          <p v-else class="muted">{{ batch.show_content ? "无触发正文。" : "控制台已隐藏正文。" }}可按快照编号核对回放，证据不足请跳过。</p>
          <div v-if="current.label">已确认「{{ DECISION_LABEL_MAP[current.label]?.label }}」，如需改标请使用决策回放。</div>
          <div v-else class="line">
            <span>点击即确认</span>
            <button v-for="spec in options" :key="spec.value" type="button" class="verdict"
                    :disabled="busy" :title="spec.description" @click="mark(spec.value)">{{ spec.label }}</button>
          </div>
        </section>
        <div class="line">
          <button type="button" :disabled="busy || index === 0" @click="index--">上一条</button>
          <span>{{ index + 1 }} / {{ batch.items.length }}</span>
          <button type="button" :disabled="busy || index + 1 === batch.items.length" @click="index++">下一条</button>
          <span v-if="batch.sample.reviewed === batch.sample.total">本批已审完</span>
        </div>
      </template>
      <p v-else>当天没有符合条件的群聊快照，可切换日期查看。</p>
    </template>
  </details>
</template>

<style scoped>
.quality { padding: 10px 14px; color: var(--ds-text); font-size: 13px; font-variant-numeric: tabular-nums; line-height: 1.65; overflow-wrap: anywhere; }
summary { cursor: pointer; font-weight: 650; }
summary span { margin-inline-start: 10px; color: var(--ds-accent); }
.line { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 14px; margin-block: 8px; }
.controls { justify-content: space-between; }
button, input { background: var(--ds-surface); border: 1px solid var(--ds-strong); border-radius: 7px; min-height: 36px; padding: 4px 10px; color: inherit; font: inherit; max-width: 100%; }
button { cursor: pointer; }
button:disabled { opacity: .55; cursor: default; }
.verdict { color: var(--ds-accent); border-color: currentColor; }
button:enabled:hover { background: var(--ds-accent-soft); }
:focus-visible { outline: 2px solid var(--ds-accent); outline-offset: 2px; }
section { border-inline-start: 3px solid var(--ds-accent); padding-inline-start: 12px; }
p { margin: 6px 0; }
.warning { color: var(--ds-warning); }
.excerpt { font-size: 15px; white-space: pre-wrap; max-width: 72ch; }
@media (max-width: 540px) {
  .line { gap: 6px 9px; }
  button { min-height: 44px; }
  .verdict { flex: 1 0 auto; }
}
</style>
