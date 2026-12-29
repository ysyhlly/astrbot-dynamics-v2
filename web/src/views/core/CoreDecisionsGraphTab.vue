<script setup lang="ts">
import { computed, nextTick, onMounted, reactive, ref, watch } from "vue";
import { apiGet, apiPost } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import { downloadTextFile } from "@/composables/useSafety";
import {
  buildSnapshotReplayPayload,
  countActiveOverrides,
  createDefaultCounterfactual,
  DECISION_LABEL_MAP,
  DECISION_LABEL_SPECS,
  formatDecisionAction,
  formatPluginBlocksSummary,
  type CounterfactualDraft,
  type DecisionLabelValue,
  type DecisionSnapshot,
} from "@/composables/decisionSnapshots";
import AppIcon from "@/components/AppIcon.vue";
import GraphReview from "./GraphReview.vue";
import ThreadTopology from "./ThreadTopology.vue";
import { groupScope, summary, threadInfo, type GraphPayload, type ThreadRuntime } from "./threadGraph";

interface DecisionRow {
  id?: number;
  decision_id?: number;
  umo?: string;
  should_reply?: boolean;
  action?: string;
  reason?: string;
  backend?: string;
  confidence?: number;
  join_probability?: number;
  created_at?: number;
  timestamp?: number;
  text_preview?: string;
}

interface DecisionsResponse {
  items?: DecisionRow[];
  total?: number;
  summary?: {
    total?: number;
    replied?: number;
    ignored?: number;
    reply_rate?: number;
    by_reason?: Record<string, number>;
  };
}

interface SnapshotsListResponse {
  content_hidden?: boolean;
  items?: DecisionSnapshot[];
  total?: number;
  label_counts?: Record<string, number>;
  participation_archive?: { total?: number };
  allowed_labels?: string[];
}

interface ReplaySide {
  decision?: { should_reply?: boolean; join_probability?: number; reason?: string; action?: string };
  routing?: Record<string, unknown>;
  shadow_blocked?: boolean;
  debounce_ms?: number;
  timeline?: Array<{ text: string; delay_ms: number; typing_ms: number }>;
  total_ms?: number;
}

interface ReplayResponse {
  input?: Record<string, unknown>;
  snapshot?: DecisionSnapshot;
  counterfactual_overrides?: Record<string, unknown>;
  current?: ReplaySide;
  draft?: ReplaySide;
  changed?: boolean;
}

const props = defineProps<{
  apiPrefix: string;
  umos: string[];
  initialUmo?: string;
  runtime?: ThreadRuntime;
}>();

const selectedUmo = ref(props.initialUmo || props.umos[0] || "");
const actionFilter = ref("");
const labelFilter = ref("");
const listMode = ref<"snapshots" | "trace">("snapshots");
const loading = ref(false);
const exporting = ref(false);
const canViewContent = ref(false);
let replayRequest = 0;
const decisions = ref<DecisionsResponse>({});
const snapshots = ref<DecisionSnapshot[]>([]);
const snapshotsTotal = ref(0);
const archiveTotal = ref(0);
let snapshotListRequest = 0;
const graph = ref<GraphPayload | null>(null);
const graphBusy = ref(false);
const graphError = ref(false);
const snapshotError = ref(false);
const graphRecords = ref<DecisionSnapshot[]>([]);
const graphRecordsError = ref(false);
const replayPanel = ref<HTMLElement>();
let graphRequest = 0;
let decisionsRequest = 0;
const filtered = computed(() => Boolean(actionFilter.value || labelFilter.value));

// Selected snapshot hydration & labeling
const activeSnapshot = ref<DecisionSnapshot | null>(null);
const snapshotDetailBusy = ref(false);
const showHistoryWindow = ref(true);
const labelBusy = ref(false);
const labelNoteDraft = ref("");

// Turn Replay A/B + Counterfactual Workbench
const replayBusy = ref(false);
const applyDraftConfig = ref(false);
const replayForm = reactive({
  text: "大家觉得周末去哪家咖啡馆比较好？",
  presence_knob: "lively",
  debounce_seconds: 1.5,
  shadow_mode: false,
  vibe_mode: "fast_banter",
  explicit_mention: false,
  explicit_reply_to_bot: false,
  sample_reply: "我可以推荐几家口碑很好的浅烘手冲店。\n顺便把路线整理好发群里！",
});
const counterfactual = reactive<CounterfactualDraft>(createDefaultCounterfactual(null));
const replayResult = ref<ReplayResponse | null>(null);

const VIBE_LABELS: Record<string, string> = {
  fast_banter: "快速碎梗 (fast_banter)",
  serious_inquiry: "严肃探讨 (serious_inquiry)",
  chill_fade: "轻松/冷场 (chill_fade)",
};

const activeOverrideCount = computed(() => countActiveOverrides(counterfactual));
const activePluginBlocks = computed(() =>
  formatPluginBlocksSummary(activeSnapshot.value?.plugin_decision_blocks),
);
const labeledSnapshotCount = computed(() => snapshots.value.filter((s) => Boolean(s.label)).length);

async function inspectGraphSnapshot(row: DecisionSnapshot) {
  if (!selectedUmo.value || row.umo !== selectedUmo.value) return;
  listMode.value = "snapshots";
  const result = selectSnapshot(row);
  await nextTick();
  if (activeSnapshot.value?.decision_id === row.decision_id && selectedUmo.value === row.umo) {
    replayPanel.value?.scrollIntoView({ block: "start" });
  }
  await result;
}

function formatTs(ts?: number | null): string {
  if (!ts) return "";
  try {
    return new Date(ts * (ts > 1e12 ? 1 : 1000)).toLocaleTimeString("zh-CN", {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  } catch {
    return "";
  }
}

function labelBadgeClass(label?: string): string {
  if (!label) return "";
  const spec = DECISION_LABEL_MAP[label];
  if (!spec) return "badge-info";
  if (spec.tone === "danger") return "badge-danger";
  if (spec.tone === "warn") return "badge-warn";
  if (spec.tone === "accent") return "badge-accent";
  return "badge-info";
}

function normalizeSnapshot(raw: Record<string, unknown>): DecisionSnapshot {
  const did = Number(raw.decision_id ?? raw.id ?? 0);
  return {
    ...(raw as unknown as DecisionSnapshot),
    decision_id: did,
    umo: String(raw.umo ?? ""),
    action: String(raw.action ?? "ignore"),
    mentioned_ids: Array.isArray(raw.mentioned_ids) ? raw.mentioned_ids.map(String) : [],
    history_window: Array.isArray(raw.history_window) ? (raw.history_window as DecisionSnapshot["history_window"]) : [],
  };
}

function syncCounterfactualFromSnapshot(snap: DecisionSnapshot | null) {
  Object.assign(counterfactual, createDefaultCounterfactual(snap));
  labelNoteDraft.value = snap?.label_note || "";
}

let snapshotRequest = 0;
async function selectSnapshot(snap: DecisionSnapshot) {
  replayRequest++;
  replayBusy.value = false;
  const current = ++snapshotRequest;
  activeSnapshot.value = snap;
  syncCounterfactualFromSnapshot(snap);
  replayResult.value = null;

  snapshotDetailBusy.value = true;
  try {
    const res = await apiGet<Record<string, unknown>>(`${props.apiPrefix}/decision-snapshot`, {
      decision_id: snap.decision_id,
    });
    const detailRaw =
      res && typeof res === "object" && "snapshot" in res && res.snapshot && typeof res.snapshot === "object"
        ? (res.snapshot as Record<string, unknown>)
        : res && typeof res === "object" && ("decision_id" in res || "trigger_text" in res)
          ? res
          : null;
    if (detailRaw && current===snapshotRequest && Number(detailRaw.decision_id ?? detailRaw.id)===snap.decision_id && detailRaw.umo===snap.umo) {
      const hydrated = normalizeSnapshot(detailRaw);
      activeSnapshot.value = hydrated;
      syncCounterfactualFromSnapshot(hydrated);
    }
  } catch {
    // Keep list-level snapshot hydrated if detail route is unavailable
  } finally {
    if(current===snapshotRequest) snapshotDetailBusy.value = false;
  }
}

function clearActiveSnapshot() {
  replayRequest++;
  replayBusy.value = false;
  snapshotRequest++;
  snapshotDetailBusy.value = false;
  activeSnapshot.value = null;
  syncCounterfactualFromSnapshot(null);
  replayResult.value = null;
}

function resetCounterfactual() {
  syncCounterfactualFromSnapshot(activeSnapshot.value);
}

function editQuoteAuthor() {
  // A manual ID replaces the name and bot flag that came from a quick preset.
  counterfactual.replyToSenderName = "";
  counterfactual.enableExplicitReplyToBot = false;
}

function applyQuickReplyTarget(mode: "bot" | "other" | "none") {
  counterfactual.enableReplyToSender = true;
  counterfactual.enableExplicitReplyToBot = true;
  if (mode === "bot") {
    counterfactual.replyToSenderId = "bot";
    counterfactual.replyToSenderName = "Bot";
    counterfactual.explicitReplyToBot = true;
  } else if (mode === "other") {
    counterfactual.replyToSenderId = "other_member_999";
    counterfactual.replyToSenderName = "小林";
    counterfactual.explicitReplyToBot = false;
  } else {
    counterfactual.replyToSenderId = "";
    counterfactual.replyToSenderName = "";
    counterfactual.explicitReplyToBot = false;
  }
}

function syncGraphReview(id:number,review:DecisionSnapshot["graph_review"],revision:number) {
  if(activeSnapshot.value?.decision_id===id) {
    activeSnapshot.value={...activeSnapshot.value,graph_review:review,graph_review_revision:revision};
  }
  const row=snapshots.value.find(s=>s.decision_id===id);
  if(row) {row.graph_review=review;row.graph_review_revision=revision;}
}

async function saveSnapshotLabel(nextLabel: DecisionLabelValue) {
  const snap = activeSnapshot.value;
  if (!snap) return;
  labelBusy.value = true;
  try {
    const res = await apiPost<Record<string, unknown>>(`${props.apiPrefix}/decision-snapshots/label`, {
      decision_id: snap.decision_id,
      label: nextLabel,
      label_note: snap.content_hidden ? undefined : labelNoteDraft.value.trim(),
    });
    const returnedSnap =
      res && typeof res === "object" && res.snapshot && typeof res.snapshot === "object"
        ? normalizeSnapshot(res.snapshot as Record<string, unknown>)
        : null;
    const labeledAt = Number(returnedSnap?.labeled_at ?? res?.labeled_at ?? Math.floor(Date.now() / 1000));
    const updated: DecisionSnapshot = returnedSnap ?? {
      ...snap,
      label: nextLabel,
      label_note: labelNoteDraft.value.trim(),
      labeled_at: nextLabel ? labeledAt : null,
    };
    if (activeSnapshot.value?.decision_id === snap.decision_id) activeSnapshot.value = { ...updated, graph_review: activeSnapshot.value.graph_review, graph_review_revision: activeSnapshot.value.graph_review_revision };
    const idx = snapshots.value.findIndex((s) => s.decision_id === snap.decision_id);
    if (idx >= 0) {
      snapshots.value[idx] = { ...snapshots.value[idx], ...updated };
    }
    if (selectedUmo.value === snap.umo) await loadSnapshots();
    const labelText = nextLabel ? (DECISION_LABEL_MAP[nextLabel]?.label ?? nextLabel) : "已清除标注";
    pushToast(`决策快照 #${snap.decision_id} 标注已保存：${labelText}`, "success");
  } catch (err) {
    pushToast(`保存标注失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    labelBusy.value = false;
  }
}

async function exportFullSnapshot() {
  const room = selectedUmo.value;
  if (!room || !canViewContent.value || exporting.value) return;
  const action = actionFilter.value, label = labelFilter.value;
  const current = () => room === selectedUmo.value && canViewContent.value &&
    action === actionFilter.value && label === labelFilter.value;
  exporting.value = true;
  try {
    if (!(await confirmAction({
      title: "导出本会话原文？", target: room,
      message: "按当前筛选导出最多 500 条快照，包括聊天原文、引用、历史、插件上下文和标注。请妥善保管文件。",
      confirmLabel: "确认导出原文",
    })) || !current()) return;
    const res = await apiPost<SnapshotsListResponse>(props.apiPrefix + "/decision-snapshots/export-content",
      { umo: room, confirmed_umo: room, include_content: true, action, label });
    if (!current() || res?.content_hidden !== false || !Array.isArray(res.items) ||
      res.items.some(row => row.umo !== room)) return;
    downloadTextFile("decision-private-" + Date.now() + ".json", JSON.stringify(res, null, 2), "application/json;charset=utf-8");
    pushToast("已导出本会话的原文快照", "success");
  } catch {
    if (current()) pushToast("原文导出失败，请检查正文开关和所选会话", "error");
  } finally { exporting.value = false; }
}

async function exportSnapshots() {
  exporting.value = true;
  try {
    const res = await apiGet<SnapshotsListResponse>(`${props.apiPrefix}/decision-snapshots/export`, {
      umo: selectedUmo.value || undefined,
      action: actionFilter.value || undefined,
      label: labelFilter.value || undefined,
      limit: 500,
    });
    if (res?.content_hidden !== true) throw new Error("后端没有确认已隐藏正文，已停止导出");
    downloadTextFile(
      `decision-snapshots-${new Date().toISOString().slice(0, 10)}.json`,
      JSON.stringify(res, null, 2),
      "application/json;charset=utf-8",
    );
    pushToast("已导出不含正文的决策快照，仍含会话与成员编号", "success");
  } catch (err) {
    pushToast(`导出快照失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    exporting.value = false;
  }
}

async function exportAnonymous() {
  const scope = selectedUmo.value;
  if (!scope || exporting.value) return;
  exporting.value = true;
  try {
    const result = await apiGet<{ format?: string; items?: unknown[]; total?: number }>(
      props.apiPrefix + "/decision-snapshots/export",
      { umo: scope, anonymous_only: true, action: actionFilter.value || undefined, limit: 2000 },
    );
    if (scope !== selectedUmo.value) return;
    if (result?.format !== "participation-v1" || !Array.isArray(result.items)) {
      throw new Error("当前后端不支持匿名标注导出");
    }
    downloadTextFile("participation-" + new Date().toISOString().slice(0,10) + ".json",
      JSON.stringify(result, null, 2), "application/json;charset=utf-8");
    pushToast("已导出 " + result.items.length + " 条匿名标注", "success");
  } catch (err) {
    pushToast(err instanceof Error ? err.message : "匿名导出失败", "error");
  } finally {
    exporting.value = false;
  }
}

async function loadSnapshots() {
  const request = ++snapshotListRequest;
  const room = selectedUmo.value;
  try {
    const res = await apiGet<SnapshotsListResponse>(`${props.apiPrefix}/decision-snapshots`, {
      umo: selectedUmo.value || undefined,
      action: actionFilter.value || undefined,
      label: labelFilter.value || undefined,
      limit: 80,
    });
    if (request !== snapshotListRequest || room !== selectedUmo.value) return;
    canViewContent.value = res?.content_hidden === false;
    if (res?.content_hidden === true) {
      if (activeSnapshot.value && !activeSnapshot.value.content_hidden) clearActiveSnapshot();
      graphRecords.value = graphRecords.value.filter(row => row.content_hidden);
    }
    archiveTotal.value = Number(res?.participation_archive?.total || 0);
    const list = (res?.items ?? []).map((item) => normalizeSnapshot(item as unknown as Record<string, unknown>))
      .filter(item => !room || item.umo === room);
    snapshotError.value = false;
    if (!filtered.value && groupScope(room)) {
      graphRecords.value = list;
      graphRecordsError.value = false;
    }
    snapshots.value = list;
    snapshotsTotal.value = res?.total ?? list.length;
    if (activeSnapshot.value) {
      const stillPresent = list.find((s) => s.decision_id === activeSnapshot.value?.decision_id);
      if (stillPresent) {
        activeSnapshot.value = { ...activeSnapshot.value, label: stillPresent.label, label_note: stillPresent.label_note };
      }
    }
  } catch {
    if (request !== snapshotListRequest || room !== selectedUmo.value) return;
    archiveTotal.value = 0;
    snapshotError.value = true;
    if (!filtered.value) { graphRecords.value = []; graphRecordsError.value = true; }
    snapshots.value = [];
    snapshotsTotal.value = 0;
  }
}

async function loadDecisions() {
  const request = ++decisionsRequest;
  const room = selectedUmo.value;
  loading.value = true;
  try {
    const [decRes] = await Promise.all([
      apiGet<DecisionsResponse>(`${props.apiPrefix}/decisions`, {
        umo: selectedUmo.value || undefined,
        action: actionFilter.value || undefined,
        limit: 50,
      }),
      loadSnapshots(),
    ]);
    if (request === decisionsRequest && room === selectedUmo.value) decisions.value = decRes ?? {};
  } catch (err) {
    if (request !== decisionsRequest || room !== selectedUmo.value) return;
    pushToast(`加载决策日志失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    if (request === decisionsRequest) loading.value = false;
  }
}

async function loadGraph() {
  const request = ++graphRequest;
  const room = selectedUmo.value;
  graphError.value = false;
  graphBusy.value = !!room;
  if (!room) {
    graph.value = null;
    return;
  }
  // Filters belong to the replay list. They must never erase a live message's evidence.
  if (filtered.value && groupScope(room)) {
    const guard = () => request === graphRequest && room === selectedUmo.value && filtered.value;
    void apiGet<SnapshotsListResponse>(props.apiPrefix + "/decision-snapshots", { umo: room, limit: 80 })
      .then(res => {
        if (!guard()) return;
        graphRecords.value = (res?.items ?? []).filter(s => s.umo === room);
        graphRecordsError.value = false;
      })
      .catch(() => {
        if (guard()) { graphRecords.value = []; graphRecordsError.value = true; }
      });
  }
  try {
    const data = await apiGet<GraphPayload>(props.apiPrefix + "/graph", { umo: room });
    if (request !== graphRequest || room !== selectedUmo.value) return;
    if (data?.umo !== room) throw new Error("会话已切换");
    graph.value = data;
  } catch {
    if (request !== graphRequest || room !== selectedUmo.value) return;
    graph.value = null;
    graphError.value = true;
  } finally {
    if (request === graphRequest) graphBusy.value = false;
  }
}

async function runReplayAB() {
  const request = ++replayRequest;
  replayBusy.value = true;
  try {
    if (activeSnapshot.value) {
      const payload = buildSnapshotReplayPayload({
        snapshot: activeSnapshot.value,
        counterfactual,
        sampleReply: replayForm.sample_reply,
        draftConfig: applyDraftConfig.value
          ? {
              presence_knob: replayForm.presence_knob,
              debounce_seconds: Number(replayForm.debounce_seconds),
              shadow_mode: replayForm.shadow_mode,
            }
          : undefined,
      });
      const data = await apiPost<ReplayResponse>(`${props.apiPrefix}/replay`, payload);
      if (request !== replayRequest || !activeSnapshot.value) return;
      replayResult.value = data;
      pushToast(
        activeOverrideCount.value > 0
          ? `快照 #${activeSnapshot.value.decision_id} 反事实对比回放完成（已覆写 ${activeOverrideCount.value} 项变量）`
          : `快照 #${activeSnapshot.value.decision_id} 历史复现回放完成`,
        "success",
      );
    } else {
      if (!replayForm.text.trim()) return;
      const data = await apiPost<ReplayResponse>(`${props.apiPrefix}/replay`, {
        text: replayForm.text.trim(),
        umo: selectedUmo.value || undefined,
        vibe_mode: replayForm.vibe_mode,
        explicit_mention: replayForm.explicit_mention,
        explicit_reply_to_bot: replayForm.explicit_reply_to_bot,
        sample_reply: replayForm.sample_reply.trim() || undefined,
        draft_config: {
          presence_knob: replayForm.presence_knob,
          debounce_seconds: Number(replayForm.debounce_seconds),
          shadow_mode: replayForm.shadow_mode,
        },
      });
      if (request !== replayRequest) return;
      replayResult.value = data;
      pushToast("A/B 决策回放完成（未修改线上状态）", "success");
    }
  } catch (err) {
    if (request !== replayRequest) return;
    pushToast(`回放失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    if (request === replayRequest) replayBusy.value = false;
  }
}

async function reloadAll() {
  await Promise.all([loadDecisions(), loadGraph()]);
}

watch(() => props.initialUmo, val => {
  if (val && val !== selectedUmo.value) selectedUmo.value = val;
});
watch(() => props.umos[0], (next, prev) => {
  if (!prev && next && !selectedUmo.value) selectedUmo.value = next;
});
watch(selectedUmo, () => {
  clearActiveSnapshot();
  canViewContent.value = false;
  archiveTotal.value = 0;
  snapshots.value = [];
  graphRecords.value = [];
  graphRecordsError.value = snapshotError.value = false;
  graph.value = null;
  decisions.value = {};
  snapshotsTotal.value = 0;
  void reloadAll();
},{flush:"sync"});
onMounted(reloadAll);
</script>

<template>
  <div class="stack">
    <!-- Filter Bar -->
    <div class="card row-between" style="padding: 12px 16px; flex-wrap: wrap; gap: 8px">
      <div class="row" style="flex-wrap: wrap; gap: 8px">
        <select v-model="selectedUmo" class="select" style="width: 220px; max-width: 100%" aria-label="选择会话">
          <option value="">全部会话</option>
          <option v-for="u in umos" :key="u" :value="u">{{ u }}</option>
        </select>
        <select v-model="actionFilter" class="select" style="width: 155px" @change="loadDecisions">
          <option value="">全部动作</option>
          <option value="reply">仅参与回复 (reply)</option>
          <option value="wait">仅等待补全 (wait)</option>
          <option value="ignore">仅保持旁听 (ignore)</option>
          <option value="ambient_self_skip">仅自弃 [SKIP]</option>
        </select>
        <select v-model="labelFilter" class="select" style="width: 155px" @change="loadSnapshots">
          <option value="">全部标注状态</option>
          <option value="unlabeled">仅未标注</option>
          <option v-for="spec in DECISION_LABEL_SPECS" :key="spec.value" :value="spec.value">
            {{ spec.label }}
          </option>
        </select>
      </div>
      <div class="row" style="flex-wrap: wrap; gap: 8px">
        <span v-if="decisions.summary" class="badge badge-accent">
          回复率 {{ Math.round((decisions.summary.reply_rate ?? 0) * 100) }}%（{{ decisions.summary.replied ?? 0 }}/{{
            decisions.summary.total ?? 0
          }}）
        </span>
        <span v-if="snapshots.length" class="badge badge-info">
          本页快照 {{ snapshotsTotal }} · 已标注 {{ labeledSnapshotCount }}
        </span>
        <button v-if="archiveTotal && selectedUmo" class="btn btn-sm" :disabled="exporting"
          title="仅含所选群和动作的人工标签及匿名特征，含已轮换的快照，最多 2000 条" @click="exportAnonymous">
          导出匿名标注 · {{ archiveTotal }}
        </button>
        <button class="btn btn-sm" :disabled="exporting" title="隐藏消息、引用和备注正文，仍保留会话与成员编号" @click="exportSnapshots">
          <AppIcon name="download" :size="13" /> {{ exporting ? "导出中..." : "导出无正文快照" }}
        </button>
        <button v-if="canViewContent && selectedUmo" class="btn btn-sm" :disabled="exporting" @click="exportFullSnapshot">
          导出本会话原文
        </button>
        <button class="btn btn-sm" :disabled="loading || graphBusy" @click="reloadAll">
          <AppIcon name="refresh" :size="13" /> 刷新
        </button>
      </div>
    </div>

    <ThreadTopology
      :scope="selectedUmo" :graph="graph" :runtime="runtime" :busy="graphBusy || loading"
      :records="graphRecords" :replay-records="snapshots" :snapshot-text-visible="listMode==='snapshots'" :active="activeSnapshot"
      :graph-error="graphError" :snapshot-error="graphRecordsError" :replay-error="snapshotError"
      @refresh="reloadAll" @inspect="inspectGraphSnapshot"
    />

    <!-- Decision Snapshots Stream + Counterfactual Replay Workbench -->
    <div class="grid-2" style="align-items: start">
      <!-- LEFT: Decision Snapshots Browser & Legacy Trace Log -->
      <section class="card stack">
        <div class="row-between" style="flex-wrap: wrap; gap: 8px">
          <div>
            <div class="eyebrow">REPRODUCIBLE DECISION SNAPSHOTS</div>
            <h3 class="card-title" style="margin-top: 2px">决策快照与人工标注队列</h3>
            <p class="card-desc">点击任意快照即刻回填完整历史上下文、引用对象与插件信号，支持一键标注与反事实复现。</p>
          </div>
          <div class="chip-bar" style="gap: 4px">
            <button
              type="button"
              class="chip"
              :class="{ active: listMode === 'snapshots' }"
              @click="listMode = 'snapshots'"
            >
              决策快照 ({{ snapshots.length }})
            </button>
            <button
              type="button"
              class="chip"
              :class="{ active: listMode === 'trace' }"
              @click="listMode = 'trace'"
            >
              追踪日志 ({{ decisions.items?.length ?? 0 }})
            </button>
          </div>
        </div>

        <!-- Mode A: Reproducible Decision Snapshots -->
        <template v-if="listMode === 'snapshots'">
          <div v-if="snapshots.length" class="snapshot-list">
            <button
              v-for="snap in snapshots"
              :key="snap.decision_id"
              type="button"
              class="snapshot-item"
              :class="{ active: activeSnapshot?.decision_id === snap.decision_id }"
              @click="selectSnapshot(snap)"
            >
              <div class="row-between" style="gap: 6px; flex-wrap: wrap">
                <div class="row" style="gap: 5px; flex-wrap: wrap">
                  <span class="badge mono" style="font-size: 10.5px">#{{ snap.decision_id }}</span>
                  <span class="badge" :class="formatDecisionAction(snap.action).badgeClass">
                    {{ formatDecisionAction(snap.action).text }}
                  </span>
                  <span v-if="snap.label" class="badge" :class="labelBadgeClass(snap.label)">
                    {{ DECISION_LABEL_MAP[snap.label]?.label ?? snap.label }}
                  </span>
                  <span v-if="threadInfo(snap)" class="badge badge-info">ThreadLM · {{ summary(threadInfo(snap)) }}</span>
                  <span v-if="snap.explicit_reply_to_bot" class="badge badge-info" style="font-size: 10.5px">引用Bot</span>
                  <span v-if="snap.explicit_mention" class="badge badge-info" style="font-size: 10.5px">@Bot</span>
                </div>
                <span class="mono muted" style="font-size: 11px">{{ formatTs(snap.created_at) }}</span>
              </div>

              <div style="font-size: 13px; font-weight: 550; line-height: 1.45">
                <span class="muted" style="font-weight: 600">{{ snap.sender_name || snap.user_id || "群友" }}：</span>
                <span>{{ (snap.trigger_text || "（无文本）").slice(0, 120) }}</span>
              </div>

              <div v-if="snap.reply_to_text || snap.reply_to_sender_name || snap.reply_to_sender_id" class="snapshot-quote-box">
                <strong>引用 ↳ {{ snap.reply_to_sender_name || snap.reply_to_sender_id || "未知对象" }}：</strong>
                <span>{{ (snap.reply_to_text || `消息 #${snap.reply_to_id || ""}`).slice(0, 96) }}</span>
              </div>

              <div class="row-between" style="gap: 6px; flex-wrap: wrap; font-size: 11px">
                <div class="row" style="gap: 5px; flex-wrap: wrap">
                  <span v-if="snap.vibe_mode" class="badge mono" style="font-size: 10px">{{ snap.vibe_mode }}</span>
                  <span v-if="snap.mpm != null" class="badge mono" style="font-size: 10px">{{ Number(snap.mpm).toFixed(1) }} MPM</span>
                  <span v-if="snap.history_window?.length" class="muted">窗口 {{ snap.history_window.length }} 条</span>
                </div>
                <span class="mono muted">{{ snap.umo }}</span>
              </div>
            </button>
          </div>
          <div v-else class="empty-state">
            <AppIcon name="history" :size="22" />
            <span>暂无匹配的决策快照（系统会自动记录 reply / wait / [SKIP] 及边界 ignore 回合）。</span>
          </div>
        </template>

        <!-- Mode B: Classic Decision Trace Timeline -->
        <template v-else>
          <div v-if="decisions.items?.length" class="timeline" style="max-height: 540px; overflow-y: auto">
            <div v-for="(d, idx) in decisions.items" :key="d.id ?? idx" class="timeline-item">
              <span class="timeline-dot" :class="{ 'is-info': !d.should_reply }" />
              <div class="row-between">
                <div class="row">
                  <span class="badge" :class="formatDecisionAction(d.action, d.should_reply).badgeClass">
                    {{ formatDecisionAction(d.action, d.should_reply).text }}
                  </span>
                  <span v-if="d.backend" class="badge mono">{{ d.backend }}</span>
                  <span v-if="(d.join_probability ?? d.confidence) != null" class="badge mono">
                    p={{ Number(d.join_probability ?? d.confidence).toFixed(2) }}
                  </span>
                </div>
                <span class="mono muted" style="font-size: 11px">{{ formatTs(d.created_at ?? d.timestamp) }}</span>
              </div>
              <div style="font-size: 12.5px; margin-top: 4px; font-weight: 550">{{ d.reason || d.action }}</div>
              <div v-if="d.umo" class="mono muted" style="font-size: 11px; margin-top: 2px">{{ d.umo }}</div>
            </div>
          </div>
          <div v-else class="empty-state">暂无决策追踪日志。</div>
        </template>
      </section>

      <!-- RIGHT: Reproducible Snapshot Inspector, Labeling & Counterfactual Replay Workbench -->
      <section ref="replayPanel" class="card stack" style="scroll-margin-top: 92px">
        <div class="row-between" style="flex-wrap: wrap; gap: 8px">
          <div>
            <div class="eyebrow">
              {{ activeSnapshot ? `SNAPSHOT #${activeSnapshot.decision_id} · COUNTERFACTUAL REPLAY` : "TURN REPLAY A/B WORKBENCH" }}
            </div>
            <h3 class="card-title" style="margin-top: 2px">
              {{ activeSnapshot ? "快照历史复现与反事实对照台" : "决策与节奏 A/B 回放工作台" }}
            </h3>
            <p class="card-desc">
              {{
                activeSnapshot
                  ? "显示本轮可用的历史、引用和归属依据。旧快照缺少的字段不会自动补造。"
                  : "从左侧点击任意快照即可进入历史复现，或直接在下方输入消息进行自由沙箱推演。"
              }}
            </p>
          </div>
          <button v-if="activeSnapshot" type="button" class="btn btn-sm" @click="clearActiveSnapshot">
            切回自由模拟
          </button>
        </div>

        <!-- Hydrated Historical Snapshot Context -->
        <template v-if="activeSnapshot">
          <div class="card-subtle stack" style="gap: 10px">
            <div class="row-between" style="flex-wrap: wrap; gap: 6px">
              <div class="row" style="gap: 6px; flex-wrap: wrap">
                <span class="badge" :class="formatDecisionAction(activeSnapshot.action).badgeClass">
                  原始结论：{{ formatDecisionAction(activeSnapshot.action).text }}
                </span>
                <span v-if="activeSnapshot.vibe_mode" class="badge mono">
                  {{ VIBE_LABELS[activeSnapshot.vibe_mode] || activeSnapshot.vibe_mode }}
                </span>
                <span v-if="activeSnapshot.mpm != null" class="badge mono">
                  {{ Number(activeSnapshot.mpm).toFixed(1) }} MPM
                </span>
                <span v-if="snapshotDetailBusy" class="badge badge-info">加载完整上下文...</span>
              </div>
              <span class="mono muted" style="font-size: 11px">{{ activeSnapshot.umo }}</span>
            </div>

            <!-- Original Trigger Utterance -->
            <div style="font-size: 13px; line-height: 1.5">
              <strong>{{ activeSnapshot.sender_name || activeSnapshot.user_id || "发言人" }}：</strong>
              <span>{{ activeSnapshot.trigger_text || "（无文本）" }}</span>
            </div>

            <!-- Captured Quoted Target -->
            <div v-if="activeSnapshot.reply_to_id || activeSnapshot.reply_to_sender_id || activeSnapshot.reply_to_text" class="snapshot-quote-box">
              <div class="row-between" style="gap: 6px; margin-bottom: 3px">
                <strong>
                  捕获引用目标：{{ activeSnapshot.reply_to_sender_name || activeSnapshot.reply_to_sender_id || "未知发送者" }}
                </strong>
                <span v-if="activeSnapshot.reply_to_sender_id" class="mono muted" style="font-size: 10.5px">
                  uid={{ activeSnapshot.reply_to_sender_id }}
                </span>
              </div>
              <div>{{ activeSnapshot.content_hidden ? "引用正文已隐藏" : activeSnapshot.reply_to_text || "（仅记录引用 ID，无原文）" }}</div>
            </div>
            <div v-else class="muted" style="font-size: 12px">
              捕获引用目标：无引用消息（explicit_reply_to_bot={{ activeSnapshot.explicit_reply_to_bot ? "true" : "false" }} · explicit_mention={{ activeSnapshot.explicit_mention ? "true" : "false" }}）
            </div>

            <div v-if="activeSnapshot.mentioned_ids?.length" class="row" style="gap: 5px; flex-wrap: wrap">
              <span class="muted" style="font-size: 11.5px">@提及成员：</span>
              <span v-for="mid in activeSnapshot.mentioned_ids" :key="mid" class="badge mono" style="font-size: 10.5px">
                @{{ mid }}
              </span>
            </div>

            <!-- Plugin Decision Blocks Summary -->
            <div v-if="activePluginBlocks.length" class="stack" style="gap: 4px">
              <span class="field-label" style="font-size: 11.5px">插件决策前注入摘要 (before_decision_context)</span>
              <div v-for="blk in activePluginBlocks" :key="blk.key" class="row" style="gap: 6px; align-items: baseline; font-size: 12px">
                <span class="badge badge-info mono" style="font-size: 10px; flex: none">{{ blk.key }}</span>
                <span class="muted" style="word-break: break-word">{{ blk.summary }}</span>
              </div>
            </div>

            <!-- Collapsible Historical Window -->
            <div v-if="activeSnapshot.history_window?.length" class="stack" style="gap: 6px">
              <button
                type="button"
                class="btn btn-sm btn-ghost"
                style="align-self: flex-start; padding: 2px 6px"
                @click="showHistoryWindow = !showHistoryWindow"
              >
                <AppIcon :name="showHistoryWindow ? 'eye-off' : 'eye'" :size="12" />
                <span>{{ showHistoryWindow ? "收起" : "展开" }}历史对话窗口（{{ activeSnapshot.history_window.length }} 条）</span>
              </button>
              <div v-if="showHistoryWindow" class="history-window-list">
                <div
                  v-for="(msg, idx) in activeSnapshot.history_window"
                  :key="msg.msg_id || msg.id || idx"
                  class="history-window-row"
                >
                  <span class="badge" :class="msg.is_bot ? 'badge-accent' : ''" style="font-size: 10px; flex: none">
                    {{ msg.sender_name || msg.user_id || (msg.is_bot ? "Bot" : "群友") }}
                  </span>
                  <span style="min-width: 0; word-break: break-word">{{ msg.text || "（空）" }}
                    <small v-if="msg.timestamp || msg.reply_to_id || msg.topic_id" class="muted" style="display:block">
                      {{ msg.timestamp ? formatTs(msg.timestamp) : "" }}
                      <span v-if="msg.reply_to_id"> · 引用 {{ msg.reply_to_id }}</span>
                      <span v-if="msg.topic_id"> · 话题 {{ msg.topic_id }}</span>
                    </small>
                  </span>
                </div>
              </div>
            </div>
          </div>

          <GraphReview @stored="syncGraphReview" :key="activeSnapshot.decision_id" :snapshot="activeSnapshot" :api-prefix="apiPrefix" :busy="snapshotDetailBusy" />
          <!-- One-Click Silence / Reply Labeling Bar -->
          <div class="card-subtle stack" style="gap: 8px">
            <div class="row-between" style="gap: 6px; flex-wrap: wrap">
              <span class="field-label">一键标注本回合决策质量</span>
              <div class="row" style="gap: 6px">
                <span v-if="activeSnapshot.label" class="badge" :class="labelBadgeClass(activeSnapshot.label)">
                  当前：{{ DECISION_LABEL_MAP[activeSnapshot.label]?.label ?? activeSnapshot.label }}
                </span>
                <button
                  v-if="activeSnapshot.label"
                  type="button"
                  class="btn btn-sm btn-ghost"
                  style="padding: 2px 6px; font-size: 11px"
                  :disabled="labelBusy"
                  @click="saveSnapshotLabel('')"
                >
                  清除标注
                </button>
              </div>
            </div>
            <div class="label-pill-bar">
              <button
                v-for="spec in DECISION_LABEL_SPECS"
                :key="spec.value"
                type="button"
                class="label-pill"
                :class="[`is-${spec.tone}`, { active: activeSnapshot.label === spec.value }]"
                :title="spec.description"
                :disabled="labelBusy"
                @click="saveSnapshotLabel(spec.value)"
              >
                <AppIcon v-if="activeSnapshot.label === spec.value" name="check" :size="12" />
                <span>{{ spec.label }}</span>
              </button>
            </div>
            <input
              v-if="!activeSnapshot.content_hidden"
              v-model="labelNoteDraft"
              type="text"
              class="input"
              style="padding: 6px 10px; font-size: 12px"
              placeholder="可选：补充简短标注备注（点击上方任一标签按钮一并保存）..."
            />
            <p v-else class="muted">正文与备注已隐藏，切换标注时会保留原备注。</p>
          </div>

          <!-- Single-Variable Counterfactual Overrides -->
          <form class="stack" style="gap: 10px" @submit.prevent="runReplayAB">
            <div class="counterfactual-box">
              <div class="row-between" style="flex-wrap: wrap; gap: 6px">
                <div>
                  <span class="field-label">单变量反事实覆写（保持原句与历史窗口不变）</span>
                  <div class="muted" style="font-size: 11.5px">勾选某一项即可单独替换该变量，与原始历史快照并排对比结果。</div>
                </div>
                <div class="row" style="gap: 6px">
                  <span class="badge" :class="activeOverrideCount > 0 ? 'badge-warn' : ''">
                    已覆写 {{ activeOverrideCount }} 项
                  </span>
                  <button type="button" class="btn btn-sm btn-ghost" @click="resetCounterfactual">重置</button>
                </div>
              </div>

              <!-- Quick quote-target presets -->
              <div class="row" style="gap: 6px; flex-wrap: wrap">
                <span class="muted" style="font-size: 11.5px">快捷切换引用目标：</span>
                <button type="button" class="btn btn-sm" style="padding: 3px 8px; font-size: 11px" @click="applyQuickReplyTarget('bot')">
                  假设引用机器人
                </button>
                <button type="button" class="btn btn-sm" style="padding: 3px 8px; font-size: 11px" @click="applyQuickReplyTarget('other')">
                  假设引用其他群友
                </button>
                <button type="button" class="btn btn-sm" style="padding: 3px 8px; font-size: 11px" @click="applyQuickReplyTarget('none')">
                  假设无引用
                </button>
              </div>

              <div class="grid-2" style="gap: 8px">
                <div class="stack" style="gap: 4px">
                  <label class="checkbox-row">
                    <input v-model="counterfactual.enableReplyToSender" type="checkbox" />
                    <span style="font-size: 12px">覆写引用发送者 ID</span>
                  </label>
                  <input
                    v-model="counterfactual.replyToSenderId"
                    @input="editQuoteAuthor"
                    type="text"
                    class="input mono"
                    style="padding: 5px 8px; font-size: 12px"
                    :disabled="!counterfactual.enableReplyToSender"
                    placeholder="如 bot 或 10002（留空清空引用）"
                  />
                </div>

                <div class="stack" style="gap: 4px">
                  <label class="checkbox-row">
                    <input v-model="counterfactual.enableVibeMode" type="checkbox" />
                    <span style="font-size: 12px">覆写历史氛围 (vibe_mode)</span>
                  </label>
                  <select
                    v-model="counterfactual.vibeMode"
                    class="select"
                    style="padding: 5px 8px; font-size: 12px"
                    :disabled="!counterfactual.enableVibeMode"
                  >
                    <option value="fast_banter">快速碎梗 (fast_banter)</option>
                    <option value="serious_inquiry">严肃探讨 (serious_inquiry)</option>
                    <option value="chill_fade">轻松/冷场 (chill_fade)</option>
                  </select>
                </div>

                <div class="stack" style="gap: 4px; grid-column: 1 / -1">
                  <label class="checkbox-row">
                    <input v-model="counterfactual.enableReplyToText" type="checkbox" />
                    <span style="font-size: 12px">覆写被引用原文 (reply_to_text)</span>
                  </label>
                  <input
                    v-model="counterfactual.replyToText"
                    type="text"
                    class="input"
                    style="padding: 5px 8px; font-size: 12px"
                    :disabled="!counterfactual.enableReplyToText"
                    placeholder="输入用于反事实对照的被引用消息正文..."
                  />
                </div>

                <div class="row" style="gap: 8px">
                  <label class="checkbox-row">
                    <input v-model="counterfactual.enableExplicitReplyToBot" type="checkbox" />
                    <span style="font-size: 12px">覆写引用Bot标志：</span>
                  </label>
                  <label class="checkbox-row">
                    <input
                      v-model="counterfactual.explicitReplyToBot"
                      type="checkbox"
                      :disabled="!counterfactual.enableExplicitReplyToBot"
                    />
                    <span class="mono" style="font-size: 11.5px">{{ counterfactual.explicitReplyToBot ? "true" : "false" }}</span>
                  </label>
                </div>

                <div class="row" style="gap: 8px">
                  <label class="checkbox-row">
                    <input v-model="counterfactual.enableExplicitMention" type="checkbox" />
                    <span style="font-size: 12px">覆写@Bot标志：</span>
                  </label>
                  <label class="checkbox-row">
                    <input
                      v-model="counterfactual.explicitMention"
                      type="checkbox"
                      :disabled="!counterfactual.enableExplicitMention"
                    />
                    <span class="mono" style="font-size: 11.5px">{{ counterfactual.explicitMention ? "true" : "false" }}</span>
                  </label>
                </div>
              </div>
            </div>

            <!-- Optional Draft Config Knobs -->
            <div class="row-between" style="flex-wrap: wrap; gap: 8px">
              <label class="checkbox-row">
                <input v-model="applyDraftConfig" type="checkbox" />
                <span style="font-size: 12px">同时叠加草稿参数实验（存在感 / 防抖 / 影子模式）</span>
              </label>
              <button type="submit" class="btn btn-primary btn-sm" :disabled="replayBusy">
                <AppIcon name="zap" :size="13" />
                <span>{{ replayBusy ? "对比推演中..." : "运行快照反事实对比回放" }}</span>
              </button>
            </div>

            <div v-if="applyDraftConfig" class="grid-3">
              <label class="field">
                <span class="field-label">草稿存在感</span>
                <select v-model="replayForm.presence_knob" class="select">
                  <option value="ghost">安静 (ghost)</option>
                  <option value="sensible">懂事 (sensible)</option>
                  <option value="lively">健谈 (lively)</option>
                </select>
              </label>
              <label class="field">
                <span class="field-label">草稿防抖 (s)</span>
                <input v-model.number="replayForm.debounce_seconds" type="number" step="any" min="0.1" max="15" class="input" />
              </label>
              <label class="checkbox-row" style="align-self: end; padding-bottom: 8px">
                <input v-model="replayForm.shadow_mode" type="checkbox" />
                <span>草稿开启影子模式</span>
              </label>
            </div>
          </form>
        </template>

        <!-- Free Sandbox Mode (no snapshot selected) -->
        <form v-else class="stack" style="gap: 10px" @submit.prevent="runReplayAB">
          <label class="field">
            <span class="field-label">模拟群聊消息</span>
            <input v-model="replayForm.text" class="input" required />
          </label>
          <label class="field">
            <span class="field-label">模拟回复草稿（换行可拆分为多段气泡）</span>
            <textarea v-model="replayForm.sample_reply" class="textarea" rows="2" />
          </label>
          <div class="grid-3">
            <label class="field">
              <span class="field-label">草稿存在感</span>
              <select v-model="replayForm.presence_knob" class="select">
                <option value="ghost">安静 (ghost)</option>
                <option value="sensible">懂事 (sensible)</option>
                <option value="lively">健谈 (lively)</option>
              </select>
            </label>
            <label class="field">
              <span class="field-label">草稿防抖 (s)</span>
              <input v-model.number="replayForm.debounce_seconds" type="number" step="any" min="0.1" max="15" class="input" />
            </label>
            <label class="field">
              <span class="field-label">模拟氛围</span>
              <select v-model="replayForm.vibe_mode" class="select">
                <option value="fast_banter">快速碎梗</option>
                <option value="serious_inquiry">严肃探讨</option>
                <option value="chill_fade">冷场衰退</option>
              </select>
            </label>
          </div>
          <div class="row" style="gap: 14px; flex-wrap: wrap">
            <label class="checkbox-row"><input v-model="replayForm.explicit_mention" type="checkbox" /> <span>@提及机器人</span></label>
            <label class="checkbox-row"><input v-model="replayForm.explicit_reply_to_bot" type="checkbox" /> <span>引用机器人</span></label>
            <label class="checkbox-row"><input v-model="replayForm.shadow_mode" type="checkbox" /> <span>草稿开启影子模式</span></label>
            <button type="submit" class="btn btn-primary btn-sm" style="margin-left: auto" :disabled="replayBusy">
              <AppIcon name="zap" :size="13" />
              <span>{{ replayBusy ? "对比推演中..." : "运行 A/B 回放" }}</span>
            </button>
          </div>
        </form>

        <!-- Side-by-Side Replay Result -->
        <div v-if="replayResult" class="stack" style="gap: 10px">
          <div class="row-between" style="flex-wrap: wrap; gap: 6px">
            <span class="field-label">{{ activeSnapshot ? "同一快照的当前配置与草稿对比" : "A/B 对比结果" }}</span>
            <div class="row" style="gap: 6px; flex-wrap: wrap">
              <span
                v-if="replayResult.counterfactual_overrides && Object.keys(replayResult.counterfactual_overrides).length"
                class="badge badge-info mono"
                style="font-size: 10.5px"
              >
                覆写：{{ Object.keys(replayResult.counterfactual_overrides).join(", ") }}
              </span>
              <span class="badge" :class="replayResult.changed ? 'badge-warn' : 'badge-accent'">
                {{ replayResult.changed ? "策略结论发生变化" : "决策结论一致" }}
              </span>
            </div>
          </div>
          <div class="grid-2" style="gap: 10px">
            <div class="diff-pane is-before stack" style="gap: 6px">
              <strong>当前会话配置</strong>
              <span v-if="replayResult.current?.shadow_blocked" class="badge badge-warn">影子模式，不发送</span>
              <div>
                结论：{{ formatDecisionAction(replayResult.current?.decision?.action, replayResult.current?.decision?.should_reply).text }}
                （p={{ Number(replayResult.current?.decision?.join_probability ?? 0).toFixed(2) }}）
              </div>
              <div class="muted">单条消息预估防抖 {{ replayResult.current?.debounce_ms ?? 0 }}ms · 含模拟打字 {{ replayResult.current?.total_ms ?? 0 }}ms</div>
              <div class="muted">{{ replayResult.current?.decision?.reason || "—" }}</div>
            </div>
            <div class="diff-pane is-after stack" style="gap: 6px">
              <strong>{{ activeSnapshot ? (activeOverrideCount > 0 ? "反事实推演" : "复现草稿") : "草稿配置" }}</strong>
              <span v-if="replayResult.draft?.shadow_blocked" class="badge badge-warn">影子模式，不发送</span>
              <div>
                结论：{{ formatDecisionAction(replayResult.draft?.decision?.action, replayResult.draft?.decision?.should_reply).text }}
                （p={{ Number(replayResult.draft?.decision?.join_probability ?? 0).toFixed(2) }}）
              </div>
              <div class="muted">单条消息预估防抖 {{ replayResult.draft?.debounce_ms ?? 0 }}ms · 含模拟打字 {{ replayResult.draft?.total_ms ?? 0 }}ms</div>
              <div class="muted">{{ replayResult.draft?.decision?.reason || "—" }}</div>
            </div>
          </div>
          <div v-if="replayResult.draft?.timeline?.length" class="stack" style="gap: 5px">
            <span class="field-label">拟人分段气泡时间轴</span>
            <div v-for="(seg, idx) in replayResult.draft.timeline" :key="idx" class="card-subtle row-between" style="padding: 7px 10px">
              <span style="font-size: 12.5px">第 {{ idx + 1 }} 段：{{ seg.text }}</span>
              <span class="badge mono">等待 {{ seg.delay_ms }}ms · 输入 {{ seg.typing_ms }}ms</span>
            </div>
          </div>
        </div>
      </section>
    </div>
  </div>
</template>
