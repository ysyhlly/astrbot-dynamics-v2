<script setup lang="ts">
import { computed } from "vue";
export interface RuntimeMetrics {
  build?: { host?: string; modules?: Record<string, { fingerprint: string; fields?: number; planned?: number }> };
  qq_receipts?: { confirmed?: number; recovered?: number; declined?: number; uncertain?: number; last_confirmed_at?: number };
  latency?: { count?: number; by_profile?: Record<string, { count: number; p50_ms: number; p95_ms: number }>;
    generation_stops?: { cancelled?: number; failed?: number } };
}
const props = defineProps<{ metrics: RuntimeMetrics }>();
const receipt = computed(() => props.metrics.qq_receipts || {});
const names: Record<string, string> = { lean: "轻量", full: "完整", wiki: "百科", vision: "视觉" };
const plugins: Record<string, string> = { chat_dynamics: "核心", dynamics_world: "世界", dynamics_memory: "记忆",
  visual_media: "影像", game_wiki: "百科", steam_monitor: "Steam" };
const entry = document.querySelector<HTMLScriptElement>('script[type="module"][src]')?.src.split("/").pop() || "开发预览";
const seconds = (ms: number) => ((ms || 0) / 1000).toFixed(2) + " 秒";
</script>
<template>
  <details class="card delivery-health">
    <summary>
      <strong>投递与版本</strong>
      <span class="badge" :class="receipt.uncertain ? 'badge-warn' : receipt.confirmed ? 'badge-accent' : ''">
        {{ receipt.confirmed ? 'QQ 回执 ' + receipt.confirmed : '等待首条 QQ 回执' }}
      </span>
      <span v-if="receipt.uncertain" class="badge badge-warn">未确认 {{ receipt.uncertain }}</span>
      <span class="muted">AstrBot {{ metrics.build?.host || '未识别' }}</span>
    </summary>
    <div class="stack detail">
      <p>本次加载后已确认 {{ receipt.confirmed || 0 }} 个消息气泡，其中 {{ receipt.recovered || 0 }} 个由插件补获。明确拒收 {{ receipt.declined || 0 }} 次，未确认 {{ receipt.uncertain || 0 }} 次。回执只确认平台接收。</p>
      <span v-if="receipt.last_confirmed_at" class="muted">最近确认 {{ new Date(receipt.last_confirmed_at * 1000).toLocaleString() }}</span>
      <div v-if="metrics.latency?.count">
        <strong>从末条输入到首段发送完成</strong>
        <div v-for="(row, key) of metrics.latency.by_profile" :key="key" class="metric-line">
          <span>{{ names[key] || key }} · {{ row.count }} 次</span>
          <span>中位 {{ seconds(row.p50_ms) }}</span><span>P95 {{ seconds(row.p95_ms) }}</span>
        </div>
      </div>
      <span class="muted">本次加载后生成取消 {{ metrics.latency?.generation_stops?.cancelled || 0 }} 次，失败 {{ metrics.latency?.generation_stops?.failed || 0 }} 次。</span>
      <strong>后端文件指纹</strong>
      <div class="module-grid">
        <div v-for="(mod, key) in metrics.build?.modules || {}" :key="key" class="card-subtle">
          <strong>{{ plugins[key] || key }}</strong>　<code>{{ mod.fingerprint }}</code>
          <div class="muted" v-if="mod.fields != null">可配置 {{ mod.fields - (mod.planned || 0) }} 项 · 规划中 {{ mod.planned || 0 }} 项</div>
        </div>
      </div>
      <span class="muted">当前页面 {{ entry }} · 指纹反映加载后的文件版本，启用状态见插件管理。</span>
    </div>
  </details>
</template>
<style scoped>
.delivery-health { font-size: 13px; line-height: 1.65; padding: 12px 16px; }
summary, .metric-line { display: flex; gap: 6px 14px; flex-wrap: wrap; align-items: center; }
summary { cursor: pointer; }
summary::after { content: "展开"; margin-left: auto; color: var(--ds-accent); }
details[open] summary::after { content: "收起"; }
.detail { margin-top: 14px; overflow-wrap: anywhere; }
.detail p { margin: 0; }
.metric-line { font-variant-numeric: tabular-nums; margin-top: 6px; justify-content: space-between; }
.module-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 210px), 1fr)); gap: 8px; }
.module-grid > div { padding: 10px 12px; }
</style>
