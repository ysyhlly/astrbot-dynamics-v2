<script setup lang="ts">
import { onMounted, reactive, ref, watch } from "vue";
import { apiGet, apiPost, resolveClampedPageOffset } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import { logAudit } from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import BaseModal from "@/components/BaseModal.vue";

export interface MemoryRecord {
  id: number;
  umo: string;
  persona_id?: string;
  atom_type: string;
  content: string;
  entities?: string[];
  evidence_ids?: number[];
  importance?: number;
  confidence?: number;
  decay_type?: string;
  ttl_days?: number;
  reinforcement_count?: number;
  status: string;
  created_at?: number;
  last_accessed_at?: number;
}

export interface EvidenceTurn {
  id: number;
  umo: string;
  sender_id?: string;
  sender_name?: string;
  role?: string;
  text: string;
  extracted?: boolean;
  hidden?: boolean;
  timestamp?: number;
}

export interface RecallHit {
  memory_id?: number;
  content: string;
  score: number;
  bm25_score?: number | null;
  vector_score?: number | null;
  rerank_score?: number | null;
  temporal_score?: number;
  atom_type?: string;
  evidence_ids?: number[];
  evidence?: Array<{ id?: number; sender_name?: string; text?: string }>;
  conflicts?: Array<Record<string, unknown>>;
}

const props = defineProps<{
  apiPrefix: string;
  umo: string;
  availableUmos: string[];
}>();

const emit = defineEmits<{ changed: [] }>();

const ATOM_TYPE_LABELS: Record<string, string> = {
  factual: "事实记忆",
  episodic: "情景事件",
  relational: "人物关系",
  preference: "偏好习惯",
  planned: "计划待办",
  unknown: "其他",
};

const MEMORY_STATUS_LABELS: Record<string, string> = {
  active: "生效中",
  dormant: "已归档",
  expired: "已过期",
  superseded: "已被替代",
  forgotten: "已遗忘",
};

const PAGE_SIZE = 50;
const innerSection = ref<"memories" | "evidence" | "recall">("memories");

// Memories state
const memoriesLoading = ref(false);
const memories = ref<MemoryRecord[]>([]);
const memoriesTotal = ref(0);
const memoriesOffset = ref(0);
const memoryFilters = reactive({ status: "active", atom_type: "", q: "" });

const memoryModalOpen = ref(false);
const editingMemoryId = ref<number | null>(null);
const memorySaving = ref(false);
const memoryForm = reactive({
  umo: "",
  content: "",
  atom_type: "factual",
  entitiesText: "",
  importance: 0.6,
  confidence: 0.8,
  status: "active",
});

// Evidence state
const evidenceLoading = ref(false);
const evidence = ref<EvidenceTurn[]>([]);
const evidenceTotal = ref(0);
const evidenceOffset = ref(0);
const evidenceFilters = reactive({ q: "", sender_id: "", include_hidden: false });
const extracting = ref(false);
const extractBatchSize = ref(12);
const extractMinTurns = ref(4);

const evidenceModalOpen = ref(false);
const editingEvidence = ref<EvidenceTurn | null>(null);
const evidenceEditText = ref("");
const evidenceEditHidden = ref(false);
const evidenceSaving = ref(false);

// Recall state
const recallQuery = ref("");
const recallTopK = ref(8);
const recallBm25Weight = ref(0.5);
const recallAgreementBonus = ref(0.15);
const recallUseVector = ref(true);
const recallUseRerank = ref(true);
const recallLoading = ref(false);
const recallMeta = ref<{ retriever?: string; reranker?: string }>({});
const recallHits = ref<RecallHit[]>([]);
const expandedHits = reactive<Record<number, boolean>>({});

function defaultUmo(): string {
  return props.umo.trim() || props.availableUmos[0] || "";
}

function monogram(name?: string): string {
  const s = (name || "?").trim();
  return s ? s.slice(0, 1).toUpperCase() : "?";
}

function formatTs(ts?: number): string {
  if (!ts) return "";
  try {
    return new Date(ts * (ts > 1e12 ? 1 : 1000)).toLocaleString("zh-CN", {
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
    });
  } catch {
    return "";
  }
}

function clampPct(v?: number | null): number {
  if (v == null || !Number.isFinite(v)) return 0;
  return Math.max(0, Math.min(100, Math.round(v * 100)));
}

async function loadMemories(resetOffset = false, allowClampRetry = true) {
  if (resetOffset) memoriesOffset.value = 0;
  memoriesLoading.value = true;
  try {
    const res = await apiGet<{ items?: MemoryRecord[]; total?: number }>(`${props.apiPrefix}/memories`, {
      umo: props.umo || undefined,
      status: memoryFilters.status || "all",
      atom_type: memoryFilters.atom_type || undefined,
      q: memoryFilters.q.trim() || undefined,
      limit: PAGE_SIZE,
      offset: memoriesOffset.value,
    });
    const items = res?.items ?? [];
    const total = res?.total ?? items.length;
    memories.value = items;
    memoriesTotal.value = total;
    const clamped = resolveClampedPageOffset(memoriesOffset.value, items.length, total, PAGE_SIZE);
    if (clamped.nextOffset !== memoriesOffset.value) {
      memoriesOffset.value = clamped.nextOffset;
      if (clamped.shouldReload && allowClampRetry) {
        await loadMemories(false, false);
      }
    }
  } catch (err) {
    pushToast(`加载记忆条目失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    memoriesLoading.value = false;
  }
}

function pageMemories(delta: number) {
  const next = Math.max(0, memoriesOffset.value + delta * PAGE_SIZE);
  if (next >= memoriesTotal.value && delta > 0) return;
  memoriesOffset.value = next;
  void loadMemories(false);
}

function openCreateMemory() {
  editingMemoryId.value = null;
  memoryForm.umo = defaultUmo();
  memoryForm.content = "";
  memoryForm.atom_type = "factual";
  memoryForm.entitiesText = "";
  memoryForm.importance = 0.6;
  memoryForm.confidence = 0.8;
  memoryForm.status = "active";
  memoryModalOpen.value = true;
}

function openEditMemory(m: MemoryRecord) {
  editingMemoryId.value = m.id;
  memoryForm.umo = m.umo;
  memoryForm.content = m.content;
  memoryForm.atom_type = m.atom_type || "factual";
  memoryForm.entitiesText = (m.entities ?? []).join(", ");
  memoryForm.importance = m.importance ?? 0.6;
  memoryForm.confidence = m.confidence ?? 0.8;
  memoryForm.status = m.status || "active";
  memoryModalOpen.value = true;
}

async function saveMemory() {
  if (!memoryForm.content.trim()) {
    pushToast("请填写记忆内容", "error");
    return;
  }
  const entities = memoryForm.entitiesText
    .split(/[,，\s]+/)
    .map((s) => s.trim())
    .filter(Boolean);
  memorySaving.value = true;
  try {
    if (editingMemoryId.value == null) {
      if (!memoryForm.umo.trim()) {
        pushToast("请填写所属会话 UMO", "error");
        return;
      }
      await apiPost(`${props.apiPrefix}/memories/create`, {
        umo: memoryForm.umo.trim(),
        content: memoryForm.content.trim(),
        atom_type: memoryForm.atom_type,
        entities,
        importance: Number(memoryForm.importance),
        confidence: Number(memoryForm.confidence),
      });
      pushToast("已新建记忆条目并写入 FTS5 索引", "success");
    } else {
      await apiPost(`${props.apiPrefix}/memories/update`, {
        memory_id: editingMemoryId.value,
        content: memoryForm.content.trim(),
        atom_type: memoryForm.atom_type,
        entities,
        importance: Number(memoryForm.importance),
        confidence: Number(memoryForm.confidence),
        status: memoryForm.status,
      });
      pushToast(`已更新记忆 #${editingMemoryId.value}`, "success");
    }
    memoryModalOpen.value = false;
    await loadMemories();
    emit("changed");
  } catch (err) {
    pushToast(`保存记忆失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    memorySaving.value = false;
  }
}

async function toggleMemoryArchive(m: MemoryRecord) {
  const nextStatus = m.status === "active" ? "dormant" : "active";
  try {
    await apiPost(`${props.apiPrefix}/memories/update`, {
      memory_id: m.id,
      status: nextStatus,
    });
    pushToast(nextStatus === "dormant" ? `记忆 #${m.id} 已归档休眠` : `记忆 #${m.id} 已恢复生效`, "success");
    await loadMemories();
    emit("changed");
  } catch (err) {
    pushToast(`切换记忆状态失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function deleteMemory(m: MemoryRecord) {
  const ok = await confirmAction({
    title: "永久删除记忆条目",
    target: `记忆 #${m.id}`,
    message: `确定永久删除这条记忆吗？「${m.content.slice(0, 60)}${m.content.length > 60 ? "…" : ""}」`,
    warning: "删除后会同步从 FTS5 索引中移除，且不可恢复。",
    confirmLabel: "确认删除",
    danger: true,
  });
  if (!ok) return;
  try {
    await apiPost(`${props.apiPrefix}/memories/delete`, { memory_id: m.id });
    void logAudit("memory", "delete_memory", { memory_id: m.id, umo: m.umo });
    pushToast(`已删除记忆 #${m.id}`, "success");
    await loadMemories();
    emit("changed");
  } catch (err) {
    pushToast(`删除记忆失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function loadEvidence(resetOffset = false, allowClampRetry = true) {
  if (resetOffset) evidenceOffset.value = 0;
  evidenceLoading.value = true;
  try {
    const res = await apiGet<{ items?: EvidenceTurn[]; total?: number }>(`${props.apiPrefix}/evidence`, {
      umo: props.umo || undefined,
      q: evidenceFilters.q.trim() || undefined,
      sender_id: evidenceFilters.sender_id.trim() || undefined,
      include_hidden: evidenceFilters.include_hidden ? "true" : "false",
      limit: PAGE_SIZE,
      offset: evidenceOffset.value,
    });
    const items = res?.items ?? [];
    const total = res?.total ?? items.length;
    evidence.value = items;
    evidenceTotal.value = total;
    const clamped = resolveClampedPageOffset(evidenceOffset.value, items.length, total, PAGE_SIZE);
    if (clamped.nextOffset !== evidenceOffset.value) {
      evidenceOffset.value = clamped.nextOffset;
      if (clamped.shouldReload && allowClampRetry) {
        await loadEvidence(false, false);
      }
    }
  } catch (err) {
    pushToast(`加载对话证据失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    evidenceLoading.value = false;
  }
}

function pageEvidence(delta: number) {
  const next = Math.max(0, evidenceOffset.value + delta * PAGE_SIZE);
  if (next >= evidenceTotal.value && delta > 0) return;
  evidenceOffset.value = next;
  void loadEvidence(false);
}

function openEditEvidence(ev: EvidenceTurn) {
  editingEvidence.value = ev;
  evidenceEditText.value = ev.text;
  evidenceEditHidden.value = !!ev.hidden;
  evidenceModalOpen.value = true;
}

async function saveEvidenceEdit() {
  if (!editingEvidence.value) return;
  evidenceSaving.value = true;
  try {
    await apiPost(`${props.apiPrefix}/evidence/update`, {
      evidence_id: editingEvidence.value.id,
      text: evidenceEditText.value,
      hidden: evidenceEditHidden.value,
    });
    pushToast(`已更新证据 #${editingEvidence.value.id}`, "success");
    evidenceModalOpen.value = false;
    await loadEvidence();
    emit("changed");
  } catch (err) {
    pushToast(`更新证据失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    evidenceSaving.value = false;
  }
}

async function toggleEvidenceHidden(ev: EvidenceTurn) {
  try {
    await apiPost(`${props.apiPrefix}/evidence/update`, {
      evidence_id: ev.id,
      hidden: !ev.hidden,
    });
    pushToast(!ev.hidden ? `已隐藏证据 #${ev.id}` : `已恢复显示证据 #${ev.id}`, "success");
    await loadEvidence();
    emit("changed");
  } catch (err) {
    pushToast(`切换隐藏状态失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function deleteEvidence(ev: EvidenceTurn) {
  const ok = await confirmAction({
    title: "永久删除原始对话证据",
    target: `证据 #${ev.id}`,
    message: `确定永久删除原始对话证据 #${ev.id} 吗？如仅需屏蔽召回，建议改用「隐私隐藏」。`,
    confirmLabel: "确认删除",
    danger: true,
  });
  if (!ok) return;
  try {
    await apiPost(`${props.apiPrefix}/evidence/delete`, { evidence_id: ev.id });
    void logAudit("memory", "delete_evidence", { evidence_id: ev.id, umo: ev.umo });
    pushToast(`已删除证据 #${ev.id}`, "success");
    await loadEvidence();
    emit("changed");
  } catch (err) {
    pushToast(`删除证据失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function triggerExtract() {
  const umo = defaultUmo();
  if (!umo) {
    pushToast("请先在上方选择一个具体会话 UMO", "error");
    return;
  }
  extracting.value = true;
  try {
    const res = await apiPost<{
      error?: string;
      skipped?: boolean;
      reason?: string;
      extracted?: number;
      memories_created?: number;
      memories_added?: number;
      pending_turns?: number;
    }>(`${props.apiPrefix}/extract`, {
      umo,
      batch_size: Number(extractBatchSize.value),
      min_turns: Number(extractMinTurns.value),
    });
    if (res?.error) {
      pushToast(`提取任务失败：${res.error}`, "error");
    } else if (res?.skipped) {
      const skipReasons: Record<string, string> = {
        below_min_turns: `对话轮次不足，未触发提取${res.pending_turns != null ? `（当前待提取 ${res.pending_turns} 条）` : ""}`,
        no_substantive_signal: "无显著新信息，已跳过",
      };
      const reasonText = (res.reason && skipReasons[res.reason]) || res.reason || "本次提取已跳过";
      pushToast(`统一认知提取已跳过（${umo}）：${reasonText}`, "info");
    } else {
      const added = res?.memories_created ?? res?.memories_added ?? res?.extracted;
      const suffix = added != null ? `，新增记忆 ${added} 条` : "";
      pushToast(`已触发统一认知提取（${umo}${suffix}）`, "success");
    }
    await Promise.all([loadMemories(), loadEvidence()]);
    emit("changed");
  } catch (err) {
    pushToast(`提取任务失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    extracting.value = false;
  }
}

async function runRecall() {
  const umo = defaultUmo();
  if (!umo || !recallQuery.value.trim()) {
    pushToast("请先选择具体会话 UMO 并填写查询词", "error");
    return;
  }
  recallLoading.value = true;
  try {
    const res = await apiPost<{
      hits?: RecallHit[];
      active_retriever?: string;
      active_reranker?: string;
    }>(`${props.apiPrefix}/recall`, {
      umo,
      query: recallQuery.value.trim(),
      top_k: Number(recallTopK.value),
      bm25_weight: Number(recallBm25Weight.value),
      agreement_bonus: Number(recallAgreementBonus.value),
      use_vector: recallUseVector.value,
      use_rerank: recallUseRerank.value,
    });
    recallMeta.value = {
      retriever: res.active_retriever,
      reranker: res.active_reranker,
    };
    recallHits.value = res.hits ?? [];
  } catch (err) {
    pushToast(`混合召回失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    recallLoading.value = false;
  }
}

async function refreshCurrent() {
  if (innerSection.value === "memories") await loadMemories();
  else if (innerSection.value === "evidence") await loadEvidence();
}

watch(
  () => props.umo,
  () => {
    void loadMemories(true);
    void loadEvidence(true);
  }
);

onMounted(() => {
  void loadMemories();
  void loadEvidence();
});

defineExpose({ refresh: refreshCurrent });
</script>

<template>
  <div class="stack">
    <!-- Sub-section pill switcher -->
    <div class="row-between">
      <div class="chip-bar">
        <button class="chip" :class="{ active: innerSection === 'memories' }" @click="innerSection = 'memories'">
          <AppIcon name="brain" :size="13" />
          <span>结构化记忆库（{{ memoriesTotal }}）</span>
        </button>
        <button class="chip" :class="{ active: innerSection === 'evidence' }" @click="innerSection = 'evidence'">
          <AppIcon name="message" :size="13" />
          <span>原始证据回合（{{ evidenceTotal }}）</span>
        </button>
        <button class="chip" :class="{ active: innerSection === 'recall' }" @click="innerSection = 'recall'">
          <AppIcon name="search" :size="13" />
          <span>可调参数混合召回</span>
        </button>
      </div>
      <div class="row">
        <button v-if="innerSection === 'memories'" class="btn btn-sm btn-primary" @click="openCreateMemory">
          <AppIcon name="sparkles" :size="13" />
          <span>新增记忆</span>
        </button>
        <button
          v-if="innerSection === 'evidence'"
          class="btn btn-sm btn-primary"
          :disabled="extracting"
          @click="triggerExtract"
        >
          <AppIcon name="sparkles" :size="13" />
          <span>{{ extracting ? "提取中..." : "触发统一提取" }}</span>
        </button>
      </div>
    </div>

    <!-- 1. Memories CRUD -->
    <section v-if="innerSection === 'memories'" class="card stack">
      <form class="row" style="flex-wrap: wrap" @submit.prevent="loadMemories(true)">
        <input
          v-model="memoryFilters.q"
          type="text"
          class="input"
          style="flex: 1; min-width: 220px"
          placeholder="检索记忆正文或实体关键词..."
        />
        <select v-model="memoryFilters.status" class="select" style="width: 130px" @change="loadMemories(true)">
          <option value="active">生效中</option>
          <option value="dormant">已归档</option>
          <option value="expired">已过期</option>
          <option value="superseded">已被替代</option>
          <option value="forgotten">已遗忘</option>
          <option value="all">全部状态</option>
        </select>
        <select v-model="memoryFilters.atom_type" class="select" style="width: 135px" @change="loadMemories(true)">
          <option value="">全部类型</option>
          <option v-for="(label, key) in ATOM_TYPE_LABELS" :key="key" :value="key">{{ label }}</option>
        </select>
        <button type="submit" class="btn">
          <AppIcon name="search" :size="14" />
          <span>检索</span>
        </button>
      </form>

      <div v-if="memoriesLoading && !memories.length" class="stack">
        <div v-for="n in 4" :key="n" class="skeleton" style="height: 82px" />
      </div>
      <div v-else-if="memories.length" class="stack" style="gap: 10px">
        <article v-for="m in memories" :key="m.id" class="card-subtle stack" style="gap: 8px">
          <div class="row-between" style="align-items: flex-start">
            <div class="row" style="flex-wrap: wrap">
              <span class="badge mono">#{{ m.id }}</span>
              <span class="badge badge-info">{{ ATOM_TYPE_LABELS[m.atom_type] || m.atom_type }}</span>
              <span
                class="badge"
                :class="
                  m.status === 'active'
                    ? 'badge-accent'
                    : m.status === 'dormant'
                      ? 'badge-warn'
                      : 'badge-danger'
                "
              >
                {{ MEMORY_STATUS_LABELS[m.status] || m.status }}
              </span>
              <span class="badge mono muted">{{ m.umo }}</span>
              <span class="badge mono">重要 {{ ((m.importance ?? 0) * 100).toFixed(0) }}%</span>
              <span class="badge mono">置信 {{ ((m.confidence ?? 0) * 100).toFixed(0) }}%</span>
              <span v-if="m.reinforcement_count" class="badge badge-terracotta">
                强化 ×{{ m.reinforcement_count }}
              </span>
            </div>
            <div class="row" style="flex-shrink: 0">
              <button class="btn btn-sm" @click="openEditMemory(m)">编辑</button>
              <button class="btn btn-sm" @click="toggleMemoryArchive(m)">
                {{ m.status === "active" ? "归档" : "恢复" }}
              </button>
              <button class="btn btn-sm btn-danger" title="永久删除" @click="deleteMemory(m)">
                <AppIcon name="trash" :size="13" />
              </button>
            </div>
          </div>

          <p style="margin: 0; line-height: 1.6; font-weight: 500">{{ m.content }}</p>

          <div class="row-between" style="font-size: 12px">
            <div class="row" style="flex-wrap: wrap">
              <span v-for="ent in m.entities || []" :key="ent" class="badge">{{ ent }}</span>
              <span v-for="eid in m.evidence_ids || []" :key="eid" class="badge mono muted">证据 #{{ eid }}</span>
            </div>
            <span class="muted mono">
              TTL {{ Math.round(m.ttl_days ?? 0) }} 天 · {{ formatTs(m.last_accessed_at || m.created_at) }}
            </span>
          </div>
        </article>
      </div>
      <div v-else class="empty-state">
        <AppIcon name="brain" :size="24" />
        <span>当前筛选条件下暂无记忆条目，可点击右上角手动新增或从证据库触发统一提取。</span>
      </div>
      <div v-if="memoriesTotal > PAGE_SIZE || memoriesOffset > 0" class="row-between" style="padding-top: 8px; border-top: 1px solid var(--ds-border)">
        <span class="muted" style="font-size: 12px">
          第 {{ Math.floor(memoriesOffset / PAGE_SIZE) + 1 }} / {{ Math.max(1, Math.ceil(memoriesTotal / PAGE_SIZE)) }} 页 · 共 {{ memoriesTotal }} 条记忆
        </span>
        <div class="row">
          <button class="btn btn-sm" :disabled="memoriesOffset <= 0 || memoriesLoading" @click="pageMemories(-1)">上一页</button>
          <button class="btn btn-sm" :disabled="memoriesOffset + PAGE_SIZE >= memoriesTotal || memoriesLoading" @click="pageMemories(1)">下一页</button>
        </div>
      </div>
    </section>

    <!-- 2. Evidence Browser -->
    <section v-else-if="innerSection === 'evidence'" class="card stack">
      <div class="row-between" style="flex-wrap: wrap; gap: 10px">
        <form class="row" style="flex: 1; flex-wrap: wrap" @submit.prevent="loadEvidence(true)">
          <input
            v-model="evidenceFilters.q"
            type="text"
            class="input"
            style="flex: 1; min-width: 200px"
            placeholder="按关键词检索原始对话..."
          />
          <input
            v-model="evidenceFilters.sender_id"
            type="text"
            class="input mono"
            style="width: 150px"
            placeholder="发言者 ID（可选）"
          />
          <label class="row" style="font-size: 12.5px; cursor: pointer">
            <input v-model="evidenceFilters.include_hidden" type="checkbox" @change="loadEvidence(true)" />
            <span>含已隐藏</span>
          </label>
          <button type="submit" class="btn">
            <AppIcon name="search" :size="14" />
            <span>筛选</span>
          </button>
        </form>
        <div class="row" style="font-size: 12px">
          <span class="muted">批量</span>
          <input v-model.number="extractBatchSize" type="number" step="1" min="1" max="100" class="input" style="width: 68px" title="单次提取回合数" />
          <span class="muted">最少</span>
          <input v-model.number="extractMinTurns" type="number" step="1" min="1" max="50" class="input" style="width: 62px" title="最小触发回合数" />
        </div>
      </div>

      <div v-if="evidenceLoading && !evidence.length" class="stack">
        <div v-for="n in 4" :key="n" class="skeleton" style="height: 68px" />
      </div>
      <div v-else-if="evidence.length" class="stack" style="gap: 10px">
        <article
          v-for="e in evidence"
          :key="e.id"
          class="card-subtle"
          :style="e.hidden ? 'opacity: 0.65' : ''"
        >
          <div class="row-between" style="align-items: flex-start; gap: 12px">
            <div class="row" style="align-items: flex-start; flex: 1; min-width: 0">
              <span class="avatar-sm">{{ monogram(e.sender_name || e.sender_id || e.role) }}</span>
              <div style="flex: 1; min-width: 0">
                <div class="row" style="gap: 6px; flex-wrap: wrap">
                  <strong style="font-size: 13.5px">{{ e.sender_name || e.sender_id || e.role || "群成员" }}</strong>
                  <span class="badge mono">#{{ e.id }}</span>
                  <span class="badge mono muted">{{ e.umo }}</span>
                  <span class="badge" :class="e.extracted ? 'badge-accent' : 'badge-warn'">
                    {{ e.extracted ? "已提取" : "待提取" }}
                  </span>
                  <span v-if="e.hidden" class="badge badge-danger">已隐藏</span>
                  <span v-if="e.timestamp" class="muted" style="font-size: 11.5px">{{ formatTs(e.timestamp) }}</span>
                </div>
                <p style="margin: 6px 0 0; line-height: 1.55; white-space: pre-wrap">{{ e.text }}</p>
              </div>
            </div>
            <div class="row" style="flex-shrink: 0">
              <button class="btn btn-sm" @click="openEditEvidence(e)">编辑</button>
              <button class="btn btn-sm" :title="e.hidden ? '恢复显示' : '隐私隐藏'" @click="toggleEvidenceHidden(e)">
                <AppIcon :name="e.hidden ? 'eye' : 'eye-off'" :size="13" />
              </button>
              <button class="btn btn-sm btn-danger" title="永久删除" @click="deleteEvidence(e)">
                <AppIcon name="trash" :size="13" />
              </button>
            </div>
          </div>
        </article>
      </div>
      <div v-else class="empty-state">
        <AppIcon name="message" :size="24" />
        <span>当前筛选条件下暂无对话证据记录。</span>
      </div>
      <div v-if="evidenceTotal > PAGE_SIZE || evidenceOffset > 0" class="row-between" style="padding-top: 8px; border-top: 1px solid var(--ds-border)">
        <span class="muted" style="font-size: 12px">
          第 {{ Math.floor(evidenceOffset / PAGE_SIZE) + 1 }} / {{ Math.max(1, Math.ceil(evidenceTotal / PAGE_SIZE)) }} 页 · 共 {{ evidenceTotal }} 条证据
        </span>
        <div class="row">
          <button class="btn btn-sm" :disabled="evidenceOffset <= 0 || evidenceLoading" @click="pageEvidence(-1)">上一页</button>
          <button class="btn btn-sm" :disabled="evidenceOffset + PAGE_SIZE >= evidenceTotal || evidenceLoading" @click="pageEvidence(1)">下一页</button>
        </div>
      </div>
    </section>

    <!-- 3. Tunable Hybrid Recall Tester -->
    <section v-else class="card stack">
      <div class="row-between">
        <div>
          <h3 class="card-title">混合召回验证器</h3>
          <p class="card-desc">实时调节 BM25 词法权重、双路共振加权、向量检索与精排开关，观测四维融合得分与证据溯源。</p>
        </div>
        <div v-if="recallMeta.retriever" class="row">
          <span class="badge badge-accent">检索：{{ recallMeta.retriever }}</span>
          <span v-if="recallMeta.reranker" class="badge badge-info">重排：{{ recallMeta.reranker }}</span>
        </div>
      </div>

      <form class="stack" style="gap: 10px" @submit.prevent="runRecall">
        <div class="row">
          <input
            v-model="recallQuery"
            type="text"
            class="input"
            style="flex: 1; min-width: 240px"
            placeholder="输入想查询的记忆问题、群友外号或历史事件..."
          />
          <button type="submit" class="btn btn-primary" :disabled="recallLoading">
            <AppIcon name="search" :size="14" />
            <span>{{ recallLoading ? "召回中..." : "执行召回" }}</span>
          </button>
        </div>

        <div class="grid-4" style="align-items: end">
          <div class="field">
            <label class="field-label">返回条数 (top_k)</label>
            <input v-model.number="recallTopK" type="number" step="1" min="1" max="30" class="input" />
          </div>
          <div class="field">
            <label class="field-label">BM25 词法权重</label>
            <input v-model.number="recallBm25Weight" type="number" step="any" min="0" max="1" class="input" />
          </div>
          <div class="field">
            <label class="field-label">共振奖励 (agreement_bonus)</label>
            <input v-model.number="recallAgreementBonus" type="number" step="any" min="0" max="1" class="input" />
          </div>
          <div class="row" style="height: 36px; gap: 14px">
            <label class="row" style="font-size: 13px; cursor: pointer">
              <input v-model="recallUseVector" type="checkbox" />
              <span>启用向量</span>
            </label>
            <label class="row" style="font-size: 13px; cursor: pointer">
              <input v-model="recallUseRerank" type="checkbox" />
              <span>启用重排</span>
            </label>
          </div>
        </div>
      </form>

      <div v-if="recallHits.length" class="stack" style="gap: 12px">
        <article v-for="(hit, idx) in recallHits" :key="idx" class="card-subtle">
          <div class="row-between">
            <div class="row">
              <span class="badge badge-accent mono">综合分 {{ hit.score.toFixed(3) }}</span>
              <span v-if="hit.atom_type" class="badge badge-info">
                {{ ATOM_TYPE_LABELS[hit.atom_type] || hit.atom_type }}
              </span>
              <span v-if="hit.conflicts?.length" class="badge badge-danger">
                <AppIcon name="alert" :size="12" /> {{ hit.conflicts.length }} 条冲突
              </span>
            </div>
            <button
              v-if="hit.evidence_ids?.length"
              class="btn btn-sm btn-ghost"
              @click="expandedHits[idx] = !expandedHits[idx]"
            >
              <span>{{ expandedHits[idx] ? "收起溯源" : `溯源证据（${hit.evidence_ids.length}）` }}</span>
            </button>
          </div>

          <p style="margin: 8px 0 0; font-weight: 500; line-height: 1.55">{{ hit.content }}</p>

          <div class="score-bars">
            <div class="score-bar-item">
              <div class="score-bar-label">
                <span>BM25 词法</span>
                <span class="mono">{{ hit.bm25_score != null ? hit.bm25_score.toFixed(2) : "—" }}</span>
              </div>
              <div class="progress-track">
                <div class="progress-fill" :style="{ width: `${clampPct(hit.bm25_score)}%` }" />
              </div>
            </div>
            <div class="score-bar-item">
              <div class="score-bar-label">
                <span>向量语义</span>
                <span class="mono">{{ hit.vector_score != null ? hit.vector_score.toFixed(2) : "—" }}</span>
              </div>
              <div class="progress-track">
                <div class="progress-fill is-info" :style="{ width: `${clampPct(hit.vector_score)}%` }" />
              </div>
            </div>
            <div class="score-bar-item">
              <div class="score-bar-label">
                <span>重排精排</span>
                <span class="mono">{{ hit.rerank_score != null ? hit.rerank_score.toFixed(2) : "—" }}</span>
              </div>
              <div class="progress-track">
                <div class="progress-fill is-terracotta" :style="{ width: `${clampPct(hit.rerank_score)}%` }" />
              </div>
            </div>
            <div class="score-bar-item">
              <div class="score-bar-label">
                <span>时效衰减</span>
                <span class="mono">{{ hit.temporal_score != null ? hit.temporal_score.toFixed(2) : "1.00" }}</span>
              </div>
              <div class="progress-track">
                <div class="progress-fill" :style="{ width: `${clampPct(hit.temporal_score ?? 1)}%` }" />
              </div>
            </div>
          </div>

          <div
            v-if="expandedHits[idx]"
            class="stack"
            style="gap: 6px; margin-top: 10px; padding-top: 10px; border-top: 1px solid var(--ds-border)"
          >
            <div v-if="hit.evidence?.length" class="stack" style="gap: 6px">
              <div
                v-for="(ev, eIdx) in hit.evidence"
                :key="eIdx"
                class="badge"
                style="white-space: normal; border-radius: var(--ds-radius-xs); padding: 6px 10px; justify-content: flex-start"
              >
                <strong v-if="ev.sender_name">{{ ev.sender_name }}：</strong>
                <span>{{ ev.text || `#${ev.id}` }}</span>
              </div>
            </div>
            <div v-else class="row">
              <span v-for="eid in hit.evidence_ids || []" :key="eid" class="badge mono">证据 #{{ eid }}</span>
            </div>
          </div>
        </article>
      </div>
      <div v-else class="empty-state">
        <AppIcon name="search" :size="24" />
        <span>输入关键词并调节权重参数执行召回，查看四维评分与原始证据溯源。</span>
      </div>
    </section>

    <!-- Memory Create / Edit Modal -->
    <BaseModal
      :open="memoryModalOpen"
      :title="editingMemoryId == null ? '手动新增记忆条目' : `编辑记忆 #${editingMemoryId}`"
      subtitle="保存后会自动同步更新 SQLite FTS5 全文检索索引。"
      @close="memoryModalOpen = false"
    >
      <div class="stack" style="gap: 12px">
        <div v-if="editingMemoryId == null" class="field">
          <label class="field-label">所属会话 (UMO)</label>
          <input v-model="memoryForm.umo" list="memory-umo-list" type="text" class="input mono" placeholder="如 default:GroupMessage:123456" />
          <datalist id="memory-umo-list">
            <option v-for="u in availableUmos" :key="u" :value="u" />
          </datalist>
        </div>
        <div class="field">
          <label class="field-label">记忆内容</label>
          <textarea v-model="memoryForm.content" class="textarea" rows="4" placeholder="用客观简洁的自然语言记录事实、关系或偏好..." />
        </div>
        <div class="grid-2">
          <div class="field">
            <label class="field-label">原子类型</label>
            <select v-model="memoryForm.atom_type" class="select">
              <option v-for="(label, key) in ATOM_TYPE_LABELS" :key="key" :value="key">{{ label }} ({{ key }})</option>
            </select>
          </div>
          <div v-if="editingMemoryId != null" class="field">
            <label class="field-label">生命周期状态</label>
            <select v-model="memoryForm.status" class="select">
              <option value="active">生效中 (active)</option>
              <option value="dormant">已归档 (dormant)</option>
              <option value="expired">已过期 (expired)</option>
              <option value="superseded">已被替代 (superseded)</option>
              <option value="forgotten">已遗忘 (forgotten)</option>
            </select>
          </div>
        </div>
        <div class="field">
          <label class="field-label">关联实体（逗号分隔）</label>
          <input v-model="memoryForm.entitiesText" type="text" class="input" placeholder="如 小明, 咖啡, 周末跑团" />
        </div>
        <div class="grid-2">
          <div class="field">
            <label class="field-label">重要度 (0 ~ 1)</label>
            <input v-model.number="memoryForm.importance" type="number" step="any" min="0" max="1" class="input" />
          </div>
          <div class="field">
            <label class="field-label">置信度 (0 ~ 1)</label>
            <input v-model.number="memoryForm.confidence" type="number" step="any" min="0" max="1" class="input" />
          </div>
        </div>
      </div>
      <template #footer>
        <button class="btn" @click="memoryModalOpen = false">取消</button>
        <button class="btn btn-primary" :disabled="memorySaving" @click="saveMemory">
          {{ memorySaving ? "保存中..." : "保存记忆" }}
        </button>
      </template>
    </BaseModal>

    <!-- Evidence Edit Modal -->
    <BaseModal
      :open="evidenceModalOpen"
      :title="`编辑原始证据 #${editingEvidence?.id ?? ''}`"
      subtitle="可修正误识别文本或将敏感对话设为隐私隐藏。"
      @close="evidenceModalOpen = false"
    >
      <div class="stack" style="gap: 12px">
        <div class="field">
          <label class="field-label">对话原文</label>
          <textarea v-model="evidenceEditText" class="textarea" rows="5" />
        </div>
        <label class="row" style="font-size: 13px; cursor: pointer">
          <input v-model="evidenceEditHidden" type="checkbox" />
          <span>隐私隐藏（不参与后续召回与群史引用）</span>
        </label>
      </div>
      <template #footer>
        <button class="btn" @click="evidenceModalOpen = false">取消</button>
        <button class="btn btn-primary" :disabled="evidenceSaving" @click="saveEvidenceEdit">
          {{ evidenceSaving ? "保存中..." : "保存修改" }}
        </button>
      </template>
    </BaseModal>
  </div>
</template>
