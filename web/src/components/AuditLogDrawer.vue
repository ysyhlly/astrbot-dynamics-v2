<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { apiGet } from "@/api/client";
import AppIcon from "@/components/AppIcon.vue";
import BaseDrawer from "@/components/BaseDrawer.vue";

interface AuditEntry {
  id?: number;
  ts?: number;
  created_at?: number;
  actor?: string;
  domain?: string;
  action?: string;
  detail?: unknown;
}

const props = defineProps<{ open: boolean }>();
const emit = defineEmits<{ close: [] }>();

const loading = ref(false);
const loadError = ref("");
const entries = ref<AuditEntry[]>([]);
const domainFilter = ref("");

const DOMAIN_LABELS: Record<string, string> = {
  core: "对话调度",
  memory: "记忆群史",
  world: "世界视野",
  visual: "视觉工坊",
  steam: "Steam 监控",
  slots: "策略槽位",
};

const filtered = computed(() => {
  if (!domainFilter.value) return entries.value;
  return entries.value.filter((e) => (e.domain || "") === domainFilter.value);
});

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

function formatDetail(detail: unknown): string {
  if (detail == null || detail === "") return "";
  if (typeof detail === "string") return detail;
  try {
    return JSON.stringify(detail, null, 2);
  } catch {
    return String(detail);
  }
}

async function loadAudit() {
  loading.value = true;
  loadError.value = "";
  try {
    const res = await apiGet<{ items?: AuditEntry[]; logs?: AuditEntry[] } | AuditEntry[]>(
      "/api/dynamics/core/audit",
      { limit: 100 },
    );
    if (Array.isArray(res)) {
      entries.value = res;
    } else {
      entries.value = res?.items ?? res?.logs ?? [];
    }
  } catch (err) {
    loadError.value = err instanceof Error ? err.message : String(err || "加载审计日志失败");
  } finally {
    loading.value = false;
  }
}

watch(
  () => props.open,
  (val) => {
    if (val) void loadAudit();
  },
);
</script>

<template>
  <BaseDrawer
    :open="open"
    title="管理操作审计日志"
    subtitle="记录近期配置修改、策略槽位切换与高危删除操作（最多保留 500 条）。"
    width="560px"
    @close="emit('close')"
  >
    <div class="row-between" style="flex-wrap: wrap; gap: 8px">
      <div class="chip-bar">
        <button class="chip" :class="{ active: domainFilter === '' }" @click="domainFilter = ''">
          全部（{{ entries.length }}）
        </button>
        <button
          v-for="(label, key) in DOMAIN_LABELS"
          :key="key"
          class="chip"
          :class="{ active: domainFilter === key }"
          @click="domainFilter = key"
        >
          {{ label }}
        </button>
      </div>
      <button class="btn btn-sm" :disabled="loading" @click="loadAudit">
        <AppIcon name="refresh" :size="13" /> 刷新
      </button>
    </div>

    <div v-if="loadError" class="alert alert-danger" style="justify-content: space-between; align-items: center">
      <span>加载审计日志失败：{{ loadError }}</span>
      <button type="button" class="btn btn-sm" :disabled="loading" @click="loadAudit">重试</button>
    </div>

    <div v-if="loading && !entries.length" class="stack">
      <div v-for="n in 5" :key="n" class="skeleton" style="height: 64px" />
    </div>

    <div v-else-if="filtered.length" class="timeline">
      <div v-for="(item, idx) in filtered" :key="item.id ?? idx" class="timeline-item">
        <span class="timeline-dot" />
        <div class="row-between" style="gap: 8px">
          <div class="row" style="gap: 6px; flex-wrap: wrap">
            <span class="badge badge-info">{{ DOMAIN_LABELS[item.domain || ""] || item.domain || "系统" }}</span>
            <strong class="mono" style="font-size: 12.5px">{{ item.action || "操作" }}</strong>
            <span v-if="item.actor" class="badge">{{ item.actor }}</span>
          </div>
          <span class="muted mono" style="font-size: 11px">{{ formatTs(item.created_at || item.ts) }}</span>
        </div>
        <pre
          v-if="formatDetail(item.detail)"
          class="mono muted"
          style="margin: 6px 0 0; font-size: 11.5px; white-space: pre-wrap; word-break: break-word"
        >{{ formatDetail(item.detail) }}</pre>
      </div>
    </div>

    <div v-else class="empty-state">
      <AppIcon name="history" :size="24" />
      <span>暂无符合条件的管理审计记录。</span>
    </div>
  </BaseDrawer>
</template>
