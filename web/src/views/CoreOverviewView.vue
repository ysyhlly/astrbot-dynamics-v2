<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { apiGet } from "@/api/client";
import { pushToast, useDynamics } from "@/composables/useDynamics";
import { confirmDiscardDirty } from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import CoreSessionsTab, { type HealthSnapshot, type SessionItem } from "@/views/core/CoreSessionsTab.vue";
import CoreDecisionsGraphTab from "@/views/core/CoreDecisionsGraphTab.vue";
import CorePromptXrayTab from "@/views/core/CorePromptXrayTab.vue";
import CoreTokensTab from "@/views/core/CoreTokensTab.vue";
import CoreConfigTab from "@/views/core/CoreConfigTab.vue";

interface CoreOverview {
  enabled?: boolean;
  shadow_mode?: boolean;
  presence_knob?: string;
  participation_backend?: string;
  routing_backend?: string;
  debounce_seconds?: number;
  uptime_seconds?: number;
  active_sessions?: number;
  cooling_sessions?: number;
  active_debounce_slots?: number;
  pending_fragments?: number;
  today_tokens?: number;
  today_calls?: number;
  budget?: { in_flight?: number; active?: number; max_concurrency?: number; limit?: number };
  gateway?: { bg_queue_size?: number; bg_queue_depth?: number };
}

const props = defineProps<{ apiPrefix: string }>();
const { requestedCoreSubtab } = useDynamics();

type CoreSubtab = "sessions" | "decisions" | "xray" | "tokens" | "config";
const subtab = ref<CoreSubtab>("sessions");

async function selectSubtab(next: CoreSubtab) {
  if (next === subtab.value) return;
  const ok = await confirmDiscardDirty("切换子标签页");
  if (!ok) return;
  subtab.value = next;
}
const loading = ref(false);
const overview = ref<CoreOverview>({});
const sessions = ref<SessionItem[]>([]);
const health = ref<HealthSnapshot | null>(null);
const inspectUmo = ref("");

const PRESENCE_LABELS: Record<string, string> = {
  ghost: "安静",
  sensible: "懂事",
  lively: "健谈",
};

const inFlightCount = computed(() => overview.value.budget?.in_flight ?? overview.value.budget?.active ?? 0);
const maxConcurrency = computed(
  () => overview.value.budget?.max_concurrency ?? overview.value.budget?.limit ?? 2,
);
const budgetPct = computed(() =>
  maxConcurrency.value > 0 ? Math.min(100, Math.round((inFlightCount.value / maxConcurrency.value) * 100)) : 0,
);
const umos = computed(() => sessions.value.map((s) => s.umo));
const trackedGroups = computed(() =>
  Array.from(new Set(sessions.value.map((s) => s.group_id).filter((g): g is string => Boolean(g)))),
);

function formatUptime(sec?: number): string {
  if (!sec || sec < 0) return "—";
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  return h > 0 ? `${h}h ${m}m` : `${m}m`;
}

async function load() {
  loading.value = true;
  try {
    const [ov, sessRes, healthRes] = await Promise.all([
      apiGet<CoreOverview>(`${props.apiPrefix}/overview`),
      apiGet<{ items?: SessionItem[] }>(`${props.apiPrefix}/sessions`).catch(() => ({ items: [] })),
      apiGet<HealthSnapshot>(`${props.apiPrefix}/health`).catch(() => null),
    ]);
    overview.value = ov ?? {};
    sessions.value = sessRes?.items ?? [];
    health.value = healthRes;
  } catch (err) {
    pushToast(`加载核心总览失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    loading.value = false;
  }
}

function fmtCompact(n?: number): string {
  const v = Number(n ?? 0);
  if (!Number.isFinite(v)) return "0";
  if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(2)}M`;
  if (v >= 10_000) return `${(v / 1_000).toFixed(1)}k`;
  return v.toLocaleString("zh-CN");
}

async function handleInspectGraph(umo: string) {
  if (!(await confirmDiscardDirty("查看对话图谱"))) return;
  inspectUmo.value = umo;
  subtab.value = "decisions";
}

function consumeRequestedSubtab() {
  const req = requestedCoreSubtab.value;
  if (req && ["sessions", "decisions", "xray", "tokens", "config"].includes(req)) {
    subtab.value = req as typeof subtab.value;
    requestedCoreSubtab.value = "";
  }
}

watch(requestedCoreSubtab, consumeRequestedSubtab);

onMounted(() => {
  consumeRequestedSubtab();
  void load();
});
</script>

<template>
  <div class="stack">
    <!-- 5-Column Unified Hairline KPI Observation Strip -->
    <div class="kpi-strip cols-5">
      <div class="kpi-cell">
        <div class="kpi-cell-label">
          <span>活跃会话</span>
          <AppIcon name="users" :size="14" />
        </div>
        <div class="kpi-cell-value">{{ overview.active_sessions ?? sessions.length }}</div>
        <div class="kpi-cell-sub">冷却中 {{ overview.cooling_sessions ?? 0 }} 群</div>
      </div>

      <div class="kpi-cell">
        <div class="kpi-cell-label">
          <span>存在感策略</span>
          <AppIcon name="sparkles" :size="14" />
        </div>
        <div class="kpi-cell-value" style="font-size: 20px">
          {{ PRESENCE_LABELS[overview.presence_knob || "sensible"] || "懂事" }}
        </div>
        <div class="kpi-cell-sub">
          {{ overview.shadow_mode ? "影子演练模式" : overview.enabled === false ? "调度已暂停" : "正式接管中" }}
        </div>
      </div>

      <div class="kpi-cell">
        <div class="kpi-cell-label">
          <span>碎发防抖窗口</span>
          <AppIcon name="zap" :size="14" />
        </div>
        <div class="kpi-cell-value">{{ overview.debounce_seconds ?? 2.5 }}s</div>
        <div class="kpi-cell-sub">
          槽位 {{ overview.active_debounce_slots ?? 0 }} · 片段 {{ overview.pending_fragments ?? 0 }}
        </div>
      </div>

      <div class="kpi-cell">
        <div class="kpi-cell-label">
          <span>Agent 并发预算</span>
          <AppIcon name="cpu" :size="14" />
        </div>
        <div class="kpi-cell-value">{{ inFlightCount }} / {{ maxConcurrency }}</div>
        <div class="progress-track" style="margin-top: 3px">
          <div class="progress-fill is-info" :style="{ width: `${budgetPct}%` }" />
        </div>
      </div>

      <div class="kpi-cell" style="cursor: pointer" title="点击查看 Token 用量统计" @click="selectSubtab('tokens')">
        <div class="kpi-cell-label">
          <span>今日 Token 消耗</span>
          <AppIcon name="zap" :size="14" />
        </div>
        <div class="kpi-cell-value">{{ fmtCompact(overview.today_tokens) }}</div>
        <div class="kpi-cell-sub">
          今日 {{ overview.today_calls ?? 0 }} 次 · 运行 {{ formatUptime(overview.uptime_seconds) }}
        </div>
      </div>
    </div>

    <!-- Observatory Sub-tabs -->
    <div class="row-between" style="flex-wrap: wrap; gap: 10px">
      <div class="subtabs">
        <button class="subtab" :class="{ active: subtab === 'sessions' }" @click="selectSubtab('sessions')">
          <AppIcon name="grid" :size="14" />
          <span>多群矩阵与实时会话</span>
          <span class="subtab-count">{{ sessions.length }}</span>
        </button>
        <button class="subtab" :class="{ active: subtab === 'decisions' }" @click="selectSubtab('decisions')">
          <AppIcon name="activity" :size="14" />
          <span>对话图谱与决策回放</span>
        </button>
        <button class="subtab" :class="{ active: subtab === 'xray' }" @click="selectSubtab('xray')">
          <AppIcon name="eye" :size="14" />
          <span>上下文透视 (X-Ray)</span>
        </button>
        <button class="subtab" :class="{ active: subtab === 'tokens' }" @click="selectSubtab('tokens')">
          <AppIcon name="zap" :size="14" />
          <span>Token 用量</span>
        </button>
        <button class="subtab" :class="{ active: subtab === 'config' }" @click="selectSubtab('config')">
          <AppIcon name="sliders" :size="14" />
          <span>快捷配置与预设</span>
        </button>
      </div>
      <button class="btn btn-sm" :disabled="loading" @click="load">
        <AppIcon name="refresh" :size="13" />
        <span>{{ loading ? "同步中..." : "刷新观测" }}</span>
      </button>
    </div>

    <CoreSessionsTab
      v-if="subtab === 'sessions'"
      :api-prefix="apiPrefix"
      :sessions="sessions"
      :health="health"
      :shadow-mode="Boolean(overview.shadow_mode)"
      @refresh="load"
      @inspect-graph="handleInspectGraph"
    />
    <CoreDecisionsGraphTab
      v-else-if="subtab === 'decisions'"
      :api-prefix="apiPrefix"
      :umos="umos"
      :initial-umo="inspectUmo"
    />
    <CorePromptXrayTab
      v-else-if="subtab === 'xray'"
      :api-prefix="apiPrefix"
      :umos="umos"
    />
    <CoreTokensTab
      v-else-if="subtab === 'tokens'"
      :api-prefix="apiPrefix"
      @changed="load"
    />
    <CoreConfigTab v-else :api-prefix="apiPrefix" :tracked-groups="trackedGroups" @saved="load" />
  </div>
</template>
