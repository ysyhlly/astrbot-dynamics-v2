<script setup lang="ts">
import { computed } from "vue";
interface ModuleInfo {
  fingerprint: string; fields?: number; planned?: number;
  version?: string; build_id?: string; image_host?: string; tested_hosts?: string[];
  verified?: boolean | null; missing?: number; changed?: number; files?: number;
  panel?: { status: string; entry?: string; references?: number; missing?: number; unreferenced?: number; index_sha256?: string };
}
export interface RuntimeMetrics {
  build?: { host?: string; modules?: Record<string, ModuleInfo> };
  qq_receipts?: { confirmed?: number; recovered?: number; declined?: number; uncertain?: number; last_confirmed_at?: number };
  latency?: { count?: number; by_profile?: Record<string, { count: number; p50_ms: number; p95_ms: number }>;
    generation_stops?: { cancelled?: number; failed?: number } };
}
const props = defineProps<{ metrics: RuntimeMetrics }>();
const core = computed(() => props.metrics.build?.modules?.chat_dynamics);
const panel = computed(() => core.value?.panel);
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
      <strong>构建与宿主</strong>
      <div>运行中 AstrBot {{ metrics.build?.host || "未识别" }} · 构建时基础镜像 {{ core?.image_host || "未记录" }}
        <span v-if="core?.tested_hosts?.length"> · 已验证宿主 {{ core.tested_hosts.join("、") }}</span>
      </div>
      <div v-if="panel">
        <span class="badge" :class="panel.status === 'ok' ? 'badge-accent' : 'badge-warn'">
          {{ panel.status === 'ok' ? '入口依赖齐全' : '请核查面板入口' }}
        </span>
        入口 {{ panel.entry || "未识别" }} · 依赖 {{ panel.references ?? 0 }} 个 · 缺失 {{ panel.missing ?? 0 }} 个
        <span v-if="panel.index_sha256"> · 索引指纹 {{ panel.index_sha256 }}</span>
        <p v-if="panel.unreferenced" class="muted">发现 {{ panel.unreferenced }} 个清单外的旧资源，当前入口未引用，可在备份后维护。</p>
        <p v-if="panel.entry && entry !== '开发预览' && entry !== panel.entry">当前页面与磁盘入口不同，请刷新后复核。</p>
      </div>
      <strong>插件版本与文件校验</strong>
      <div class="module-grid">
        <div v-for="(mod, key) in metrics.build?.modules || {}" :key="key" class="card-subtle">
          <strong>{{ plugins[key] || key }}</strong>　{{ mod.version || "版本未知" }}
          <div>文件指纹 <code>{{ mod.fingerprint }}</code></div>
          <div v-if="mod.build_id">批次 <code>{{ mod.build_id }}</code></div>
          <div v-if="mod.verified === true" class="muted">清单内 {{ mod.files }} 个文件一致</div>
          <div v-else-if="mod.verified === false" class="badge badge-warn">请核对版本 · 缺失 {{ mod.missing }} · 改动 {{ mod.changed }}</div>
          <div v-else class="muted">未提供构建清单</div>
          <div class="muted" v-if="mod.fields != null">可配置 {{ mod.fields - (mod.planned || 0) }} 项 · 规划中 {{ mod.planned || 0 }} 项</div>
        </div>
      </div>
      <span class="muted">当前页面 {{ entry }} · 指纹来自插件加载时的磁盘文件。启用状态见插件管理。</span>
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
