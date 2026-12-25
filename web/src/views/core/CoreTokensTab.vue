<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { apiGet, apiPost } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import { useLatestRequest } from "@/composables/useLatestRequest";
import { logAudit } from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import UsagePanel from "./UsagePanel.vue";
import { lane, money, place } from "./usagePolicy";

interface TokenSummary {
  total_tokens: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_calls: number;
  error_calls: number;
  avg_latency_ms: number;
  today_tokens: number;
  today_calls: number;
  estimated_calls: number;
}

interface PluginBreakdown {
  plugin_id: string;
  title?: string;
  calls: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  share_pct: number;
}

interface ModelBreakdown {
  provider_id?: string;
  model?: string;
  call_type: string;
  calls: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
}

interface UmoBreakdown {
  umo: string;
  calls: number;
  total_tokens: number;
}

interface TrendBucket {
  bucket: string;
  label: string;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  calls: number;
}

interface RecentCall {
  usage_source?: "reported" | "estimated" | "unknown" | "legacy";
  estimated_cost?: number | null;
  cached_tokens?: number | null;
  locality?: keyof typeof place;
  background?: boolean | null;
  id?: number;
  plugin_id: string;
  call_type: string;
  provider_id?: string;
  model?: string;
  umo?: string;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  latency_ms?: number;
  estimated?: boolean;
  ok?: boolean;
  error?: string;
  created_at?: number;
}

interface TokensPayload {
  range: string;
  summary: TokenSummary;
  by_plugin: PluginBreakdown[];
  by_model: ModelBreakdown[];
  by_umo: UmoBreakdown[];
  series: TrendBucket[];
  recent: RecentCall[];
}

const props = defineProps<{ apiPrefix: string }>();
const emit = defineEmits<{ changed: [] }>();

const range = ref<"24h" | "7d" | "30d" | "all">("24h");
const pluginFilter = ref("");
const loading = ref(false);
const resetting = ref(false);
const resetVersion = ref(0);
const hoveredIdx = ref<number | null>(null);
const data = ref<TokensPayload | null>(null);
const beginLoad = useLatestRequest();
const beginReset = useLatestRequest();
let displayedPlugin = "";

const RANGE_OPTIONS: Array<{ value: "24h" | "7d" | "30d" | "all"; label: string }> = [
  { value: "24h", label: "近 24 小时" },
  { value: "7d", label: "近 7 天" },
  { value: "30d", label: "近 30 天" },
  { value: "all", label: "全部记录" },
];

const PLUGIN_META: Record<string, { label: string; color: string }> = {
  chat_dynamics: { label: "对话调度核心", color: "var(--ds-accent)" },
  dynamics_memory: { label: "记忆学习群史", color: "var(--ds-info)" },
  dynamics_world: { label: "世界书与视野", color: "var(--ds-terracotta)" },
  visual_media: { label: "视觉工坊", color: "#6b5ca5" },
  steam_monitor: { label: "Steam 监控", color: "#2d7d9a" },
};

const CALL_TYPE_LABELS: Record<string, string> = {
  chat: "对话 Chat",
  rerank: "重排 Rerank",
  embed: "向量 Embed",
};

const summary = computed<TokenSummary>(
  () =>
    data.value?.summary ?? {
      total_tokens: 0,
      prompt_tokens: 0,
      completion_tokens: 0,
      total_calls: 0,
      error_calls: 0,
      avg_latency_ms: 0,
      today_tokens: 0,
      today_calls: 0,
      estimated_calls: 0,
    },
);

const byPlugin = computed(() => data.value?.by_plugin ?? []);
const byModel = computed(() => data.value?.by_model ?? []);
const byUmo = computed(() => data.value?.by_umo ?? []);
const series = computed(() => data.value?.series ?? []);
const recent = computed(() => (data.value?.recent ?? []).slice(0, 30));

const pluginOptions = computed(() => {
  const known = new Map<string, string>([
    ["chat_dynamics", "对话调度核心 (chat_dynamics)"],
    ["dynamics_memory", "记忆学习群史 (dynamics_memory)"],
    ["dynamics_world", "世界书与视野 (dynamics_world)"],
    ["visual_media", "视觉工坊 (visual_media)"],
    ["steam_monitor", "Steam 监控 (steam_monitor)"],
  ]);
  for (const p of byPlugin.value) {
    if (!known.has(p.plugin_id)) {
      known.set(p.plugin_id, p.title || p.plugin_id);
    }
  }
  if (pluginFilter.value && !known.has(pluginFilter.value)) known.set(pluginFilter.value, pluginFilter.value);
  return Array.from(known.entries()).map(([id, label]) => ({ id, label }));
});

const promptSharePct = computed(() => {
  const tot = Math.max(1, summary.value.prompt_tokens + summary.value.completion_tokens);
  return Math.round((summary.value.prompt_tokens / tot) * 100);
});

const maxUmoTokens = computed(() => Math.max(1, ...byUmo.value.map((u) => u.total_tokens || 0)));

// Pure SVG Stacked Bar Chart Geometry
const chartGeom = computed(() => {
  const buckets = series.value;
  const width = 760;
  const height = 200;
  const padLeft = 52;
  const padRight = 14;
  const padTop = 16;
  const padBottom = 28;
  const plotW = width - padLeft - padRight;
  const plotH = height - padTop - padBottom;
  const maxVal = Math.max(1, ...buckets.map((b) => b.total_tokens || 0));
  const step = buckets.length > 0 ? plotW / buckets.length : plotW;
  const barW = Math.max(8, Math.min(34, step * 0.62));
  const labelStride = Math.max(1, Math.ceil(buckets.length / 8));

  const bars = buckets.map((b, i) => {
    const cx = padLeft + step * i + step / 2;
    const x = cx - barW / 2;
    const totalH = (Math.max(0, b.total_tokens) / maxVal) * plotH;
    const promptH = (Math.max(0, b.prompt_tokens) / maxVal) * plotH;
    const compH = Math.max(0, totalH - promptH);
    const promptY = padTop + plotH - promptH;
    const compY = promptY - compH;
    return {
      ...b,
      idx: i,
      x: Number(x.toFixed(1)),
      cx: Number(cx.toFixed(1)),
      barW: Number(barW.toFixed(1)),
      promptY: Number(promptY.toFixed(1)),
      promptH: Number(promptH.toFixed(1)),
      compY: Number(compY.toFixed(1)),
      compH: Number(compH.toFixed(1)),
      showLabel: i % labelStride === 0 || i === buckets.length - 1,
    };
  });

  return { width, height, padLeft, padRight, padTop, padBottom, plotW, plotH, maxVal, bars };
});

const hoveredBucket = computed(() => {
  if (hoveredIdx.value == null) return null;
  return series.value[hoveredIdx.value] ?? null;
});

function fmtNum(n?: number): string {
  const v = Number(n ?? 0);
  if (!Number.isFinite(v)) return "0";
  if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(2)}M`;
  if (v >= 10_000) return `${(v / 1_000).toFixed(1)}k`;
  return v.toLocaleString("zh-CN");
}

function formatTs(ts?: number): string {
  if (!ts) return "";
  try {
    return new Date(ts * (ts > 1e12 ? 1 : 1000)).toLocaleString("zh-CN", {
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  } catch {
    return "";
  }
}

function pluginLabel(id: string, title?: string): string {
  return title || PLUGIN_META[id]?.label || id;
}

function pluginColor(id: string): string {
  return PLUGIN_META[id]?.color || "var(--ds-muted)";
}

async function loadTokens() {
  const latest = beginLoad();
  const prefix = props.apiPrefix;
  const period = range.value;
  const plugin = pluginFilter.value;
  const current = () => latest() && prefix === props.apiPrefix && period === range.value && plugin === pluginFilter.value;
  if (period !== data.value?.range || plugin !== displayedPlugin) {
    data.value = null;
    hoveredIdx.value = null;
  }
  loading.value = true;
  try {
    const res = await apiGet<TokensPayload>(`${prefix}/tokens`, {
      range: period,
      plugin_id: plugin || undefined,
    });
    if (!current()) return;
    if (res?.range && res.range !== period) throw Error("返回的时间范围与请求不符");
    displayedPlugin = plugin;
    data.value = res;
    hoveredIdx.value = null;
  } catch (err) {
    if (!current()) return;
    pushToast(`加载 Token 用量统计失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    if (latest()) loading.value = false;
  }
}

async function resetTokens() {
  if (resetting.value) return;
  const latest = beginReset();
  const prefix = props.apiPrefix;
  resetting.value = true;
  try {
    const all = await apiGet<TokensPayload>(`${prefix}/tokens`, { range: "all" }).catch(() => null);
    if (!latest() || props.apiPrefix !== prefix) return;
    const count = all?.range === "all" ? all.summary?.total_calls : undefined;
    const previous = count != null && Number.isSafeInteger(count) && count >= 0 ? count : undefined;
    const ok = await confirmAction({
      title: "清空全部 Token 用量统计记录",
      target: "全部插件 · 全部时间 · " + (previous == null ? "无法读取全量条数" : `查询时共 ${previous} 条调用记录`),
      message: "确定永久清空全部用量记录吗？当前筛选条件不会限制清空范围，记忆和配置不受影响。",
      warning: "所有会话的用量历史、入口消息计数和预算冷却将清空，今日后台限额重新计算。预算设置保留，历史无法恢复。",
      confirmLabel: "确认清空统计",
      danger: true,
      highDanger: true,
    });
    if (!ok || !latest() || props.apiPrefix !== prefix) return;
    const result = await apiPost<{ deleted?: number }>(`${prefix}/tokens/reset`, {});
    if (!latest()) return;
    resetVersion.value++;
    data.value = null;
    void logAudit("core", "reset_tokens", { previous_calls: previous, deleted: result?.deleted });
    const deleted = result?.deleted;
    pushToast(deleted == null ? "已清空全部 Token 用量统计记录" : `已清空全部统计，共删除 ${deleted} 条调用记录`, "success");
    await loadTokens();
    if (latest()) emit("changed");
  } catch (err) {
    if (latest()) pushToast(`清空统计失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    resetting.value = false;
  }
}

onMounted(loadTokens);
</script>

<template>
  <div class="stack">
    <UsagePanel :api-prefix="apiPrefix" :reset-version="resetVersion" :rooms="byUmo.map(row => row.umo)" />
    <h3 class="card-title">历史用量 · 全部会话</h3>
    <div class="card row-between" style="padding: 12px 16px; flex-wrap: wrap; gap: 10px">
      <div class="row" style="flex-wrap: wrap; gap: 10px">
        <div class="subtabs" style="padding: 3px">
          <button
            v-for="opt in RANGE_OPTIONS"
            :key="opt.value"
            type="button"
            class="subtab"
            style="padding: 5px 11px; font-size: 12px"
            :class="{ active: range === opt.value }"
            @click="
              range = opt.value;
              loadTokens();
            "
          >
            {{ opt.label }}
          </button>
        </div>
        <select v-model="pluginFilter" aria-label="历史用量插件" class="select" style="width: min(210px, 100%)" @change="loadTokens">
          <option value="">全部插件模块</option>
          <option v-for="p in pluginOptions" :key="p.id" :value="p.id">{{ p.label }}</option>
        </select>
      </div>

      <div class="row">
        <button type="button" class="btn btn-sm" :disabled="loading" @click="loadTokens">
          <AppIcon name="refresh" :size="13" />
          <span>{{ loading ? "加载中..." : "刷新" }}</span>
        </button>
        <button type="button" class="btn btn-sm btn-danger" :disabled="resetting" @click="resetTokens">
          <AppIcon name="trash" :size="13" />
          <span>清空全部统计</span>
        </button>
      </div>
    </div>

    <!-- Unified 4-Col Hairline KPI Observation Strip -->
    <div class="kpi-strip">
      <div class="kpi-cell">
        <div class="kpi-cell-label">
          <span>总 Token 消耗</span>
          <AppIcon name="zap" :size="14" />
        </div>
        <div class="kpi-cell-value">{{ fmtNum(summary.total_tokens) }}</div>
        <div class="kpi-cell-sub mono">累计 {{ summary.total_tokens.toLocaleString("zh-CN") }} tok</div>
      </div>

      <div class="kpi-cell">
        <div class="kpi-cell-label">
          <span>输入 / 输出占比</span>
          <AppIcon name="activity" :size="14" />
        </div>
        <div class="kpi-cell-value" style="font-size: 17px">
          {{ fmtNum(summary.prompt_tokens) }} / {{ fmtNum(summary.completion_tokens) }}
        </div>
        <div class="dist-bar" style="height: 6px; margin-top: 2px">
          <div class="dist-seg" :style="{ width: `${promptSharePct}%`, background: 'var(--ds-accent)' }" />
          <div class="dist-seg" :style="{ width: `${100 - promptSharePct}%`, background: 'var(--ds-terracotta)' }" />
        </div>
      </div>

      <div class="kpi-cell">
        <div class="kpi-cell-label">
          <span>今日消耗</span>
          <AppIcon name="sun" :size="14" />
        </div>
        <div class="kpi-cell-value">{{ fmtNum(summary.today_tokens) }}</div>
        <div class="kpi-cell-sub">今日调用 {{ summary.today_calls }} 次</div>
      </div>

      <div class="kpi-cell">
        <div class="kpi-cell-label">
          <span>调用次数与延迟</span>
          <AppIcon name="clock" :size="14" />
        </div>
        <div class="kpi-cell-value">{{ summary.total_calls }} 次</div>
        <div class="kpi-cell-sub">
          均值 {{ Math.round(summary.avg_latency_ms || 0) }}ms · 失败 {{ summary.error_calls }} · 估算
          {{ summary.estimated_calls }}
        </div>
      </div>
    </div>

    <!-- Pure SVG Stacked Trend Bar Chart -->
    <section class="card stack" style="gap: 12px">
      <div class="row-between" style="flex-wrap: wrap; gap: 10px">
        <div>
          <div class="eyebrow">TOKEN CONSUMPTION TREND</div>
          <h3 class="card-title" style="margin-top: 2px">Token 消耗趋势（输入 Prompt + 输出 Completion）</h3>
        </div>
        <div class="row" style="gap: 10px; flex-wrap: wrap">
          <span v-if="hoveredBucket" class="badge badge-info mono">
            {{ hoveredBucket.label }} · 总 {{ fmtNum(hoveredBucket.total_tokens) }}（入
            {{ fmtNum(hoveredBucket.prompt_tokens) }} / 出 {{ fmtNum(hoveredBucket.completion_tokens) }}）·
            {{ hoveredBucket.calls }} 次
          </span>
          <span class="badge" style="font-size: 11px">
            <span class="dot" style="color: var(--ds-accent)" /> 输入 Prompt
          </span>
          <span class="badge" style="font-size: 11px">
            <span class="dot" style="color: var(--ds-terracotta)" /> 输出 Completion
          </span>
        </div>
      </div>

      <div v-if="series.length && summary.total_calls > 0" style="width: 100%; overflow-x: auto">
        <svg
          :viewBox="`0 0 ${chartGeom.width} ${chartGeom.height}`"
          style="width: 100%; min-width: 540px; height: 210px; display: block"
          @mouseleave="hoveredIdx = null"
          tabindex="0"
          role="group"
          aria-label="消耗趋势，使用左右方向键查看各时段"
          @focus="hoveredIdx = 0"
          @blur="hoveredIdx = null"
          @keydown.left.prevent="hoveredIdx = Math.max(0, (hoveredIdx ?? 0) - 1)"
          @keydown.right.prevent="hoveredIdx = Math.min(series.length - 1, (hoveredIdx ?? -1) + 1)"
        >
          <!-- Horizontal Hairline Grid -->
          <g stroke="var(--ds-border)" stroke-width="1">
            <line
              :x1="chartGeom.padLeft"
              :y1="chartGeom.padTop"
              :x2="chartGeom.width - chartGeom.padRight"
              :y2="chartGeom.padTop"
              stroke-dasharray="3 3"
            />
            <line
              :x1="chartGeom.padLeft"
              :y1="chartGeom.padTop + chartGeom.plotH / 2"
              :x2="chartGeom.width - chartGeom.padRight"
              :y2="chartGeom.padTop + chartGeom.plotH / 2"
              stroke-dasharray="3 3"
            />
            <line
              :x1="chartGeom.padLeft"
              :y1="chartGeom.padTop + chartGeom.plotH"
              :x2="chartGeom.width - chartGeom.padRight"
              :y2="chartGeom.padTop + chartGeom.plotH"
            />
          </g>

          <!-- Y-axis Labels -->
          <g fill="var(--ds-muted)" style="font-size: 10.5px; font-family: var(--ds-mono)">
            <text :x="chartGeom.padLeft - 8" :y="chartGeom.padTop + 4" text-anchor="end">
              {{ fmtNum(chartGeom.maxVal) }}
            </text>
            <text :x="chartGeom.padLeft - 8" :y="chartGeom.padTop + chartGeom.plotH / 2 + 4" text-anchor="end">
              {{ fmtNum(Math.round(chartGeom.maxVal / 2)) }}
            </text>
            <text :x="chartGeom.padLeft - 8" :y="chartGeom.padTop + chartGeom.plotH + 3" text-anchor="end">0</text>
          </g>

          <!-- Stacked Bars -->
          <g
            v-for="bar in chartGeom.bars"
            :key="bar.bucket"
            style="cursor: pointer"
            @mouseenter="hoveredIdx = bar.idx"
          >
            <!-- Hover Highlight Band -->
            <rect
              v-if="hoveredIdx === bar.idx"
              :x="bar.x - 4"
              :y="chartGeom.padTop"
              :width="bar.barW + 8"
              :height="chartGeom.plotH"
              rx="4"
              fill="var(--ds-accent-soft)"
              opacity="0.7"
            />
            <!-- Prompt (bottom, emerald) -->
            <rect
              v-if="bar.promptH > 0"
              :x="bar.x"
              :y="bar.promptY"
              :width="bar.barW"
              :height="bar.promptH"
              rx="2"
              fill="var(--ds-accent)"
              :opacity="hoveredIdx == null || hoveredIdx === bar.idx ? 0.92 : 0.48"
            />
            <!-- Completion (top, warm amber) -->
            <rect
              v-if="bar.compH > 0"
              :x="bar.x"
              :y="bar.compY"
              :width="bar.barW"
              :height="bar.compH"
              rx="2"
              fill="var(--ds-terracotta)"
              :opacity="hoveredIdx == null || hoveredIdx === bar.idx ? 0.92 : 0.48"
            />
            <!-- X-axis Label -->
            <text
              v-if="bar.showLabel"
              :x="bar.cx"
              :y="chartGeom.height - 8"
              text-anchor="middle"
              fill="var(--ds-muted)"
              style="font-size: 10px; font-family: var(--ds-mono)"
            >
              {{ bar.label }}
            </text>
          </g>
        </svg>
      </div>
      <div v-else class="empty-state">
        <AppIcon name="activity" :size="24" />
        <span>当前时间范围内暂无 LLM / 重排 / 向量调用记录，产生群聊交互后将自动呈现用量曲线。</span>
      </div>
    </section>

    <!-- 2-Column Breakdown: By Plugin & By Model/CallType -->
    <div class="grid-2" style="align-items: start">
      <section class="card stack">
        <div>
          <div class="eyebrow">USAGE BY PLUGIN</div>
          <h3 class="card-title" style="margin-top: 2px">按插件模块分布</h3>
        </div>
        <div v-if="byPlugin.length" class="stack" style="gap: 10px">
          <div v-for="p in byPlugin" :key="p.plugin_id" class="card-subtle stack" style="gap: 6px">
            <div class="row-between">
              <div class="row" style="gap: 6px">
                <span class="dot" :style="{ color: pluginColor(p.plugin_id) }" />
                <strong>{{ pluginLabel(p.plugin_id, p.title) }}</strong>
                <span class="badge mono" style="font-size: 10.5px">{{ p.plugin_id }}</span>
              </div>
              <span class="mono" style="font-weight: 650">
                {{ fmtNum(p.total_tokens) }} <span class="muted">({{ p.share_pct.toFixed(1) }}%)</span>
              </span>
            </div>
            <div class="progress-track">
              <div
                class="progress-fill"
                :style="{ width: `${Math.max(3, Math.round(p.share_pct))}%`, background: pluginColor(p.plugin_id) }"
              />
            </div>
            <div class="row-between muted mono" style="font-size: 11px">
              <span>调用 {{ p.calls }} 次</span>
              <span>入 {{ fmtNum(p.prompt_tokens) }} · 出 {{ fmtNum(p.completion_tokens) }}</span>
            </div>
          </div>
        </div>
        <div v-else class="empty-state">暂无插件分布数据。</div>
      </section>

      <section class="card stack">
        <div>
          <div class="eyebrow">USAGE BY MODEL &amp; TYPE</div>
          <h3 class="card-title" style="margin-top: 2px">按模型与调用类型分布</h3>
        </div>
        <div v-if="byModel.length" class="matrix-table-wrap">
          <table class="matrix-table">
            <thead>
              <tr>
                <th>类型</th>
                <th>提供方 / 模型</th>
                <th>次数</th>
                <th>入 / 出 / 总计</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(m, idx) in byModel" :key="idx">
                <td>
                  <span
                    class="badge"
                    :class="
                      m.call_type === 'chat'
                        ? 'badge-accent'
                        : m.call_type === 'rerank'
                          ? 'badge-terracotta'
                          : 'badge-info'
                    "
                  >
                    {{ CALL_TYPE_LABELS[m.call_type] || m.call_type }}
                  </span>
                </td>
                <td>
                  <div class="mono" style="font-weight: 600">{{ m.model || "默认模型" }}</div>
                  <div v-if="m.provider_id" class="mono muted" style="font-size: 10.5px">{{ m.provider_id }}</div>
                </td>
                <td class="mono">{{ m.calls }}</td>
                <td class="mono">
                  <strong>{{ fmtNum(m.total_tokens) }}</strong>
                  <div class="muted" style="font-size: 10.5px">
                    {{ fmtNum(m.prompt_tokens) }} / {{ fmtNum(m.completion_tokens) }}
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-else class="empty-state">暂无模型用量数据。</div>
      </section>
    </div>

    <!-- Bottom 2-Column Board: Top UMOs & Recent 30 Calls -->
    <div class="grid-2" style="align-items: start">
      <section class="card stack">
        <div>
          <div class="eyebrow">TOP ACTIVE SESSIONS</div>
          <h3 class="card-title" style="margin-top: 2px">活跃群组消耗 Top 榜</h3>
        </div>
        <div v-if="byUmo.length" class="stack" style="gap: 8px">
          <div v-for="(u, idx) in byUmo.slice(0, 12)" :key="u.umo || idx" class="card-subtle stack" style="gap: 5px">
            <div class="row-between">
              <span class="mono" style="font-size: 12px; font-weight: 600; word-break: break-all">
                #{{ idx + 1 }} {{ u.umo || "全局 / 后台任务" }}
              </span>
              <span class="badge badge-accent mono">{{ fmtNum(u.total_tokens) }} tok</span>
            </div>
            <div class="progress-track">
              <div
                class="progress-fill is-info"
                :style="{ width: `${Math.max(4, Math.round((u.total_tokens / maxUmoTokens) * 100))}%` }"
              />
            </div>
            <span class="muted mono" style="font-size: 11px">累计调用 {{ u.calls }} 次</span>
          </div>
        </div>
        <div v-else class="empty-state">暂无群组消耗排行。</div>
      </section>

      <section class="card stack">
        <div class="row-between">
          <div>
            <div class="eyebrow">RECENT CALL LEDGER</div>
            <h3 class="card-title" style="margin-top: 2px">最近 30 次调用明细</h3>
          </div>
          <span class="badge mono">{{ recent.length }} 条</span>
        </div>
        <div v-if="recent.length" class="stack" style="gap: 7px; max-height: 440px; overflow-y: auto">
          <article v-for="(r, idx) in recent" :key="r.id ?? idx" class="card-subtle stack" style="gap: 5px; padding: 9px 11px">
            <div class="row-between" style="flex-wrap: wrap; gap: 6px">
              <div class="row" style="gap: 5px; flex-wrap: wrap">
                <span class="badge" :class="r.ok === false ? 'badge-danger' : 'badge-accent'">
                  {{ r.ok === false ? "失败" : "成功" }}
                </span>
                <span class="badge badge-info">{{ pluginLabel(r.plugin_id) }}</span>
                <span class="badge mono">{{ r.call_type }}</span>
                <span class="badge" :class="r.usage_source === 'reported' ? 'badge-accent' : 'badge-warn'">
                  {{ r.usage_source === "legacy" ? "历史" : r.usage_source === "unknown" ? "用量未知" :
                    r.usage_source === "estimated" || r.estimated ? "估算" : r.usage_source === "reported" ? "上报" : "来源未知" }}
                </span>
              </div>
              <span class="muted mono" style="font-size: 10.5px">{{ formatTs(r.created_at) }}</span>
            </div>
            <div class="row-between mono" style="font-size: 11.5px">
              <span class="muted">{{ r.model || r.provider_id || "default" }}</span>
              <span>
                <strong>{{ fmtNum(r.total_tokens) }}</strong>
                ({{ fmtNum(r.prompt_tokens) }}/{{ fmtNum(r.completion_tokens) }})
                <template v-if="r.latency_ms != null"> · {{ Math.round(r.latency_ms) }}ms</template>
              </span>
            </div>
            <div class="muted">
              {{ lane(r.background) }} · {{ place[r.locality ?? "unknown"] }} · 缓存 {{ r.cached_tokens ?? "未知" }} · 估费 {{ money(r.estimated_cost) }}
            </div>
            <div v-if="r.error" style="color: var(--ds-danger); font-size: 11px">{{ r.error }}</div>
          </article>
        </div>
        <div v-else class="empty-state">暂无调用明细记录。</div>
      </section>
    </div>
  </div>
</template>
