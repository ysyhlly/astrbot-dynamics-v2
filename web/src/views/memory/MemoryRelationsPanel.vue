<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from "vue";
import { apiGet, apiPost, resolveClampedPageOffset } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { logAudit } from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import BaseDrawer from "@/components/BaseDrawer.vue";
import SocialRelationGraph, { type GraphEdge } from "@/views/memory/SocialRelationGraph.vue";

export interface SocialRelation {
  umo: string;
  member_a: string;
  member_a_name?: string;
  member_b: string;
  member_b_name?: string;
  score: number;
  hits: number;
  friendly_score: number;
  hostile_score: number;
  directed_hits: number;
  reply_hits: number;
  at_hits: number;
  active_days: number;
  reasons?: unknown;
  intimacy_level?: string;
  tone?: string;
  last_ts?: number;
}

export interface SocialTopMember {
  umo: string;
  member_id: string;
  member_name?: string;
  message_count: number;
  last_seen?: number;
}

const props = defineProps<{
  apiPrefix: string;
  umo: string;
  availableUmos: string[];
}>();

const emit = defineEmits<{
  changed: [];
  "jump-traits": [memberId: string, memberName?: string];
  "jump-biography": [memberId: string, memberName?: string];
}>();

const viewMode = ref<"graph" | "cards">("graph");
const graphRef = ref<InstanceType<typeof SocialRelationGraph> | null>(null);

const PAGE_SIZE = 50;
const loading = ref(false);
const relations = ref<SocialRelation[]>([]);
const total = ref(0);
const offset = ref(0);
const topMembers = ref<SocialTopMember[]>([]);

const searchQuery = ref("");
const memberFilter = ref("");
const memberFilterName = ref("");

// Upsert Drawer
const drawerOpen = ref(false);
const drawerSaving = ref(false);
const isEditing = ref(false);
const form = reactive({
  umo: "",
  member_a: "",
  member_b: "",
  score: 10,
  hits: 1,
  friendly_score: 5,
  hostile_score: 0,
  directed_hits: 0,
  reply_hits: 0,
  at_hits: 0,
  active_days: 1,
  reasons: "",
});

const maxScoreOnPage = computed(() => {
  const max = relations.value.reduce((acc, r) => Math.max(acc, Number(r.score || 0)), 0);
  return max > 0 ? max : 100;
});

function defaultUmo(): string {
  return props.umo.trim() || props.availableUmos[0] || "";
}

function monogram(name?: string): string {
  const chars = Array.from((name || "").trim());
  if (!chars.length) return "?";
  const c = chars[0];
  return /[a-z]/.test(c) ? c.toUpperCase() : c;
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

function formatReasons(reasons: unknown): string {
  if (reasons == null || reasons === "") return "";
  if (typeof reasons === "string") return reasons;
  if (Array.isArray(reasons)) return reasons.map((x) => String(x)).filter(Boolean).join(" · ");
  try {
    return JSON.stringify(reasons);
  } catch {
    return String(reasons);
  }
}

function intimacyBadgeClass(level?: string): string {
  if (level === "挚友") return "badge-accent";
  if (level === "熟络") return "badge-info";
  if (level === "常互动") return "badge-terracotta";
  return "";
}

function toneBadgeClass(tone?: string): string {
  if (tone === "友好") return "badge-accent";
  if (tone === "互怼") return "badge-danger";
  return "muted";
}

function scorePct(score: number): number {
  const base = Math.max(maxScoreOnPage.value, 10);
  return Math.max(4, Math.min(100, Math.round((Math.max(0, score) / base) * 100)));
}

async function loadRelations(resetOffset = false, allowClampRetry = true) {
  if (resetOffset) offset.value = 0;
  loading.value = true;
  try {
    const res = await apiGet<{
      items?: SocialRelation[];
      total?: number;
      top_members?: SocialTopMember[];
      partial_update?: boolean;
    }>(`${props.apiPrefix}/relations`, {
      umo: props.umo || undefined,
      member_id: memberFilter.value.trim() || undefined,
      q: searchQuery.value.trim() || undefined,
      limit: PAGE_SIZE,
      offset: offset.value,
    });
    const items = res?.items ?? [];
    const totalCount = res?.total ?? items.length;
    relations.value = items;
    supportsPatch = res?.partial_update === true;
    total.value = totalCount;
    topMembers.value = res?.top_members ?? [];
    const clamped = resolveClampedPageOffset(offset.value, items.length, totalCount, PAGE_SIZE);
    if (clamped.nextOffset !== offset.value) {
      offset.value = clamped.nextOffset;
      if (clamped.shouldReload && allowClampRetry) {
        await loadRelations(false, false);
      }
    }
  } catch (err) {
    pushToast(`加载社交关系失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    loading.value = false;
  }
}

function selectMemberFilter(memberId: string, name?: string) {
  if (memberFilter.value === memberId) {
    memberFilter.value = "";
    memberFilterName.value = "";
  } else {
    memberFilter.value = memberId;
    memberFilterName.value = name || memberId;
  }
  void loadRelations(true);
}

function clearMemberFilter() {
  memberFilter.value = "";
  memberFilterName.value = "";
  void loadRelations(true);
}

function pageRelations(delta: number) {
  const next = Math.max(0, offset.value + delta * PAGE_SIZE);
  if (next >= total.value && delta > 0) return;
  offset.value = next;
  void loadRelations();
}

const edgeUmoLocked = ref(false);
let editRequest = 0;
let supportsPatch = false;
let originalValues: Record<string, number | string> | null = null;

function relationValues(): Record<string, number | string> {
  return {
    score: Number(form.score),
    hits: Math.max(0, Math.round(Number(form.hits))),
    friendly_score: Number(form.friendly_score),
    hostile_score: Number(form.hostile_score),
    directed_hits: Math.max(0, Math.round(Number(form.directed_hits))),
    reply_hits: Math.max(0, Math.round(Number(form.reply_hits))),
    at_hits: Math.max(0, Math.round(Number(form.at_hits))),
    active_days: Math.max(0, Math.round(Number(form.active_days))),
    reasons: form.reasons.trim(),
  };
}

function openCreateDrawer() {
  ++editRequest;
  isEditing.value = false;
  edgeUmoLocked.value = false;
  originalValues = null;
  form.umo = defaultUmo();
  form.member_a = memberFilter.value || "";
  form.member_b = "";
  form.score = 10;
  form.hits = 1;
  form.friendly_score = 5;
  form.hostile_score = 0;
  form.directed_hits = 0;
  form.reply_hits = 0;
  form.at_hits = 0;
  form.active_days = 1;
  form.reasons = "";
  drawerOpen.value = true;
}

async function openEditEdgeDrawer(e: GraphEdge & { read_only?: boolean; aggregated?: boolean }) {
  const umo = props.umo.trim();
  const request = ++editRequest;
  if (!umo || e.read_only || e.aggregated || (e.umo && e.umo !== umo)) {
    pushToast("全部会话的合计关系只读。请先在页面顶部选择具体会话，再调整该群关系。", "info");
    return;
  }
  try {
    const page = await apiGet<{ items?: SocialRelation[]; partial_update?: boolean }>(
      `${props.apiPrefix}/relations`, { umo, member_a: e.source, member_b: e.target, limit: 1 },
    );
    if (request !== editRequest || props.umo.trim() !== umo) return;
    const row = page?.items?.find((r) => r.umo === umo && (
      (r.member_a === e.source && r.member_b === e.target) ||
      (r.member_a === e.target && r.member_b === e.source)
    ));
    if (!row) {
      pushToast("当前会话中没有可编辑的对应关系，请刷新后重试。", "error");
      return;
    }
    openEditDrawer(row, page.partial_update === true);
  } catch (err) {
    if (request === editRequest) {
      pushToast(`读取该群关系失败：${err instanceof Error ? err.message : String(err)}`, "error");
    }
  }
}

function handleGraphFocusMember(memberId: string, memberName?: string) {
  memberFilter.value = memberId;
  memberFilterName.value = memberName || memberId;
}

function handleGraphClearFocus() {
  memberFilter.value = "";
  memberFilterName.value = "";
}

function openEditDrawer(r: SocialRelation, partialUpdate = supportsPatch) {
  ++editRequest;
  if (!r.umo || (props.umo && r.umo !== props.umo)) {
    pushToast("会话已变更，请重新载入关系。", "error");
    return;
  }
  isEditing.value = true;
  edgeUmoLocked.value = true;
  form.umo = r.umo;
  form.member_a = r.member_a;
  form.member_b = r.member_b;
  form.score = Number(r.score ?? 0);
  form.hits = Number(r.hits ?? 0);
  form.friendly_score = Number(r.friendly_score ?? 0);
  form.hostile_score = Number(r.hostile_score ?? 0);
  form.directed_hits = Number(r.directed_hits ?? 0);
  form.reply_hits = Number(r.reply_hits ?? 0);
  form.at_hits = Number(r.at_hits ?? 0);
  form.active_days = Number(r.active_days ?? 0);
  form.reasons = formatReasons(r.reasons);
  // Legacy endpoints require a complete row. Never populate this form from a graph summary.
  originalValues = partialUpdate ? relationValues() : null;
  drawerOpen.value = true;
}

async function saveRelation() {
  if (!drawerOpen.value || drawerSaving.value) return;
  if (!form.umo.trim() || !form.member_a.trim() || !form.member_b.trim()) {
    pushToast("请填写所属会话 (UMO) 及双方成员 ID", "error");
    return;
  }
  if (form.member_a.trim() === form.member_b.trim()) {
    pushToast("成员 A 与成员 B 不能为同一 ID", "error");
    return;
  }
  drawerSaving.value = true;
  try {
    const values = relationValues();
    const changes = Object.fromEntries(Object.entries(values).filter(([key, value]) =>
      !originalValues || originalValues[key] !== value,
    ));
    await apiPost(`${props.apiPrefix}/relations/upsert`, {
      umo: form.umo.trim(),
      member_a: form.member_a.trim(),
      member_b: form.member_b.trim(),
      update_only: isEditing.value,
      ...changes,
    });
    void logAudit("memory", "upsert_social_relation", {
      umo: form.umo.trim(),
      member_a: form.member_a.trim(),
      member_b: form.member_b.trim(),
      score: form.score,
    });
    pushToast("已保存成员社交关系记录", "success");
    drawerOpen.value = false;
    await loadRelations();
    await graphRef.value?.refresh();
    emit("changed");
  } catch (err) {
    pushToast(`保存社交关系失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    drawerSaving.value = false;
  }
}

watch(
  () => props.umo,
  () => {
    ++editRequest;
    drawerOpen.value = false;
    memberFilter.value = "";
    memberFilterName.value = "";
    void loadRelations(true);
  }
);

onMounted(() => {
  void loadRelations(true);
});

defineExpose({
  refresh: async () => {
    await loadRelations(false);
    await graphRef.value?.refresh();
  },
  total,
});
</script>

<template>
  <section class="card stack">
    <div class="card-header" style="margin-bottom: 0; flex-wrap: wrap; gap: 10px">
      <div>
        <h3 class="card-title">群成员社交关系与亲密度</h3>
        <p class="card-desc">
          基于群聊回复、@提及与同屏互动沉淀的成员亲密关系网络，支持交互式 2D 圈层星图与卡片列表双视图。
        </p>
      </div>
      <div class="row" style="flex-wrap: wrap; gap: 8px">
        <div class="view-seg" role="tablist" aria-label="社交关系视图切换">
          <button
            type="button"
            class="view-seg-btn"
            :class="{ active: viewMode === 'graph' }"
            @click="viewMode = 'graph'"
          >
            <AppIcon name="compass" :size="13" />
            <span>关系图谱</span>
          </button>
          <button
            type="button"
            class="view-seg-btn"
            :class="{ active: viewMode === 'cards' }"
            @click="viewMode = 'cards'"
          >
            <AppIcon name="grid" :size="13" />
            <span>卡片列表</span>
          </button>
        </div>
        <span class="badge badge-accent">共 {{ total }} 对关系</span>
        <button class="btn btn-sm btn-primary" @click="openCreateDrawer">
          <AppIcon name="users" :size="13" />
          <span>新增 / 调整关系</span>
        </button>
      </div>
    </div>

    <!-- Top Active Social Members Strip -->
    <div v-if="topMembers.length" class="card-subtle stack" style="gap: 8px; padding: 12px 14px">
      <div class="row-between">
        <span class="field-label">
          {{
            viewMode === "graph"
              ? "活跃社交成员速筛（点击切换至该成员个人星图）"
              : "活跃社交成员速筛（点击查看其关联关系）"
          }}
        </span>
        <button v-if="memberFilter" class="btn btn-sm btn-ghost" @click="clearMemberFilter">
          {{ viewMode === "graph" ? "返回全群圈层" : "清除成员筛选" }}
        </button>
      </div>
      <div class="chip-bar">
        <button
          v-for="m in topMembers.slice(0, 14)"
          :key="`${m.umo}:${m.member_id}`"
          class="chip"
          :class="{ active: memberFilter === m.member_id }"
          @click="selectMemberFilter(m.member_id, m.member_name || m.member_id)"
        >
          <span>{{ m.member_name || m.member_id }}</span>
          <span class="mono muted" style="font-size: 11px">{{ m.message_count }}</span>
        </button>
      </div>
    </div>

    <!-- Graph Mode (Default) -->
    <p v-if="viewMode === 'graph' && !umo" class="muted">
      全部会话的关系合计只读。请在页面顶部选择具体会话后再调整亲密度。
    </p>
    <SocialRelationGraph
      v-if="viewMode === 'graph'"
      ref="graphRef"
      :api-prefix="apiPrefix"
      :umo="umo"
      :focus-member-id="memberFilter"
      :focus-member-name="memberFilterName"
      @focus-member="handleGraphFocusMember"
      @clear-focus="handleGraphClearFocus"
      @adjust-edge="openEditEdgeDrawer"
      @jump-traits="(id, name) => emit('jump-traits', id, name)"
      @jump-biography="(id, name) => emit('jump-biography', id, name)"
    />

    <!-- Card List Mode -->
    <template v-else>
      <!-- Search Bar -->
      <form class="row" style="flex-wrap: wrap" @submit.prevent="loadRelations(true)">
      <input
        v-model="searchQuery"
        type="text"
        class="input"
        style="max-width: 300px"
        placeholder="搜索成员昵称、ID 或互动原因..."
      />
      <button type="submit" class="btn btn-sm" :disabled="loading">
        <AppIcon name="search" :size="13" />
        <span>筛选</span>
      </button>
      <span v-if="memberFilter" class="badge badge-info">
        聚焦成员：{{ memberFilterName || memberFilter }}
        <button
          type="button"
          style="border: 0; background: transparent; color: inherit; cursor: pointer; font-weight: 700; padding: 0 2px"
          aria-label="移除筛选"
          @click="clearMemberFilter"
        >
          ×
        </button>
      </span>
    </form>

    <!-- Relations Grid -->
    <div v-if="relations.length" class="grid-2">
      <article
        v-for="r in relations"
        :key="`${r.umo}:${r.member_a}:${r.member_b}`"
        class="card-subtle stack"
        style="gap: 10px"
      >
        <div class="row-between" style="align-items: flex-start; gap: 8px">
          <div class="row" style="flex-wrap: wrap; gap: 6px">
            <button
              type="button"
              class="rel-member-btn"
              :title="`聚焦查看 ${r.member_a_name || r.member_a} 的关系`"
              @click="selectMemberFilter(r.member_a, r.member_a_name || r.member_a)"
            >
              <span class="avatar-xs">{{ monogram(r.member_a_name || r.member_a) }}</span>
              <strong>{{ r.member_a_name || r.member_a }}</strong>
            </button>
            <span class="muted" style="font-size: 12px">↔</span>
            <button
              type="button"
              class="rel-member-btn"
              :title="`聚焦查看 ${r.member_b_name || r.member_b} 的关系`"
              @click="selectMemberFilter(r.member_b, r.member_b_name || r.member_b)"
            >
              <span class="avatar-xs">{{ monogram(r.member_b_name || r.member_b) }}</span>
              <strong>{{ r.member_b_name || r.member_b }}</strong>
            </button>
          </div>
          <div class="row" style="gap: 4px; flex-shrink: 0">
            <span v-if="r.intimacy_level" class="badge" :class="intimacyBadgeClass(r.intimacy_level)">
              {{ r.intimacy_level }}
            </span>
            <span v-if="r.tone" class="badge" :class="toneBadgeClass(r.tone)">
              {{ r.tone }}
            </span>
          </div>
        </div>

        <!-- Intimacy Progress Bar -->
        <div class="stack" style="gap: 4px">
          <div class="row-between" style="font-size: 12px">
            <span class="muted">
              亲密指数 <strong class="mono" style="color: var(--ds-text)">{{ Number(r.score || 0).toFixed(1) }}</strong>
            </span>
            <span class="muted mono" style="font-size: 11.5px">
              友好 {{ Number(r.friendly_score || 0).toFixed(1) }} · 互怼 {{ Number(r.hostile_score || 0).toFixed(1) }}
            </span>
          </div>
          <div class="rel-meter">
            <div class="rel-meter-fill" :style="{ width: `${scorePct(r.score)}%` }" />
          </div>
        </div>

        <!-- Interaction Breakdown -->
        <div class="row" style="flex-wrap: wrap; gap: 6px">
          <span class="badge">总互动 {{ r.hits }}</span>
          <span v-if="r.reply_hits" class="badge">回复 {{ r.reply_hits }}</span>
          <span v-if="r.at_hits" class="badge">@提及 {{ r.at_hits }}</span>
          <span v-if="r.directed_hits" class="badge">定向 {{ r.directed_hits }}</span>
          <span class="badge badge-info">活跃 {{ r.active_days }} 天</span>
        </div>

        <div v-if="formatReasons(r.reasons)" class="muted" style="font-size: 12px; line-height: 1.5">
          依据：{{ formatReasons(r.reasons) }}
        </div>

        <div class="row-between" style="padding-top: 6px; border-top: 1px solid var(--ds-border)">
          <span class="muted mono" style="font-size: 11px">
            {{ r.umo }}<template v-if="r.last_ts"> · {{ formatTs(r.last_ts) }}</template>
          </span>
          <button class="btn btn-sm btn-ghost" @click="openEditDrawer(r)">调整</button>
        </div>
      </article>
    </div>

    <div v-else class="empty-state">
      <AppIcon name="users" :size="24" />
      <span>{{ loading ? "正在加载群成员社交关系..." : "当前筛选条件下暂无社交关系记录。" }}</span>
    </div>

      <!-- Pagination -->
      <div
        v-if="total > PAGE_SIZE || offset > 0"
        class="row-between"
        style="padding-top: 8px; border-top: 1px solid var(--ds-border)"
      >
        <span class="muted" style="font-size: 12px">
          第 {{ Math.floor(offset / PAGE_SIZE) + 1 }} / {{ Math.max(1, Math.ceil(total / PAGE_SIZE)) }} 页 · 共 {{ total }} 对关系
        </span>
        <div class="row">
          <button class="btn btn-sm" :disabled="offset <= 0 || loading" @click="pageRelations(-1)">上一页</button>
          <button class="btn btn-sm" :disabled="offset + PAGE_SIZE >= total || loading" @click="pageRelations(1)">下一页</button>
        </div>
      </div>
    </template>

    <!-- Create / Adjust Relation Drawer -->
    <BaseDrawer
      :open="drawerOpen"
      :title="isEditing ? '调整成员社交关系' : '新增成员社交关系'"
      subtitle="手动校准群成员间的亲密分值、友好/互怼倾向与互动说明。"
      width="480px"
      @close="drawerOpen = false"
    >
      <div class="stack" style="gap: 12px">
        <div class="field">
          <label class="field-label">所属会话 (UMO)</label>
          <input
            v-model="form.umo"
            list="rel-umo-list"
            type="text"
            class="input mono"
            :disabled="edgeUmoLocked"
            placeholder="请选择或输入目标群聊 UMO"
          />
          <datalist id="rel-umo-list">
            <option v-for="u in availableUmos" :key="u" :value="u" />
          </datalist>
        </div>
        <div class="grid-2">
          <div class="field">
            <label class="field-label">成员 A (ID)</label>
            <input v-model="form.member_a" type="text" class="input mono" :disabled="isEditing" placeholder="成员 ID" />
          </div>
          <div class="field">
            <label class="field-label">成员 B (ID)</label>
            <input v-model="form.member_b" type="text" class="input mono" :disabled="isEditing" placeholder="成员 ID" />
          </div>
        </div>
        <div class="grid-2">
          <div class="field">
            <label class="field-label">综合亲密分 (score)</label>
            <input v-model.number="form.score" type="number" step="any" class="input mono" />
          </div>
          <div class="field">
            <label class="field-label">总互动次数 (hits)</label>
            <input v-model.number="form.hits" type="number" min="0" step="1" class="input mono" />
          </div>
        </div>
        <div class="grid-2">
          <div class="field">
            <label class="field-label">友好分 (friendly_score)</label>
            <input v-model.number="form.friendly_score" type="number" step="any" class="input mono" />
          </div>
          <div class="field">
            <label class="field-label">互怼分 (hostile_score)</label>
            <input v-model.number="form.hostile_score" type="number" step="any" class="input mono" />
          </div>
        </div>
        <div class="grid-3">
          <div class="field">
            <label class="field-label">定向互动 (directed_hits)</label>
            <input v-model.number="form.directed_hits" type="number" min="0" step="1" class="input mono" />
          </div>
          <div class="field">
            <label class="field-label">回复次数 (reply_hits)</label>
            <input v-model.number="form.reply_hits" type="number" min="0" step="1" class="input mono" />
          </div>
          <div class="field">
            <label class="field-label">@提及次数 (at_hits)</label>
            <input v-model.number="form.at_hits" type="number" min="0" step="1" class="input mono" />
          </div>
        </div>
        <div class="field">
          <label class="field-label">共同活跃天数 (active_days)</label>
          <input v-model.number="form.active_days" type="number" min="0" step="1" class="input mono" />
        </div>
        <div class="field">
          <label class="field-label">关系依据 / 备注 (reasons)</label>
          <textarea v-model="form.reasons" class="textarea" rows="3" placeholder="例如：经常深夜一起打游戏、互相接梗..." />
        </div>
      </div>
      <template #footer>
        <button class="btn" @click="drawerOpen = false">取消</button>
        <button class="btn btn-primary" :disabled="drawerSaving" @click="saveRelation">
          {{ drawerSaving ? "保存中..." : "保存关系" }}
        </button>
      </template>
    </BaseDrawer>
  </section>
</template>

<style scoped>
.view-seg {
  display: inline-flex;
  align-items: center;
  padding: 2px;
  gap: 2px;
  border-radius: var(--ds-pill);
  border: 1px solid var(--ds-border);
  background: var(--ds-surface-subtle);
}

.view-seg-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  border: 0;
  background: transparent;
  color: var(--ds-text-secondary);
  font-size: 12px;
  font-weight: 600;
  padding: 5px 12px;
  border-radius: var(--ds-pill);
  cursor: pointer;
  transition: all 140ms ease;
}

.view-seg-btn.active {
  background: var(--ds-accent);
  color: var(--ds-accent-fg);
}

.rel-member-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  border: 1px solid var(--ds-border);
  background: var(--ds-surface);
  color: var(--ds-text);
  border-radius: 999px;
  padding: 3px 10px 3px 4px;
  font-size: 12.5px;
  cursor: pointer;
  transition: border-color 0.15s ease, background 0.15s ease;
}

.rel-member-btn:hover {
  border-color: var(--ds-accent);
  background: var(--ds-accent-soft);
}

.avatar-xs {
  width: 22px;
  height: 22px;
  border-radius: 999px;
  background: var(--ds-accent-soft);
  color: var(--ds-accent);
  font-size: 11px;
  font-weight: 700;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.rel-meter {
  height: 6px;
  border-radius: 999px;
  background: var(--ds-surface-subtle);
  overflow: hidden;
  border: 1px solid var(--ds-border);
}

.rel-meter-fill {
  height: 100%;
  border-radius: 999px;
  background: linear-gradient(90deg, var(--ds-accent), var(--ds-info));
  transition: width 0.25s ease;
}
</style>
