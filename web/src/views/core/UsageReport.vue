<script setup lang="ts">
import { computed } from "vue";
import { channels, lane, money, numberText as num, place, states, type Policy } from "./usagePolicy";

const props = defineProps<{ report: Policy["report"]; settings: Policy["settings"]; busy: boolean }>();
defineEmits<{ select: [room: string] }>();
const s = computed(() => props.report.summary);
const budgets = computed(() => {
  const { global, umo } = props.report.budgets;
  const own = Object.prototype.hasOwnProperty.call(props.settings.overrides, props.report.umo);
  return [{ label: "全局后台", b: global }, ...(umo ? [{ label: own ? "本会话后台 · 单独设置" : "本会话后台 · 默认", b: umo }] : [])];
});
const groups = computed(() => [...props.report.by_umo].sort((a,b) =>
  (b.budget?.ratio ?? 0) - (a.budget?.ratio ?? 0) || b.total_tokens - a.total_tokens));
const restricted = computed(() => groups.value.filter(r => r.budget && ["near", "paused"].includes(r.budget.state)).length);
</script>

<template>
  <div class="stack">
    <div v-for="{label, b} in budgets" :key="label" class="budget" :class="b.state">
      <div class="line">
        <strong>{{ label }}</strong>
        <strong class="status">{{ states[b.state] }} {{ b.state === "unlimited" ? "" : num(b.ratio * 100) + "%" }}</strong>
      </div>
      <div v-if="b.state !== 'unlimited'" class="track" aria-hidden="true">
        <div :style="{ width: Math.min(100, b.ratio * 100) + '%' }" />
        <i :style="{ left: settings.near_ratio * 100 + '%' }" />
      </div>
      <div class="line">
        <span>{{ num(b.used_tokens) }} / {{ b.tokens ? num(b.tokens) : "不限" }} Token</span>
        <span>已知估费 {{ money(b.used_cost) }} / {{ b.cost ? money(b.cost) : "不限" }}</span>
      </div>
      <p v-if="b.unknown_cost_calls">{{ b.unknown_cost_calls }} 次后台调用费用未知，未计入金额限额。建议同时设 Token 限额。</p>
    </div>
    <p class="muted">只限制可延后的后台任务。全局或本会话任一项达到 {{ num(settings.near_ratio * 100) }}% 后，每 {{ settings.cooldown_seconds }} 秒最多启动一次，达到 100% 暂停。前台回复和在途调用不受影响。</p>
    <div class="line">
      <strong>合计 {{ num(s.total_tokens) }} Token · {{ num(s.calls) }} 次</strong>
      <strong>已知估费 {{ money(s.estimated_cost) }}</strong>
    </div>
    <p v-if="!s.calls">今天还没有调用记录。收到消息后，可在这里查看各类调用的消耗。</p>
    <div v-for="row in channels(report.by_model)" :key="row.name" class="entry">
      <strong>{{ row.name }} · {{ num(row.calls) }} 次</strong>
      <span>{{ num(row.total_tokens) }} Token</span>
      <span>{{ money(row.estimated_cost) }} <small v-if="row.unknown_cost_calls">另有 {{ row.unknown_cost_calls }} 次费用未知</small></span>
    </div>
    <div class="facts">
      <div>
        <strong>每千消息</strong>
        <p>{{ num(s.tokens_per_1k_messages) }} Token · {{ money(s.cost_per_1k_messages) }}</p>
        <small>去重入口 {{ num(s.messages) }} 条{{ s.message_coverage === "partial" ? "，覆盖不完整" : "" }}。分母缺失或不全时不折算。</small>
      </div>
      <div>
        <strong>缓存输入占比</strong>
        <p>{{ s.cache_hit_ratio == null ? "未知" : num(s.cache_hit_ratio * 100) + "%" }}</p>
        <small>{{ num(s.cache_known_calls) }} 次有缓存数据，命中 {{ s.cache_known_calls ? num(s.cached_tokens) : "未知" }} Token，已含在输入内。</small>
      </div>
      <div>
        <strong>用量来源</strong>
        <p>上报 {{ num(s.reported_tokens) }} · 估算 {{ num(s.estimated_tokens) }} Token</p>
        <small>{{ s.unknown_usage_calls }} 次用量未知，{{ s.unknown_cost_calls }} 次费用未知。估费仅供参考，实际以账单为准。</small>
      </div>
    </div>
    <details v-if="!report.umo && groups.length">
      <summary>按群 / 会话查看（{{ groups.length }}）{{ restricted ? restricted + " 个接近或达到限额" : "" }}</summary>
      <div v-for="row in groups" :key="row.umo" class="entry">
        <button v-if="row.umo" class="btn" :disabled="busy" @click="$emit('select', row.umo)">{{ row.umo }}</button>
        <span v-else>未归属会话</span>
        <span>{{ num(row.total_tokens) }} Token · {{ money(row.estimated_cost) }}
          <small v-if="row.unknown_cost_calls">{{ row.unknown_cost_calls }} 次费用未知</small>
        </span>
        <span v-if="row.budget" class="status" :class="row.budget.state">后台{{ states[row.budget.state] }}
          {{ row.budget.state === 'unlimited' ? '' : num(row.budget.ratio * 100) + '%' }}</span>
      </div>
    </details>
    <details v-if="report.by_model.length">
      <summary>按模型和端点查看（{{ report.by_model.length }}）</summary>
      <p class="muted">按服务直连端点分类。远端可能在局域网内，代理上游未知。本地调用也需配置单价才能估费。</p>
      <div v-for="(row, i) in report.by_model" :key="i" class="entry">
        <span>{{ row.provider_id || "未知提供方" }} / {{ row.model || "默认模型" }}<br />
          <small>{{ place[row.locality] }} · {{ lane(row.background) }} · {{ row.call_type }}</small></span>
        <span>{{ num(row.calls) }} 次 · {{ num(row.total_tokens) }} Token</span>
        <span>{{ money(row.estimated_cost) }} <small v-if="row.unknown_cost_calls">{{ row.unknown_cost_calls }} 次费用未知</small></span>
      </div>
    </details>
  </div>
</template>

<style scoped>
.line { display: flex; justify-content: space-between; gap: 6px; flex-wrap: wrap; }
.budget { --tone: var(--ds-accent); display: grid; gap: 8px; }
.near { --tone: var(--ds-terracotta); }
.paused { --tone: var(--ds-danger); }
.status { color: var(--tone, inherit); }
.track { position: relative; background: var(--ds-border); height: 9px; border-radius: 3px; }
.track div { height: 100%; background: var(--tone); border-radius: inherit; }
.track i { position: absolute; top: -3px; bottom: -3px; border-left: 2px solid currentColor; }
.entry, .facts { display: grid; grid-template-columns: repeat(auto-fit,minmax(min(100%, 175px),1fr)); gap: 8px 16px; align-items: center; }
.entry { padding: 9px 0; border-top: 1px solid var(--ds-border); }
.entry button { white-space: normal; height: auto; min-width: 0; justify-self: start; text-align: left; }
.facts { align-items: start; background: var(--ds-accent-soft); padding: 14px; border-radius: 8px; }
small { display: block; color: var(--ds-muted); line-height: 1.6; font-size: 12px; }
</style>
