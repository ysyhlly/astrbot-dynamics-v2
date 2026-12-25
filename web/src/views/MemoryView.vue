<script setup lang="ts">
import { computed, nextTick, onMounted, ref } from "vue";
import { apiGet } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmDiscardDirty } from "@/composables/useSafety";
import { useLatestRequest } from "@/composables/useLatestRequest";
import AppIcon from "@/components/AppIcon.vue";
import SchemaConfigEditor from "@/components/SchemaConfigEditor.vue";
import MemoryRecordsTab from "@/views/memory/MemoryRecordsTab.vue";
import MemoryLearningTab from "@/views/memory/MemoryLearningTab.vue";
import MemoryChronicleTab from "@/views/memory/MemoryChronicleTab.vue";

interface MemoryStats {
  umos?: string[];
  evidence_total?: number;
  memories_active?: number;
  reviews_pending?: number;
  traits_active?: number;
  events_admitted?: number;
  culture_approved?: number;
  volumes_total?: number;
  biographies_total?: number;
  relations_total?: number;
  hidden_targets_total?: number;
  active_retriever?: string;
  active_reranker?: string;
  by_atom_type?: Record<string, number>;
  by_status?: Record<string, number>;
}

const props = defineProps<{ apiPrefix: string }>();

const subtab = ref<"records" | "learning" | "chronicle" | "config">("records");
const loading = ref(false);
const stats = ref<MemoryStats>({});
const umoFilter = ref("");

const ATOM_COLORS: Record<string, { label: string; color: string }> = {
  factual: { label: "事实", color: "var(--ds-accent)" },
  episodic: { label: "情景", color: "var(--ds-terracotta)" },
  relational: { label: "关系", color: "var(--ds-info)" },
  preference: { label: "偏好", color: "var(--ds-warning)" },
  planned: { label: "计划", color: "#6b5ca5" },
  unknown: { label: "其他", color: "var(--ds-muted)" },
};

const atomBreakdown = computed(() => {
  const src = stats.value.by_atom_type ?? {};
  const entries = Object.entries(src).filter(([, v]) => v > 0);
  const total = entries.reduce((sum, [, v]) => sum + v, 0);
  return entries.map(([key, count]) => ({
    key,
    label: ATOM_COLORS[key]?.label || key,
    color: ATOM_COLORS[key]?.color || "var(--ds-muted)",
    count,
    pct: total > 0 ? Math.max(4, Math.round((count / total) * 100)) : 0,
  }));
});

const statusBreakdown = computed(() => {
  const src = stats.value.by_status ?? {};
  const labels: Record<string, { label: string; cls: string }> = {
    active: { label: "生效中", cls: "badge-accent" },
    dormant: { label: "已归档", cls: "badge-warn" },
    expired: { label: "已过期", cls: "badge-warn" },
    superseded: { label: "已被替代", cls: "badge-info" },
    forgotten: { label: "已遗忘", cls: "badge-danger" },
  };
  return Object.entries(src)
    .filter(([, v]) => v > 0)
    .map(([key, count]) => ({
      key,
      label: labels[key]?.label || key,
      cls: labels[key]?.cls || "",
      count,
    }));
});

const recordsRef = ref<InstanceType<typeof MemoryRecordsTab> | null>(null);
const learningRef = ref<InstanceType<typeof MemoryLearningTab> | null>(null);
const chronicleRef = ref<InstanceType<typeof MemoryChronicleTab> | null>(null);

const availableUmos = computed(() => stats.value.umos ?? []);
const quickUmos = computed(() => availableUmos.value.slice(0, 5));

const beginStats = useLatestRequest();
async function loadStats() {
  const latest = beginStats();
  const room = umoFilter.value;
  try {
    const res = await apiGet<MemoryStats>(`${props.apiPrefix}/stats`, {
      umo: room || undefined,
    });
    if (!latest() || room !== umoFilter.value) return;
    stats.value = res ?? {};
  } catch (err) {
    if (!latest() || room !== umoFilter.value) return;
    pushToast(`加载记忆总览失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function selectUmo(next: string) {
  if (next !== umoFilter.value) stats.value = { umos: availableUmos.value };
  umoFilter.value = next;
  await loadStats();
}

async function refreshActive() {
  loading.value = true;
  try {
    await loadStats();
    if (subtab.value === "records") await recordsRef.value?.refresh();
    else if (subtab.value === "learning") await learningRef.value?.refresh();
    else if (subtab.value === "chronicle") await chronicleRef.value?.refresh();
  } finally {
    loading.value = false;
  }
}

async function selectSubtab(next: "records" | "learning" | "chronicle" | "config") {
  if (subtab.value === next) return;
  const ok = await confirmDiscardDirty("切换子标签页");
  if (!ok) return;
  subtab.value = next;
}

async function handleJumpBiography(memberId: string, memberName?: string) {
  await selectSubtab("chronicle");
  if (subtab.value !== "chronicle") return;
  await nextTick();
  chronicleRef.value?.openBiographiesFor(memberId, memberName);
}

onMounted(() => {
  void loadStats();
});
</script>

<template>
  <div class="stack">
    <div class="row-between">
      <div>
        <h2 class="section-heading">群间记忆 · 证据、学习与群史</h2>
        <p class="card-desc">
          结构化记忆与原始证据全生命周期管理、可调权重混合召回验证、学习特质版本回滚与群聊纪事档案。
        </p>
      </div>
      <button class="btn" :disabled="loading" @click="refreshActive">
        <AppIcon name="refresh" :size="14" />
        <span>刷新</span>
      </button>
    </div>

    <!-- Unified Hairline KPI Strip -->
    <div class="kpi-strip">
      <div class="kpi-cell">
        <div class="kpi-cell-label">
          <span>生效记忆与证据</span>
          <AppIcon name="brain" :size="14" />
        </div>
        <div class="kpi-cell-value">{{ stats.memories_active ?? 0 }}</div>
        <div class="kpi-cell-sub">原始证据回合：{{ stats.evidence_total ?? 0 }}</div>
      </div>

      <div class="kpi-cell">
        <div class="kpi-cell-label">
          <span>待审核与特质</span>
          <AppIcon name="shield" :size="14" />
        </div>
        <div class="kpi-cell-value">{{ stats.reviews_pending ?? 0 }}</div>
        <div class="kpi-cell-sub">
          特质 {{ stats.traits_active ?? 0 }} · 社交关系 {{ stats.relations_total ?? 0 }}
        </div>
      </div>

      <div class="kpi-cell">
        <div class="kpi-cell-label">
          <span>群聊纪事卷宗</span>
          <AppIcon name="book" :size="14" />
        </div>
        <div class="kpi-cell-value">{{ stats.volumes_total ?? 0 }} 卷</div>
        <div class="kpi-cell-sub">
          事件 {{ stats.events_admitted ?? 0 }} · 传记 {{ stats.biographies_total ?? 0 }} · 梗 {{ stats.culture_approved ?? 0 }}
        </div>
      </div>

      <div class="kpi-cell">
        <div class="kpi-cell-label">
          <span>召回槽位与隐私盾</span>
          <AppIcon name="sliders" :size="14" />
        </div>
        <div class="kpi-cell-value" style="font-size: 18px">{{ stats.active_retriever || "builtin" }}</div>
        <div class="kpi-cell-sub">
          重排 {{ stats.active_reranker || "builtin" }} · 隐藏 {{ stats.hidden_targets_total ?? 0 }} 项
        </div>
      </div>
    </div>

    <!-- Memory Type & Status Distribution Bar -->
    <div v-if="atomBreakdown.length || statusBreakdown.length" class="card stack" style="padding: 12px 16px; gap: 8px">
      <div class="row-between" style="flex-wrap: wrap; gap: 8px">
        <div class="row" style="gap: 8px; flex-wrap: wrap">
          <span class="field-label">记忆类型分布</span>
          <span
            v-for="seg in atomBreakdown"
            :key="seg.key"
            class="badge"
            style="font-size: 11px"
          >
            <span class="dot" :style="{ color: seg.color }" />
            {{ seg.label }} {{ seg.count }}
          </span>
        </div>
        <div v-if="statusBreakdown.length" class="row" style="gap: 6px; flex-wrap: wrap">
          <span v-for="st in statusBreakdown" :key="st.key" class="badge" :class="st.cls" style="font-size: 11px">
            {{ st.label }} {{ st.count }}
          </span>
        </div>
      </div>
      <div v-if="atomBreakdown.length" class="dist-bar">
        <div
          v-for="seg in atomBreakdown"
          :key="seg.key"
          class="dist-seg"
          :title="`${seg.label}: ${seg.count} 条`"
          :style="{ width: `${seg.pct}%`, background: seg.color }"
        />
      </div>
    </div>

    <!-- UMO Pill Switcher Bar -->
    <div v-if="availableUmos.length" class="card" style="padding: 12px 16px">
      <div class="row-between">
        <div class="chip-bar">
          <span class="muted" style="font-size: 12px; font-weight: 600; margin-right: 4px">会话范围：</span>
          <button class="chip" :class="{ active: umoFilter === '' }" @click="selectUmo('')">
            全部会话（{{ availableUmos.length }}）
          </button>
          <button
            v-for="u in quickUmos"
            :key="u"
            class="chip mono"
            :class="{ active: umoFilter === u }"
            @click="selectUmo(u)"
          >
            {{ u }}
          </button>
        </div>
        <select
          v-if="availableUmos.length > 5"
          :value="umoFilter"
          class="select"
          style="width: 220px"
          @change="selectUmo(($event.target as HTMLSelectElement).value)"
        >
          <option value="">切换其他会话...</option>
          <option v-for="u in availableUmos" :key="u" :value="u">{{ u }}</option>
        </select>
      </div>
    </div>

    <!-- Main Sub-tabs -->
    <div class="subtabs">
      <button class="subtab" :class="{ active: subtab === 'records' }" @click="selectSubtab('records')">
        <AppIcon name="message" :size="14" />
        <span>记忆、证据与召回</span>
        <span class="subtab-count">{{ stats.memories_active ?? 0 }}</span>
      </button>
      <button class="subtab" :class="{ active: subtab === 'learning' }" @click="selectSubtab('learning')">
        <AppIcon name="shield" :size="14" />
        <span>学习特质、审核与成员</span>
        <span v-if="stats.reviews_pending" class="subtab-count">{{ stats.reviews_pending }}</span>
      </button>
      <button class="subtab" :class="{ active: subtab === 'chronicle' }" @click="selectSubtab('chronicle')">
        <AppIcon name="book" :size="14" />
        <span>群聊纪事与隐私盾</span>
        <span v-if="stats.volumes_total" class="subtab-count">{{ stats.volumes_total }}</span>
      </button>
      <button class="subtab" :class="{ active: subtab === 'config' }" @click="selectSubtab('config')">
        <AppIcon name="sliders" :size="14" />
        <span>记忆参数设置</span>
      </button>
    </div>

    <MemoryRecordsTab
      v-if="subtab === 'records'"
      ref="recordsRef"
      :api-prefix="apiPrefix"
      :umo="umoFilter"
      :available-umos="availableUmos"
      @changed="loadStats"
    />
    <MemoryLearningTab
      v-else-if="subtab === 'learning'"
      ref="learningRef"
      :api-prefix="apiPrefix"
      :umo="umoFilter"
      :available-umos="availableUmos"
      @changed="loadStats"
      @jump-biography="handleJumpBiography"
    />
    <MemoryChronicleTab
      v-else-if="subtab === 'chronicle'"
      ref="chronicleRef"
      :api-prefix="apiPrefix"
      :umo="umoFilter"
      :available-umos="availableUmos"
      @changed="loadStats"
    />
    <SchemaConfigEditor
      v-else
      :api-prefix="apiPrefix"
      domain="memory"
      title="记忆、提取与召回参数设置"
      subtitle="实时持久化修改 BM25 权重、提取批次、文风及向量/重排开关（默认防误触锁定）。"
      :reset-body="{ reset: true }"
      @saved="loadStats"
    />
  </div>
</template>


