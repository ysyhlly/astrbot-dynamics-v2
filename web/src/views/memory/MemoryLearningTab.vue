<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from "vue";
import { apiGet, apiPost, resolveClampedPageOffset } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import { logAudit } from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import BaseModal from "@/components/BaseModal.vue";
import BaseDrawer from "@/components/BaseDrawer.vue";
import MemoryRelationsPanel from "@/views/memory/MemoryRelationsPanel.vue";
import ReviewWorkbench from "./ReviewWorkbench.vue";
import MemoryFeedbackPanel from "@/views/memory/MemoryFeedbackPanel.vue";

export interface ReviewItem {
  id: number;
  umo: string;
  domain: string;
  kind: string;
  title: string;
  reason?: string;
  status: string;
  evidence_ids?: number[];
  before?: Record<string, unknown>;
  payload?: Record<string, unknown>;
  old_memory_content?: string;
  review_state?: "current" | "recheck" | "unavailable";
  manual_only?: boolean;
  review_quarantined?: boolean;
  current_meaning?: string;
  created_at?: number;
}

export interface LearningTrait {
  id: number;
  umo: string;
  persona_id?: string;
  member_id?: string;
  category: string;
  trait_key: string;
  value: Record<string, unknown>;
  evidence_ids?: number[];
  revision: number;
  status: string;
  updated_at?: number;
}

export interface TraitRevision {
  id: number;
  trait_id: number;
  revision: number;
  value: Record<string, unknown>;
  diff?: Record<string, { before: unknown; after: unknown }>;
  evidence_ids?: number[];
  reason?: string;
  actor?: string;
  created_at?: number;
}

export interface MemberProfile {
  umo: string;
  member_id: string;
  member_name?: string;
  evidence_count: number;
  last_seen?: number;
  hidden?: boolean;
  biography_tier?: string;
  points?: number;
  event_count?: number;
  trait_count?: number;
  traits?: Array<Record<string, unknown>>;
  relations?: Array<Record<string, unknown>>;
  preferences?: Array<Record<string, unknown>>;
  typing_habits?: Array<Record<string, unknown>>;
}

export interface RedlinesState {
  policy: string;
  builtin_phrases: string[];
  custom_phrases: string[];
  forbidden_phrases?: string[];
}

const props = defineProps<{
  apiPrefix: string;
  umo: string;
  availableUmos: string[];
}>();

const emit = defineEmits<{
  changed: [];
  "jump-biography": [memberId: string, memberName?: string];
}>();

const REVIEW_STATUS_LABELS: Record<string, string> = {
  archived: "已归档",
  pending: "待审核",
  approved: "已通过",
  rejected: "已驳回",
  rolled_back: "已回滚",
};

const DOMAIN_LABELS: Record<string, string> = {
  memory: "记忆",
  learning: "学习",
  chronicle: "群史",
};

const CATEGORY_LABELS: Record<string, string> = {
  slang: "群聊黑话",
  typing_habit: "打字节奏",
  preference: "群友偏好",
  relationship: "社交关系",
  expression_style: "表达风格",
  impression: "成员印象",
  expression_example: "表达示例",
  scene_pattern: "场景模式",
  style: "风格倾向",
  affection: "好感与亲密度",
};

const CREATE_CATEGORY_KEYS = [
  "slang",
  "typing_habit",
  "preference",
  "relationship",
  "expression_style",
  "impression",
] as const;

const CREATE_VALUE_TEMPLATES: Record<string, string> = {
  slang: '{\n  "meaning": "",\n  "usage": ""\n}',
  typing_habit: '{\n  "description": ""\n}',
  preference: '{\n  "description": ""\n}',
  relationship: '{\n  "description": ""\n}',
  expression_style: '{\n  "guidance": ""\n}',
  impression: '{\n  "summary": "",\n  "highlights": []\n}',
};

function defaultTraitValueTemplate(category: string): string {
  return CREATE_VALUE_TEMPLATES[category] ?? '{\n  "description": ""\n}';
}

function isDefaultTraitTemplate(raw: string): boolean {
  const normalized = raw.trim();
  if (!normalized) return true;
  return Object.values(CREATE_VALUE_TEMPLATES).some((tpl) => tpl.trim() === normalized);
}

const innerSection = ref<"reviews" | "traits" | "members" | "relations" | "feedback" | "redlines">("reviews");
const relationsRef = ref<InstanceType<typeof MemoryRelationsPanel> | null>(null);
const feedbackRef = ref<InstanceType<typeof MemoryFeedbackPanel> | null>(null);
const loading = ref(false);

// Reviews
const boardVersion = ref(0);
const focusReview = ref(0);
function inspectReview(id: number) {
  focusReview.value = id;
  Object.assign(reviewFilters, { quarantined: false, status: "pending", domain: "learning" });
  void loadReviews(true);
}
function resetFocus() {
  focusReview.value = 0;
  void loadReviews(true);
}
const reviewFilters = reactive({ status: "pending", domain: "", quarantined: false });
let reviewRequest = 0;
const reviews = ref<ReviewItem[]>([]);
const reviewsTotal = ref(0);
const reviewsOffset = ref(0);
const selectedReviewIds = ref<number[]>([]);
const batchReviewBusy = ref(false);
const canBatch = (r: ReviewItem) => r.status === "pending" && !r.manual_only && !r.review_quarantined &&
  r.review_state !== "recheck" && r.review_state !== "unavailable";
const pendingReviews = computed(() => reviews.value.filter(canBatch));

// Traits
const PAGE_SIZE = 50;
const traitFilters = reactive({ category: "", status: "active", member_id: "" });
const traitMemberLabel = ref("");
const traits = ref<LearningTrait[]>([]);
const traitsTotal = ref(0);
const traitsOffset = ref(0);
const traitModalOpen = ref(false);
const editingTraitId = ref<number | null>(null);
const traitSaving = ref(false);
const traitForm = reactive({
  umo: "",
  category: "expression_style",
  trait_key: "",
  member_id: "",
  valueText: defaultTraitValueTemplate("expression_style"),
  reason: "admin_manual",
  auto_approve: true,
  status: "active",
});

// Trait Revision Drawer
const revDrawerOpen = ref(false);
const revDrawerTrait = ref<LearningTrait | null>(null);
const revDrawerList = ref<TraitRevision[]>([]);
const revDrawerLoading = ref(false);

// Members (lazy-loaded on tab activation)
const members = ref<MemberProfile[]>([]);
const membersTotal = ref(0);
const membersOffset = ref(0);
const membersLoaded = ref(false);
const expandedMembers = reactive<Record<string, boolean>>({});

// Redlines
const redlines = reactive<RedlinesState>({
  policy: "",
  builtin_phrases: [],
  custom_phrases: [],
});
const newRedlinePhrase = ref("");
const redlinesSaving = ref(false);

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

function summarizeJson(obj: unknown): string {
  if (obj == null) return "—";
  if (typeof obj === "string") return obj;
  try {
    return JSON.stringify(obj, null, 2);
  } catch {
    return String(obj);
  }
}

async function loadReviews(resetOffset = false, allowClampRetry = true) {
  if (resetOffset) reviewsOffset.value = 0;
  const request = ++reviewRequest;
  const scope = props.umo;
  selectedReviewIds.value = [];
  reviews.value = [];
  loading.value = true;
  try {
    const res = await apiGet<{ items?: ReviewItem[]; total?: number }>(`${props.apiPrefix}/reviews`, {
      umo: props.umo || undefined,
      review_id: focusReview.value || undefined,
      quarantined: reviewFilters.quarantined || undefined,
      status: reviewFilters.status || "all",
      domain: reviewFilters.domain || undefined,
      limit: PAGE_SIZE,
      offset: reviewsOffset.value,
    });
    const items = res?.items ?? [];
    if (request !== reviewRequest || scope !== props.umo) return;
    const total = res?.total ?? items.length;
    reviews.value = items;
    reviewsTotal.value = total;
    selectedReviewIds.value = [];
    const clamped = resolveClampedPageOffset(reviewsOffset.value, items.length, total, PAGE_SIZE);
    if (clamped.nextOffset !== reviewsOffset.value) {
      reviewsOffset.value = clamped.nextOffset;
      if (clamped.shouldReload && allowClampRetry) {
        await loadReviews(false, false);
      }
    }
  } catch (err) {
    pushToast(`加载审核队列失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    if (request === reviewRequest) loading.value = false;
  }
}

function pageReviews(delta: number) {
  const next = Math.max(0, reviewsOffset.value + delta * PAGE_SIZE);
  if (next >= reviewsTotal.value && delta > 0) return;
  reviewsOffset.value = next;
  void loadReviews(false);
}

async function actOnReview(item: ReviewItem, action: "approve" | "reject" | "rollback" | "repropose") {
  const labels = { approve: "通过", reject: "驳回", rollback: "回滚", repropose: "重新提审" };
  const scope = props.umo;
  if (action !== "approve" || item.review_quarantined) {
    const ok = await confirmAction({
      title: `确认${labels[action]}审核条目`,
      target: `#${item.id} · ${item.title}`,
      message: action === "repropose" ? "将按当前版本复核证据并生成新提案，仍需单独通过才能公开。" :
        action === "approve" ? "通过后，仅此版本的释义会在原群公开。" : "确定执行该操作吗？",
      confirmLabel: `确认${labels[action]}`,
      danger: true,
    });
    if (!ok) return;
  }
  if (scope !== props.umo || (scope && item.umo !== scope)) return;
  try {
    await apiPost(`${props.apiPrefix}/reviews/action`, {
      review_id: item.id,
      umo: item.umo,
      action,
      actor: "admin",
    });
    void logAudit("memory", `review_${action}`, { review_id: item.id });
    pushToast(`审核条目 #${item.id} 已${labels[action]}`, "success");
    boardVersion.value++;
    focusReview.value = 0;
    await Promise.all([loadReviews(), loadTraits()]);
    emit("changed");
  } catch (err) {
    pushToast(`审核操作失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

function toggleReviewSelect(id: number) {
  if (selectedReviewIds.value.includes(id)) {
    selectedReviewIds.value = selectedReviewIds.value.filter((x) => x !== id);
  } else {
    selectedReviewIds.value = [...selectedReviewIds.value, id];
  }
}

function toggleSelectAllPending() {
  const ids = pendingReviews.value.map((r) => r.id);
  if (ids.length && ids.every((id) => selectedReviewIds.value.includes(id))) {
    selectedReviewIds.value = [];
  } else {
    selectedReviewIds.value = ids;
  }
}

async function batchActReviews(action: "approve" | "reject") {
  if (!selectedReviewIds.value.length) return;
  const label = action === "approve" ? "批量通过" : "批量驳回";
  const ok = await confirmAction({
    title: `${label}待审核条目`,
    target: `已选 ${selectedReviewIds.value.length} 条审核记录`,
    message: `确定一次性${label}选中的 ${selectedReviewIds.value.length} 条记录吗？`,
    warning: action === "reject" ? "驳回后对应提案将不会生效。" : "通过后将立即写入记忆、特质或群史库。",
    confirmLabel: `确认${label}`,
    danger: action === "reject",
    highDanger: selectedReviewIds.value.length >= 2 && action === "reject",
  });
  if (!ok) return;
  batchReviewBusy.value = true;
  try {
    const res = await apiPost<{ succeeded_count?: number; failed_count?: number }>(
      `${props.apiPrefix}/reviews/batch`,
      {
        review_ids: selectedReviewIds.value,
        action,
        actor: "admin",
      },
    );
    void logAudit("memory", `review_batch_${action}`, { count: selectedReviewIds.value.length });
    pushToast(
      `${label}完成：成功 ${res?.succeeded_count ?? selectedReviewIds.value.length} 条` +
        (res?.failed_count ? `，失败 ${res.failed_count} 条` : ""),
      "success",
    );
    boardVersion.value++;
    await Promise.all([loadReviews(), loadTraits()]);
    emit("changed");
  } catch (err) {
    pushToast(`${label}失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    batchReviewBusy.value = false;
  }
}

async function loadTraits(resetOffset = false, allowClampRetry = true) {
  if (resetOffset) traitsOffset.value = 0;
  loading.value = true;
  try {
    const res = await apiGet<{ items?: LearningTrait[]; total?: number }>(`${props.apiPrefix}/traits`, {
      umo: props.umo || undefined,
      category: traitFilters.category || undefined,
      status: traitFilters.status || "all",
      member_id: traitFilters.member_id || undefined,
      limit: PAGE_SIZE,
      offset: traitsOffset.value,
    });
    const items = res?.items ?? [];
    const total = res?.total ?? items.length;
    traits.value = items;
    traitsTotal.value = total;
    const clamped = resolveClampedPageOffset(traitsOffset.value, items.length, total, PAGE_SIZE);
    if (clamped.nextOffset !== traitsOffset.value) {
      traitsOffset.value = clamped.nextOffset;
      if (clamped.shouldReload && allowClampRetry) {
        await loadTraits(false, false);
      }
    }
  } catch (err) {
    pushToast(`加载学习特质失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    loading.value = false;
  }
}

function pageTraits(delta: number) {
  const next = Math.max(0, traitsOffset.value + delta * PAGE_SIZE);
  if (next >= traitsTotal.value && delta > 0) return;
  traitsOffset.value = next;
  void loadTraits();
}

function openCreateTrait() {
  editingTraitId.value = null;
  traitForm.umo = defaultUmo();
  traitForm.category = "expression_style";
  traitForm.trait_key = "";
  traitForm.member_id = "";
  traitForm.valueText = defaultTraitValueTemplate("expression_style");
  traitForm.reason = "admin_manual";
  traitForm.auto_approve = true;
  traitForm.status = "active";
  traitModalOpen.value = true;
}

watch(
  () => traitForm.category,
  (nextCategory) => {
    if (editingTraitId.value == null && traitModalOpen.value && isDefaultTraitTemplate(traitForm.valueText)) {
      traitForm.valueText = defaultTraitValueTemplate(nextCategory);
    }
  }
);

function openEditTrait(t: LearningTrait) {
  editingTraitId.value = t.id;
  traitForm.umo = t.umo;
  traitForm.category = t.category;
  traitForm.trait_key = t.trait_key;
  traitForm.member_id = t.member_id || "";
  traitForm.valueText = JSON.stringify(t.value ?? {}, null, 2);
  traitForm.reason = "manual_edit";
  traitForm.status = t.status || "active";
  traitModalOpen.value = true;
}

function parseTraitValue(raw: string): Record<string, unknown> {
  const trimmed = raw.trim();
  if (!trimmed) return {};
  try {
    const parsed = JSON.parse(trimmed);
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      return parsed as Record<string, unknown>;
    }
    return { value: parsed };
  } catch {
    return { text: trimmed };
  }
}

async function saveTrait() {
  traitSaving.value = true;
  try {
    const parsedValue = parseTraitValue(traitForm.valueText);
    if (editingTraitId.value == null) {
      if (!traitForm.umo.trim() || !traitForm.trait_key.trim()) {
        pushToast("请填写会话 UMO 和特质键名 (trait_key)", "error");
        return;
      }
      const res = await apiPost<{ status?: string }>(`${props.apiPrefix}/traits/create`, {
        umo: traitForm.umo.trim(),
        category: traitForm.category,
        trait_key: traitForm.trait_key.trim(),
        member_id: traitForm.member_id.trim() || undefined,
        value: parsedValue,
        reason: traitForm.reason.trim() || "admin_manual",
        auto_approve: traitForm.auto_approve,
        actor: "admin",
      });
      pushToast(
        res?.status === "pending_review"
          ? "已提交特质变更至待审核队列"
          : "已新增学习特质（已通过人格红线校验）",
        "success"
      );
    } else {
      await apiPost(`${props.apiPrefix}/traits/update`, {
        trait_id: editingTraitId.value,
        value: parsedValue,
        status: traitForm.status,
        reason: traitForm.reason.trim() || "manual_edit",
        actor: "admin",
      });
      pushToast(`已更新特质 #${editingTraitId.value} 并记录新版本`, "success");
    }
    traitModalOpen.value = false;
    await Promise.all([loadTraits(), loadReviews()]);
    emit("changed");
  } catch (err) {
    pushToast(`保存特质失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    traitSaving.value = false;
  }
}

async function deleteTrait(t: LearningTrait) {
  const ok = await confirmAction({
    title: "删除学习特质",
    target: `${t.trait_key} (#${t.id})`,
    message: `确定删除学习特质「${t.trait_key}」及其版本记录吗？`,
    confirmLabel: "确认删除",
    danger: true,
  });
  if (!ok) return;
  try {
    await apiPost(`${props.apiPrefix}/traits/delete`, { trait_id: t.id });
    void logAudit("memory", "delete_trait", { trait_id: t.id, trait_key: t.trait_key });
    pushToast(`已删除学习特质 ${t.trait_key}`, "success");
    await loadTraits();
    emit("changed");
  } catch (err) {
    pushToast(`删除特质失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function openTraitRevisions(t: LearningTrait) {
  revDrawerTrait.value = t;
  revDrawerList.value = [];
  revDrawerOpen.value = true;
  revDrawerLoading.value = true;
  try {
    const res = await apiGet<{ trait?: LearningTrait; revisions?: TraitRevision[] }>(
      `${props.apiPrefix}/traits/revisions`,
      { trait_id: t.id }
    );
    if (res?.trait) revDrawerTrait.value = res.trait;
    revDrawerList.value = res?.revisions ?? [];
  } catch (err) {
    pushToast(`加载版本历史失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    revDrawerLoading.value = false;
  }
}

const rollingBackKey = ref("");

async function rollbackTraitTo(traitId: number, targetRevision?: number) {
  const targetText = targetRevision != null ? `特征 #${traitId} → v${targetRevision}` : `特征 #${traitId} → 上一版本`;
  const ok = await confirmAction({
    title: "确认回滚已发布特征",
    target: targetText,
    message: "回滚会立即覆写当前生效的特征内容并生成新修订记录，是否继续？",
    confirmLabel: "确认回滚",
    danger: true,
  });
  if (!ok) return;
  const key = `${traitId}:${targetRevision ?? "prev"}`;
  if (rollingBackKey.value) return;
  rollingBackKey.value = key;
  try {
    const res = await apiPost<{ trait?: LearningTrait; revisions?: TraitRevision[] }>(
      `${props.apiPrefix}/traits/rollback`,
      {
        trait_id: traitId,
        target_revision: targetRevision,
        actor: "admin",
      }
    );
    void logAudit("memory", "rollback_trait", { trait_id: traitId, target_revision: targetRevision ?? "prev" });
    pushToast(
      targetRevision != null ? `已回滚到版本 v${targetRevision}` : "已回滚到上一版本",
      "success"
    );
    if (res?.trait && revDrawerTrait.value?.id === traitId) {
      revDrawerTrait.value = res.trait;
    }
    if (res?.revisions) revDrawerList.value = res.revisions;
    await loadTraits();
    emit("changed");
  } catch (err) {
    pushToast(`回滚失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    rollingBackKey.value = "";
  }
}

async function loadMembers(resetOffset = false, allowClampRetry = true) {
  if (resetOffset) membersOffset.value = 0;
  loading.value = true;
  try {
    const res = await apiGet<{ items?: MemberProfile[]; total?: number }>(`${props.apiPrefix}/members`, {
      umo: props.umo || undefined,
      limit: PAGE_SIZE,
      offset: membersOffset.value,
    });
    const items = res?.items ?? [];
    const total = res?.total ?? items.length;
    members.value = items;
    membersTotal.value = total;
    membersLoaded.value = true;
    const clamped = resolveClampedPageOffset(membersOffset.value, items.length, total, PAGE_SIZE);
    if (clamped.nextOffset !== membersOffset.value) {
      membersOffset.value = clamped.nextOffset;
      if (clamped.shouldReload && allowClampRetry) {
        await loadMembers(false, false);
      }
    }
  } catch (err) {
    pushToast(`加载成员画像失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    loading.value = false;
  }
}

function pageMembers(delta: number) {
  const next = Math.max(0, membersOffset.value + delta * PAGE_SIZE);
  if (next >= membersTotal.value && delta > 0) return;
  membersOffset.value = next;
  void loadMembers();
}

async function loadRedlines() {
  loading.value = true;
  try {
    const res = await apiGet<RedlinesState>(`${props.apiPrefix}/redlines`);
    redlines.policy = res?.policy ?? "";
    redlines.builtin_phrases = res?.builtin_phrases ?? [];
    redlines.custom_phrases = [...(res?.custom_phrases ?? [])];
  } catch (err) {
    pushToast(`加载人格红线失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    loading.value = false;
  }
}

function addRedlinePhrase() {
  const phrase = newRedlinePhrase.value.trim();
  if (!phrase) return;
  if (!redlines.custom_phrases.includes(phrase)) {
    redlines.custom_phrases.push(phrase);
  }
  newRedlinePhrase.value = "";
}

function removeRedlinePhrase(phrase: string) {
  redlines.custom_phrases = redlines.custom_phrases.filter((p) => p !== phrase);
}

async function saveRedlines() {
  redlinesSaving.value = true;
  try {
    const res = await apiPost<RedlinesState>(`${props.apiPrefix}/redlines`, {
      policy: redlines.policy,
      custom_phrases: redlines.custom_phrases,
    });
    redlines.policy = res?.policy ?? redlines.policy;
    redlines.custom_phrases = [...(res?.custom_phrases ?? redlines.custom_phrases)];
    pushToast("已保存人格红线与自定义禁用词", "success");
  } catch (err) {
    pushToast(`保存人格红线失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    redlinesSaving.value = false;
  }
}

function jumpToMemberTraits(memberId: string, memberName?: string) {
  traitFilters.member_id = memberId;
  traitMemberLabel.value = memberName || memberId;
  innerSection.value = "traits";
  void loadTraits(true);
}

function clearTraitMemberFilter() {
  traitFilters.member_id = "";
  traitMemberLabel.value = "";
  void loadTraits(true);
}

async function refreshAll() {
  const tasks: Array<Promise<unknown>> = [
    loadReviews(false),
    loadTraits(false),
    loadRedlines(),
  ];
  if (innerSection.value === "members") {
    tasks.push(loadMembers(false));
  }
  if (innerSection.value === "relations") {
    tasks.push(Promise.resolve(relationsRef.value?.refresh()));
  }
  if (innerSection.value === "feedback") {
    tasks.push(Promise.resolve(feedbackRef.value?.refresh()));
  }
  await Promise.all(tasks);
}

watch(
  () => props.umo,
  () => {
    focusReview.value = 0;
    membersLoaded.value = false;
    void loadReviews(true);
    void loadTraits(true);
    if (innerSection.value === "members") {
      void loadMembers(true);
    }
  }
);

watch(innerSection, (next) => {
  if (next === "members" && !membersLoaded.value) {
    void loadMembers(true);
  }
});

onMounted(() => {
  void refreshAll();
});

defineExpose({ refresh: refreshAll });
</script>

<template>
  <div class="stack">
    <div class="row-between">
      <div class="chip-bar">
        <button class="chip" :class="{ active: innerSection === 'reviews' }" @click="innerSection = 'reviews'">
          <AppIcon name="shield" :size="13" />
          <span>审核与冲突（{{ reviewsTotal }}）</span>
        </button>
        <button class="chip" :class="{ active: innerSection === 'traits' }" @click="innerSection = 'traits'">
          <AppIcon name="sparkles" :size="13" />
          <span>学习特质与版本（{{ traitsTotal }}）</span>
        </button>
        <button class="chip" :class="{ active: innerSection === 'members' }" @click="innerSection = 'members'">
          <AppIcon name="users" :size="13" />
          <span>成员画像{{ membersLoaded ? `（${membersTotal}）` : "" }}</span>
        </button>
        <button class="chip" :class="{ active: innerSection === 'relations' }" @click="innerSection = 'relations'">
          <AppIcon name="message" :size="13" />
          <span>社交关系与亲密度</span>
        </button>
        <button class="chip" :class="{ active: innerSection === 'feedback' }" @click="innerSection = 'feedback'">
          <AppIcon name="activity" :size="13" />
          <span>发言效果与RL素材</span>
        </button>
        <button class="chip" :class="{ active: innerSection === 'redlines' }" @click="innerSection = 'redlines'">
          <AppIcon name="alert" :size="13" />
          <span>人格红线守护</span>
        </button>
      </div>
      <button v-if="innerSection === 'traits'" class="btn btn-sm btn-primary" @click="openCreateTrait">
        <AppIcon name="sparkles" :size="13" />
        <span>新增特质</span>
      </button>
    </div>

    <!-- 1. Unified Review & Conflict Queue -->
    <section v-if="innerSection === 'reviews'" class="card stack">
      <div class="card-header" style="margin-bottom: 0">
        <div>
          <h3 class="card-title">统一审核与记忆冲突队列</h3>
          <p class="card-desc">记忆冲突取代、学习特质提议与风险群史条目统一在此审阅并支持版本回滚。</p>
        </div>
        <div class="row">
          <label class="row" style="gap:6px">
            <input type="checkbox" v-model="reviewFilters.quarantined" @change="resetFocus" />
            仅看隔离群梗
          </label>
          <select :disabled="reviewFilters.quarantined" v-model="reviewFilters.domain" class="select" style="width: 120px" @change="resetFocus">
            <option value="">全部领域</option>
            <option value="memory">记忆</option>
            <option value="learning">学习</option>
            <option value="chronicle">群史</option>
          </select>
          <select :disabled="reviewFilters.quarantined" v-model="reviewFilters.status" class="select" style="width: 125px" @change="resetFocus">
            <option value="pending">待审核</option>
            <option value="approved">已通过</option>
            <option value="rejected">已驳回</option>
            <option value="rolled_back">已回滚</option>
            <option value="archived">已归档</option>
            <option value="all">全部状态</option>
          </select>
        </div>
      </div>

      <ReviewWorkbench v-if="umo" :key="boardVersion" :umo="umo" :api-prefix="apiPrefix" @inspect="inspectReview" @changed="inspectReview(0)" />
      <p v-else class="muted">选择群后可查看每日精选、相似候选和过期归档。</p>
      <button v-if="focusReview" class="btn btn-sm" @click="inspectReview(0)">正在单独查看 #{{ focusReview }} · 返回队列</button>
      <div v-if="pendingReviews.length" class="row-between card-subtle" style="padding: 8px 12px">
        <label class="row" style="font-size: 12.5px; cursor: pointer">
          <input
            type="checkbox"
            :checked="pendingReviews.length > 0 && pendingReviews.every((r) => selectedReviewIds.includes(r.id))"
            style="width: 15px; height: 15px; accent-color: var(--ds-accent)"
            @change="toggleSelectAllPending"
          />
          <span>全选待审核（已选 {{ selectedReviewIds.length }} / {{ pendingReviews.length }}）</span>
        </label>
        <div class="row">
          <button
            class="btn btn-sm btn-primary"
            :disabled="!selectedReviewIds.length || batchReviewBusy"
            @click="batchActReviews('approve')"
          >
            <AppIcon name="check" :size="12" /> 批量通过
          </button>
          <button
            class="btn btn-sm btn-danger"
            :disabled="!selectedReviewIds.length || batchReviewBusy"
            @click="batchActReviews('reject')"
          >
            批量驳回
          </button>
        </div>
      </div>

      <div v-if="reviews.length" class="stack" style="gap: 12px">
        <article v-for="r in reviews" :key="r.id" class="card-subtle stack" style="gap: 10px">
          <div class="row-between">
            <div class="row" style="flex-wrap: wrap">
              <input
                v-if="canBatch(r)"
                type="checkbox"
                :checked="selectedReviewIds.includes(r.id)"
                style="width: 15px; height: 15px; accent-color: var(--ds-accent); cursor: pointer"
                @change="toggleReviewSelect(r.id)"
              />
              <span class="badge mono">#{{ r.id }}</span>
              <span class="badge badge-info">{{ DOMAIN_LABELS[r.domain] || r.domain }}</span>
              <span class="badge">{{ r.kind }}</span>
              <span
                class="badge"
                :class="
                  r.status === 'pending'
                    ? 'badge-warn'
                    : r.status === 'approved'
                      ? 'badge-accent'
                      : 'badge-danger'
                "
              >
                {{ REVIEW_STATUS_LABELS[r.status] || r.status }}
              </span>
              <span class="badge mono muted">{{ r.umo }}</span>
            </div>
            <div class="row">
              <button v-if="r.review_state === 'recheck'" class="btn btn-sm" @click="actOnReview(r, 'repropose')">重新提审</button>
              <button v-else-if="r.status === 'pending' && r.review_state !== 'unavailable'" class="btn btn-sm btn-primary" @click="actOnReview(r, 'approve')">
                <AppIcon name="check" :size="13" /> 通过
              </button>
              <button v-if="r.status === 'pending'" class="btn btn-sm btn-danger" @click="actOnReview(r, 'reject')">
                驳回
              </button>
              <button v-if="r.status === 'approved'" class="btn btn-sm" @click="actOnReview(r, 'rollback')">
                <AppIcon name="undo" :size="13" /> 回滚
              </button>
            </div>
          </div>

          <div style="font-weight: 650">{{ r.title }}</div>
          <p v-if="r.review_state === 'unavailable'" class="muted">词条已隐藏或不可用，无法批准。</p>
          <p v-else-if="r.review_state === 'recheck'" class="muted">旧提案与现有版本不一致。请重新核对证据后单独提审。</p>
          <p v-else-if="r.review_quarantined" class="muted">当前词条已隔离。审核此版本后才能恢复群内查询。</p>
          <p v-if="r.current_meaning">现行释义　{{ r.current_meaning }}</p>
          <div v-if="r.reason" class="muted" style="font-size: 12.5px">说明：{{ r.reason }}</div>

          <!-- Conflict / Proposal Diff Box -->
          <div v-if="r.old_memory_content || (r.before && Object.keys(r.before).length) || r.payload" class="diff-box">
            <div v-if="r.old_memory_content || (r.before && Object.keys(r.before).length)" class="diff-pane is-before">
              <div class="field-label" style="margin-bottom: 4px">原值 / 旧记忆</div>
              <pre class="mono" style="margin: 0; white-space: pre-wrap; font-size: 12px">{{
                r.old_memory_content || summarizeJson(r.before?.base || r.before)
              }}</pre>
            </div>
            <div v-if="r.payload && Object.keys(r.payload).length" class="diff-pane is-after">
              <div class="field-label" style="margin-bottom: 4px">提议新值 / 变更载荷</div>
              <pre class="mono" style="margin: 0; white-space: pre-wrap; font-size: 12px">{{
                summarizeJson(r.payload)
              }}</pre>
            </div>
          </div>

          <div v-if="r.evidence_ids?.length" class="row">
            <span v-for="eid in r.evidence_ids" :key="eid" class="badge mono muted">溯源证据 #{{ eid }}</span>
          </div>
        </article>
      </div>
      <div v-else class="empty-state">
        <AppIcon name="check-circle" :size="24" />
        <span>当前筛选条件下暂无审核条目。</span>
      </div>
      <div v-if="reviewsTotal > PAGE_SIZE || reviewsOffset > 0" class="row-between" style="padding-top: 8px; border-top: 1px solid var(--ds-border)">
        <span class="muted" style="font-size: 12px">
          第 {{ Math.floor(reviewsOffset / PAGE_SIZE) + 1 }} / {{ Math.max(1, Math.ceil(reviewsTotal / PAGE_SIZE)) }} 页 · 共 {{ reviewsTotal }} 条审核
        </span>
        <div class="row">
          <button class="btn btn-sm" :disabled="reviewsOffset <= 0 || loading" @click="pageReviews(-1)">上一页</button>
          <button class="btn btn-sm" :disabled="reviewsOffset + PAGE_SIZE >= reviewsTotal || loading" @click="pageReviews(1)">下一页</button>
        </div>
      </div>
    </section>

    <!-- 2. Versioned Learning Traits -->
    <section v-else-if="innerSection === 'traits'" class="card stack">
      <div class="card-header" style="margin-bottom: 0">
        <div>
          <h3 class="card-title">版本化学习特质</h3>
          <p class="card-desc">管理角色从群聊中习得的黑话、表达节奏、群友偏好与关系特质，支持字段级版本 Diff 与定点回滚。</p>
        </div>
        <div class="row">
          <span v-if="traitFilters.member_id" class="badge badge-info">
            成员：{{ traitMemberLabel || traitFilters.member_id }}
            <button
              type="button"
              style="border: 0; background: transparent; color: inherit; cursor: pointer; font-weight: 700; padding: 0 2px"
              aria-label="清除成员筛选"
              @click="clearTraitMemberFilter"
            >
              ×
            </button>
          </span>
          <select v-model="traitFilters.category" class="select" style="width: 135px" @change="loadTraits(true)">
            <option value="">全部分类</option>
            <option v-for="(label, key) in CATEGORY_LABELS" :key="key" :value="key">{{ label }}</option>
          </select>
          <select v-model="traitFilters.status" class="select" style="width: 120px" @change="loadTraits(true)">
            <option value="active">生效中</option>
            <option value="rolled_back">已回滚</option>
            <option value="all">全部状态</option>
          </select>
        </div>
      </div>

      <div v-if="traits.length" class="grid-2">
        <article v-for="t in traits" :key="t.id" class="card-subtle stack" style="gap: 8px">
          <div class="row-between">
            <div class="row" style="flex-wrap: wrap">
              <span class="badge badge-terracotta">{{ CATEGORY_LABELS[t.category] || t.category }}</span>
              <strong class="mono">{{ t.trait_key }}</strong>
              <span class="badge mono">v{{ t.revision }}</span>
              <span v-if="t.member_id" class="badge mono muted">成员 {{ t.member_id }}</span>
            </div>
            <span class="badge" :class="t.status === 'active' ? 'badge-accent' : 'badge-warn'">
              {{ t.status === "active" ? "生效" : t.status }}
            </span>
          </div>

          <pre
            class="mono muted"
            style="margin: 0; font-size: 12px; white-space: pre-wrap; word-break: break-word; background: var(--ds-surface); padding: 8px 10px; border-radius: var(--ds-radius-xs); border: 1px solid var(--ds-border)"
          >{{ summarizeJson(t.value) }}</pre>

          <div class="row-between">
            <span class="muted mono" style="font-size: 11px">{{ t.umo }} · {{ formatTs(t.updated_at) }}</span>
            <div class="row">
              <button class="btn btn-sm" @click="openTraitRevisions(t)">
                <AppIcon name="clock" :size="12" /> 版本历史
              </button>
              <button class="btn btn-sm" @click="openEditTrait(t)">编辑</button>
              <button class="btn btn-sm btn-danger" title="删除特质" @click="deleteTrait(t)">
                <AppIcon name="trash" :size="12" />
              </button>
            </div>
          </div>
        </article>
      </div>
      <div v-else class="empty-state">
        <AppIcon name="sparkles" :size="24" />
        <span>当前条件下暂无学习特质，可手动新增或等待对话自动学习。</span>
      </div>
      <div v-if="traitsTotal > PAGE_SIZE || traitsOffset > 0" class="row-between" style="padding-top: 8px; border-top: 1px solid var(--ds-border)">
        <span class="muted" style="font-size: 12px">
          第 {{ Math.floor(traitsOffset / PAGE_SIZE) + 1 }} / {{ Math.max(1, Math.ceil(traitsTotal / PAGE_SIZE)) }} 页 · 共 {{ traitsTotal }} 项
        </span>
        <div class="row">
          <button class="btn btn-sm" :disabled="traitsOffset <= 0 || loading" @click="pageTraits(-1)">上一页</button>
          <button class="btn btn-sm" :disabled="traitsOffset + PAGE_SIZE >= traitsTotal || loading" @click="pageTraits(1)">下一页</button>
        </div>
      </div>
    </section>

    <!-- 3. Member Profiles & Social Relations -->
    <section v-else-if="innerSection === 'members'" class="card stack">
      <div class="card-header" style="margin-bottom: 0">
        <div>
          <h3 class="card-title">群成员画像与社交关系</h3>
          <p class="card-desc">聚合每位活跃成员的发言证据、传记评级、偏好习惯与社交关系网络。</p>
        </div>
        <span class="badge badge-accent">共 {{ membersTotal }} 位成员</span>
      </div>

      <div v-if="members.length" class="grid-2">
        <article v-for="m in members" :key="`${m.umo}:${m.member_id}`" class="card-subtle stack" style="gap: 10px">
          <div class="row-between" style="align-items: flex-start">
            <div class="row">
              <span class="avatar-sm">{{ monogram(m.member_name || m.member_id) }}</span>
              <div>
                <div class="row" style="gap: 6px">
                  <strong>{{ m.member_name || m.member_id }}</strong>
                  <span v-if="m.biography_tier" class="badge badge-info">{{ m.biography_tier }}</span>
                  <span v-if="m.hidden" class="badge badge-warn">隐私隐藏</span>
                </div>
                <div class="mono muted" style="font-size: 11px">
                  ID: {{ m.member_id }} · {{ m.umo }}
                </div>
              </div>
            </div>
            <button
              class="btn btn-sm btn-ghost"
              @click="expandedMembers[`${m.umo}:${m.member_id}`] = !expandedMembers[`${m.umo}:${m.member_id}`]"
            >
              {{ expandedMembers[`${m.umo}:${m.member_id}`] ? "收起详情" : "展开画像" }}
            </button>
          </div>

          <div class="row" style="flex-wrap: wrap">
            <span class="badge">证据 {{ m.evidence_count }}</span>
            <span class="badge">事件 {{ m.event_count ?? 0 }}</span>
            <span class="badge">积分 {{ m.points ?? 0 }}</span>
            <span class="badge badge-terracotta">特质 {{ m.trait_count ?? 0 }}</span>
            <span v-if="m.last_seen" class="muted" style="font-size: 11.5px; margin-left: auto">
              最近活跃 {{ formatTs(m.last_seen) }}
            </span>
          </div>

          <div
            v-if="expandedMembers[`${m.umo}:${m.member_id}`]"
            class="stack"
            style="gap: 8px; padding-top: 8px; border-top: 1px solid var(--ds-border)"
          >
            <div v-if="m.relations?.length">
              <div class="field-label" style="margin-bottom: 4px">社交关系 ({{ m.relations.length }})</div>
              <div class="stack" style="gap: 4px">
                <div v-for="(rel, i) in m.relations" :key="i" class="badge mono" style="white-space: normal; justify-content: flex-start">
                  {{ summarizeJson(rel) }}
                </div>
              </div>
            </div>
            <div v-if="m.preferences?.length">
              <div class="field-label" style="margin-bottom: 4px">兴趣偏好 ({{ m.preferences.length }})</div>
              <div class="stack" style="gap: 4px">
                <div v-for="(pref, i) in m.preferences" :key="i" class="badge mono" style="white-space: normal; justify-content: flex-start">
                  {{ summarizeJson(pref) }}
                </div>
              </div>
            </div>
            <div v-if="m.typing_habits?.length">
              <div class="field-label" style="margin-bottom: 4px">发言习惯 ({{ m.typing_habits.length }})</div>
              <div class="stack" style="gap: 4px">
                <div v-for="(h, i) in m.typing_habits" :key="i" class="badge mono" style="white-space: normal; justify-content: flex-start">
                  {{ summarizeJson(h) }}
                </div>
              </div>
            </div>
            <div v-if="!m.relations?.length && !m.preferences?.length && !m.typing_habits?.length" class="muted" style="font-size: 12.5px">
              该成员暂未沉淀细分关系或偏好标签。
            </div>
          </div>
        </article>
      </div>
      <div v-else class="empty-state">
        <AppIcon name="users" :size="24" />
        <span>当前会话暂无成员画像记录。</span>
      </div>
      <div v-if="membersTotal > PAGE_SIZE || membersOffset > 0" class="row-between" style="padding-top: 8px; border-top: 1px solid var(--ds-border)">
        <span class="muted" style="font-size: 12px">
          第 {{ Math.floor(membersOffset / PAGE_SIZE) + 1 }} / {{ Math.max(1, Math.ceil(membersTotal / PAGE_SIZE)) }} 页 · 共 {{ membersTotal }} 位成员
        </span>
        <div class="row">
          <button class="btn btn-sm" :disabled="membersOffset <= 0 || loading" @click="pageMembers(-1)">上一页</button>
          <button class="btn btn-sm" :disabled="membersOffset + PAGE_SIZE >= membersTotal || loading" @click="pageMembers(1)">下一页</button>
        </div>
      </div>
    </section>

    <!-- 3.5 Group Social Relations & Intimacy -->
    <MemoryRelationsPanel
      v-else-if="innerSection === 'relations'"
      ref="relationsRef"
      :api-prefix="apiPrefix"
      :umo="umo"
      :available-umos="availableUmos"
      @changed="emit('changed')"
      @jump-traits="jumpToMemberTraits"
      @jump-biography="(id, name) => emit('jump-biography', id, name)"
    />

    <!-- 3.8 Utterance Feedback & RL Dataset -->
    <MemoryFeedbackPanel
      v-else-if="innerSection === 'feedback'"
      ref="feedbackRef"
      :api-prefix="apiPrefix"
      :umo="umo"
      :available-umos="availableUmos"
      @changed="emit('changed')"
    />

    <!-- 4. Persona Redlines Guard -->
    <section v-else class="card stack">
      <div class="card-header" style="margin-bottom: 0">
        <div>
          <h3 class="card-title">人格红线守护</h3>
          <p class="card-desc">防止群聊学习与外部注入改写 Bot 的核心人格、立场或系统指令，所有学习特质写入均强制校验。</p>
        </div>
        <button class="btn btn-primary" :disabled="redlinesSaving" @click="saveRedlines">
          <AppIcon name="check" :size="14" />
          <span>{{ redlinesSaving ? "保存中..." : "保存红线规则" }}</span>
        </button>
      </div>

      <div class="field">
        <label class="field-label">核心红线策略说明（注入提取提示词）</label>
        <textarea v-model="redlines.policy" class="textarea" rows="3" />
      </div>

      <div class="field">
        <label class="field-label">内置不可绕过禁用指令词（只读）</label>
        <div class="row" style="flex-wrap: wrap; gap: 6px">
          <span v-for="p in redlines.builtin_phrases" :key="p" class="badge badge-danger">{{ p }}</span>
        </div>
      </div>

      <div class="field">
        <label class="field-label">自定义追加禁用词</label>
        <form class="row" @submit.prevent="addRedlinePhrase">
          <input
            v-model="newRedlinePhrase"
            type="text"
            class="input"
            style="max-width: 320px"
            placeholder="输入禁止进入学习特质的敏感词或指令..."
          />
          <button type="submit" class="btn">添加</button>
        </form>
        <div v-if="redlines.custom_phrases.length" class="row" style="flex-wrap: wrap; gap: 6px; margin-top: 8px">
          <span v-for="p in redlines.custom_phrases" :key="p" class="badge badge-warn">
            <span>{{ p }}</span>
            <button
              type="button"
              style="border: 0; background: transparent; color: inherit; cursor: pointer; padding: 0 2px; font-weight: 700"
              aria-label="移除"
              @click="removeRedlinePhrase(p)"
            >
              ×
            </button>
          </span>
        </div>
        <span v-else class="muted" style="font-size: 12px; margin-top: 4px">尚未添加自定义禁用词。</span>
      </div>
    </section>

    <!-- Trait Create / Edit Modal -->
    <BaseModal
      :open="traitModalOpen"
      :title="editingTraitId == null ? '新增学习特质' : `编辑学习特质 #${editingTraitId}`"
      subtitle="支持 JSON 对象或纯文本；写入时将自动通过人格红线校验。"
      @close="traitModalOpen = false"
    >
      <div class="stack" style="gap: 12px">
        <div v-if="editingTraitId == null" class="grid-2">
          <div class="field">
            <label class="field-label">所属会话 (UMO)</label>
            <input v-model="traitForm.umo" list="trait-umo-list" type="text" class="input mono" />
            <datalist id="trait-umo-list">
              <option v-for="u in availableUmos" :key="u" :value="u" />
            </datalist>
          </div>
          <div class="field">
            <label class="field-label">特质分类</label>
            <select v-model="traitForm.category" class="select">
              <option v-for="key in CREATE_CATEGORY_KEYS" :key="key" :value="key">
                {{ CATEGORY_LABELS[key] || key }} ({{ key }})
              </option>
            </select>
          </div>
        </div>
        <div v-if="editingTraitId == null" class="grid-2">
          <div class="field">
            <label class="field-label">特质键名 (trait_key)</label>
            <input v-model="traitForm.trait_key" type="text" class="input mono" placeholder="如 greeting_tone" />
          </div>
          <div class="field">
            <label class="field-label">关联成员 ID（可选）</label>
            <input v-model="traitForm.member_id" type="text" class="input mono" placeholder="留空表示全群生效" />
          </div>
        </div>
        <div class="field">
          <label class="field-label">特质值 (JSON 对象或文本)</label>
          <textarea v-model="traitForm.valueText" class="textarea mono" rows="5" />
        </div>
        <div class="grid-2">
          <div class="field">
            <label class="field-label">变更原因 / 备注</label>
            <input v-model="traitForm.reason" type="text" class="input" />
          </div>
          <div v-if="editingTraitId != null" class="field">
            <label class="field-label">状态</label>
            <select v-model="traitForm.status" class="select">
              <option value="active">生效中 (active)</option>
              <option value="rolled_back">已回滚 (rolled_back)</option>
            </select>
          </div>
          <label v-else class="row" style="align-self: end; height: 36px; font-size: 13px; cursor: pointer">
            <input v-model="traitForm.auto_approve" type="checkbox" />
            <span>立即生效（取消勾选则进入待审核队列）</span>
          </label>
        </div>
      </div>
      <template #footer>
        <button class="btn" @click="traitModalOpen = false">取消</button>
        <button class="btn btn-primary" :disabled="traitSaving" @click="saveTrait">
          {{ traitSaving ? "保存中..." : "保存特质" }}
        </button>
      </template>
    </BaseModal>

    <!-- Trait Revision History & Diff Drawer -->
    <BaseDrawer
      :open="revDrawerOpen"
      :title="`特质版本历史：${revDrawerTrait?.trait_key || ''}`"
      :subtitle="revDrawerTrait ? `当前版本 v${revDrawerTrait.revision} · 分类 ${CATEGORY_LABELS[revDrawerTrait.category] || revDrawerTrait.category}` : ''"
      width="580px"
      @close="revDrawerOpen = false"
    >
      <div v-if="revDrawerLoading" class="stack">
        <div v-for="n in 3" :key="n" class="skeleton" style="height: 90px" />
      </div>
      <div v-else-if="revDrawerList.length" class="stack" style="gap: 12px">
        <article v-for="rev in revDrawerList" :key="rev.id" class="card-subtle stack" style="gap: 8px">
          <div class="row-between">
            <div class="row">
              <span class="badge badge-accent mono">v{{ rev.revision }}</span>
              <span v-if="rev.actor" class="badge">{{ rev.actor }}</span>
              <span class="muted" style="font-size: 11.5px">{{ formatTs(rev.created_at) }}</span>
            </div>
            <button
              v-if="revDrawerTrait && rev.revision !== revDrawerTrait.revision"
              class="btn btn-sm"
              :disabled="Boolean(rollingBackKey)"
              @click="rollbackTraitTo(rev.trait_id, rev.revision)"
            >
              <AppIcon name="undo" :size="12" />
              <span>{{ rollingBackKey === `${rev.trait_id}:${rev.revision}` ? "回滚中..." : "回滚到此版本" }}</span>
            </button>
          </div>
          <div v-if="rev.reason" class="muted" style="font-size: 12px">变更说明：{{ rev.reason }}</div>

          <div v-if="rev.diff && Object.keys(rev.diff).length" class="stack" style="gap: 6px">
            <div v-for="(change, field) in rev.diff" :key="field" class="diff-pane">
              <div class="field-label mono" style="margin-bottom: 4px">字段：{{ field }}</div>
              <div class="mono" style="font-size: 12px; color: var(--ds-danger)">- {{ summarizeJson(change.before) }}</div>
              <div class="mono" style="font-size: 12px; color: var(--ds-accent)">+ {{ summarizeJson(change.after) }}</div>
            </div>
          </div>
          <pre
            v-else
            class="mono muted"
            style="margin: 0; font-size: 12px; white-space: pre-wrap; background: var(--ds-surface); padding: 8px; border-radius: var(--ds-radius-xs)"
          >{{ summarizeJson(rev.value) }}</pre>
        </article>
      </div>
      <div v-else class="empty-state">暂无历史版本快照。</div>
    </BaseDrawer>
  </div>
</template>
