<script setup lang="ts">
import { computed, onMounted, onScopeDispose, ref, watch } from "vue";
import { apiGet } from "@/api/client";
import { pushToast, useDynamics } from "@/composables/useDynamics";
import { navigate, position } from "@/composables/consoleNavigation";
import { confirmDiscardDirty } from "@/composables/useSafety";
import { useLatestRequest } from "@/composables/useLatestRequest";
import AppIcon from "@/components/AppIcon.vue";
import CoreSessionsTab, { type HealthSnapshot, type SessionItem } from "@/views/core/CoreSessionsTab.vue";
import CoreDecisionsGraphTab from "@/views/core/CoreDecisionsGraphTab.vue";
import CorePromptXrayTab from "@/views/core/CorePromptXrayTab.vue";
import CoreTokensTab from "@/views/core/CoreTokensTab.vue";
import CoreConfigTab from "@/views/core/CoreConfigTab.vue";
import LaunchTab from "@/views/core/LaunchTab.vue";
import ModelCenter from "@/views/core/ModelCenter.vue";
import GroupActivityTab from "@/views/core/GroupActivityTab.vue";
import QualitySample from "@/views/core/QualitySample.vue";
import DeliveryHealth, { type RuntimeMetrics } from "@/views/core/DeliveryHealth.vue";

import type { ThreadRuntime } from "@/views/core/threadGraph";

interface CoreOverview extends RuntimeMetrics {
  threadlm?: ThreadRuntime;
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
  budget?: HealthSnapshot["budget"];
  gateway?: { bg_queue_size?: number; bg_queue_depth?: number };
}

const props = defineProps<{ apiPrefix: string }>();
const { requestedCoreSubtab } = useDynamics();

type CoreSubtab = "sessions" | "decisions" | "xray" | "tokens" | "backup" | "launch" | "models" | "group-work";
const subtab = ref<CoreSubtab>(position?.value.tab === "core" ? position.value.sub as CoreSubtab : "sessions");
const coreTabs = [
  {id:"sessions",label:"群聊与会话",icon:"users"}, {id:"models",label:"模型中心",icon:"cpu"},
  {id:"decisions",label:"图谱与回放",icon:"activity"},
  {id:"xray",label:"上下文",icon:"eye"}, {id:"tokens",label:"用量统计",icon:"zap"},
  {id:"group-work",label:"群资料与事务",icon:"book"}, {id:"launch",label:"接入向导",icon:"settings"},
  {id:"backup",label:"预设与备份",icon:"sliders"},
] as const;
const loadError = ref("");

async function selectSubtab(next: CoreSubtab) {
  if (next === subtab.value) return;
  if (typeof navigate === "function" ? await navigate({tab:"core", sub:next}) : await confirmDiscardDirty("切换子标签页")) subtab.value = next;
}
const loading = ref(false);
const overview = ref<CoreOverview>({});
const sessions = ref<SessionItem[]>([]);
const health = ref<HealthSnapshot | null>(null);
const inspectUmo = ref("");
const needsSetup = computed(() => health.value?.warnings?.find(w =>
  ["empty_scope", "missing_jev", "missing_rerank", "no_chat", "missing_reply", "missing_local"].includes(w.code ?? ""))?.message);

const PRESENCE_LABELS: Record<string, string> = {
  ghost: "安静",
  sensible: "懂事",
  lively: "健谈",
};

// Both endpoints expose the running scheduler. Older panels used in_flight and max_concurrency/limit.
function budgetValue(keys: string[], minimum: number): number | undefined {
  for (const budget of [overview.value.budget, health.value?.budget]) {
    for (const key of keys) {
      const value = budget?.[key];
      if (typeof value === "number" && Number.isSafeInteger(value) && value >= minimum) return value;
    }
  }
}
const inFlightCount = computed(() => budgetValue(["active", "in_flight"], 0));
const maxConcurrency = computed(() => budgetValue(["capacity", "max_concurrency", "limit"], 1));
const budgetPct = computed(() => {
  const active = inFlightCount.value, capacity = maxConcurrency.value;
  if (active == null || capacity == null) return undefined;
  return Math.min(100, Math.round((active / capacity) * 100));
});
const umos = computed(() => sessions.value.map((s) => s.umo));
const trackedGroups = computed(() =>
  Array.from(new Set(sessions.value.filter(s => s.group_id && !s.is_private).map(s => s.scope_key || s.umo))),
);

function formatUptime(sec?: number): string {
  if (!sec || sec < 0) return "—";
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  return h > 0 ? h + "小时" + m + "分" : m + "分";
}

const beginOverview = useLatestRequest();
async function load() {
  const latest = beginOverview();
  loading.value = true;
  loadError.value = "";
  try {
    const [ov, sessRes, healthRes] = await Promise.all([
      apiGet<CoreOverview>(`${props.apiPrefix}/overview`),
      apiGet<{ items?: SessionItem[] }>(`${props.apiPrefix}/sessions`).catch(() => ({ items: [] })),
      apiGet<HealthSnapshot>(`${props.apiPrefix}/health`).catch(() => null),
    ]);
    if (!latest()) return;
    overview.value = ov ?? {};
    sessions.value = sessRes?.items ?? [];
    health.value = healthRes;
  } catch (err) {
    if (!latest()) return;
    loadError.value = "未能更新核心状态，请刷新重试。";
    pushToast(`加载核心总览失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    if (latest()) loading.value = false;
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
  if (!await navigate({tab:"core", sub:"decisions", room:umo})) return;
  inspectUmo.value = umo;
  subtab.value = "decisions";
}

function consumeRequestedSubtab() {
  const req = requestedCoreSubtab.value;
  if (req && coreTabs.some(t => t.id === req)) {
    void selectSubtab(req as CoreSubtab);
    requestedCoreSubtab.value = "";
  }
}

watch(requestedCoreSubtab, consumeRequestedSubtab);

onMounted(() => {
  consumeRequestedSubtab();
  void load();
  window.addEventListener("focus", load);
});
onScopeDispose(() => window.removeEventListener("focus", load));
</script>

<template>
  <div class="stack">
    <div class="ds-kpi core-kpis" aria-label="核心运行统计">
      <div>
        <span class="label"><AppIcon name="users" :size="16"/>活跃会话</span>
        <strong>{{ overview.active_sessions ?? sessions.length }}</strong>
        <small>{{ overview.cooling_sessions ?? 0 }} 个冷却中 · {{ trackedGroups.length }} 个群</small>
      </div>
      <div>
        <span class="label"><AppIcon name="sparkles" :size="16"/>参与策略</span>
        <strong>{{ PRESENCE_LABELS[overview.presence_knob || "sensible"] }}</strong>
        <small>{{ overview.enabled === false ? "调度已暂停" : overview.shadow_mode ? "影子模式" : "正式接管" }} · 合并窗口 {{ overview.debounce_seconds ?? "—" }} 秒</small>
      </div>
      <div>
        <span class="label"><AppIcon name="cpu" :size="16"/>并发任务</span>
        <strong>{{ inFlightCount ?? "—" }} <span class="ds-meta">/ {{ maxConcurrency ?? "—" }}</span></strong>
        <small>{{ overview.pending_fragments ?? 0 }} 个片段待合并<span v-if="budgetPct != null"> · {{ budgetPct }}% 占用</span></small>
      </div>
      <button type="button" title="查看 Token 用量" @click="selectSubtab('tokens')">
        <span class="label"><AppIcon name="zap" :size="16"/>今日 Token</span>
        <strong>{{ overview.today_tokens == null ? '—' : fmtCompact(overview.today_tokens) }}</strong>
        <small>调用 {{ overview.today_calls ?? '—' }} 次 · 已运行 {{ formatUptime(overview.uptime_seconds) }}</small>
      </button>
    </div>
    <div class="ds-section-bar">
      <nav class="ds-sections" aria-label="核心功能">
        <button v-for="t in coreTabs" :key="t.id" :class="{ active: subtab === t.id }"
          :aria-current="subtab === t.id ? 'page' : undefined" @click="selectSubtab(t.id)">
          <AppIcon :name="t.icon" :size="16"/>{{ t.label }}
        </button>
      </nav>
      <button class="btn btn-sm btn-ghost" title="刷新概览" aria-label="刷新概览" :disabled="loading" @click="load">
        <AppIcon name="refresh" :size="14"/><span>{{ loading ? "更新中" : "刷新概览" }}</span>
      </button>
    </div>
    <div v-if="loadError" class="alert alert-warn" role="status">{{ loadError }}</div>

    <div v-if="subtab === 'sessions' && needsSetup" class="alert alert-warn row-between" role="status">
      <span>{{ needsSetup }}</span>
      <button type="button" class="btn btn-sm" @click="selectSubtab('launch')">检查接入</button>
    </div>
    <QualitySample v-if="subtab === 'decisions'" :api-prefix="apiPrefix" />
    <DeliveryHealth v-if="subtab === 'sessions' && (overview.build || overview.qq_receipts)" :metrics="overview" />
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
      :runtime="overview.threadlm"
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
    <GroupActivityTab v-else-if="subtab === 'group-work'" :api-prefix="apiPrefix" />
    <ModelCenter v-else-if="subtab === 'models'" :api-prefix="apiPrefix" @saved="load" />
    <LaunchTab v-else-if="subtab === 'launch'" :api-prefix="apiPrefix" @saved="load" />
    <CoreConfigTab v-else :api-prefix="apiPrefix" :tracked-groups="trackedGroups" @saved="load" />
  </div>
</template>




