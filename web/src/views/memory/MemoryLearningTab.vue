<script setup lang="ts">
import { computed, onMounted, onScopeDispose, reactive, ref, shallowRef, watch } from "vue";
import { position, remember, type LearningSection } from "@/composables/consoleNavigation";
import { apiGet, apiPost, resolveClampedPageOffset } from "@/api/client";
import { batchSummary, useReviewBatch } from "./useReviewBatch";
import { useLatestRequest } from "@/composables/useLatestRequest";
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
  risk?: boolean;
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

const innerSection = ref<LearningSection>(position.value.tab === "memory" && position.value.sub === "learning"
  ? position.value.section : "reviews");
const relationsRef = ref<InstanceType<typeof MemoryRelationsPanel> | null>(null);
const feedbackRef = ref<InstanceType<typeof MemoryFeedbackPanel> | null>(null);
const membersLoading = ref(false);
let scopeController = new AbortController();
onScopeDispose(() => scopeController.abort());

// Reviews
const boardVersion = ref(0);
const boardOpen = ref(false);
const groupSelected = computed(() => /^[^:]+:(groupmessage|group_message|guildmessage|group):.+/i.test(props.umo));
const expandedReview = ref<number | null>(null);
const batch = useReviewBatch(props);
const { failures: batchFailures, resultText: batchResult, auditWarning } = batch;
const FAILURE_PAGE_SIZE = 20;
const failureOffset = ref(0);
const failurePage = computed(() => batchFailures.value.slice(failureOffset.value, failureOffset.value + FAILURE_PAGE_SIZE));
watch(batchFailures, () => { failureOffset.value = 0; });
const retryIds = ref<number[]>([]);
const reviewsLoading = ref(false);
const reviewsReady = ref(false);
const reviewsError = ref("");
function recheckFailures() {
  if (batchReviewBusy.value || !batchFailures.value.length) return;
  retryIds.value = batchFailures.value.slice(0, 100).map(row => row.review_id);
  focusReview.value = 0;
  Object.assign(reviewFilters, { quarantined: false, status: "pending", domain: "" });
  void loadReviews(true);
}
const focusReview = ref(0);
function inspectReview(id: number) {
  retryIds.value = [];
  focusReview.value = id;
  Object.assign(reviewFilters, { quarantined: false, status: "pending", domain: "learning" });
  void loadReviews(true);
}
function resetFocus() {
  retryIds.value = [];
  focusReview.value = 0;
  void loadReviews(true);
}
const reviewFilters = reactive({ status: "pending", domain: "", quarantined: false });
let reviewRequest = 0;
const reviews = shallowRef<ReviewItem[]>([]);
const reviewsTotal = ref(0);
const reviewsOffset = ref(0);
const selectedReviewIds = ref<number[]>([]);
const batchReviewBusy = ref(false);
const canBatch = (r: ReviewItem) => !!r.umo && (!props.umo || props.umo === r.umo) &&
  r.status === "pending" && !r.manual_only && !r.review_quarantined &&
  r.review_state !== "recheck" && r.review_state !== "unavailable";
const pendingReviews = computed(() => reviews.value.filter(canBatch));

// Traits
const PAGE_SIZE = 50;
const traitFilters = reactive({ category: "", status: "active", member_id: "" });
const traitMemberLabel = ref("");
const traits = shallowRef<LearningTrait[]>([]);
const traitsLoading = ref(false);
const traitsReady = ref(false);
const beginTraits = useLatestRequest();
const beginHistory = useLatestRequest();
const beginMembers = useLatestRequest();
const editingTrait = ref<LearningTrait | null>(null);
const deletingTrait = ref(false);
const rollingBackKey = ref("");
const traitBusy = computed(() => traitSaving.value || deletingTrait.value || !!rollingBackKey.value);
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
const members = shallowRef<MemberProfile[]>([]);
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
const redlinesLoading = ref(false);
const redlinesReady = ref(false);
const beginRedlines = useLatestRequest();

function currentTrait(t: LearningTrait) {
  return traitsReady.value && !traitsLoading.value && !!t.umo && (!props.umo || t.umo === props.umo)
    && Number.isSafeInteger(t.revision) && t.revision > 0 && !!t.status
    && traits.value.some(row => row.id === t.id && row.umo === t.umo && row.revision === t.revision && row.status === t.status);
}

function traitGuard(t: LearningTrait) {
  return {
    trait_id: t.id, umo: props.umo || t.umo,
    expected_umo: t.umo, expected_revision: t.revision, expected_status: t.status,
  };
}

function closeTraitEditor() {
  traitModalOpen.value = false;
  editingTrait.value = null;
  editingTraitId.value = null;
  Object.assign(traitForm, { umo: "", trait_key: "", member_id: "", valueText: "", reason: "" });
}

function closeHistory() {
  beginHistory();
  revDrawerOpen.value = false;
  revDrawerLoading.value = false;
  revDrawerTrait.value = null;
  revDrawerList.value = [];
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
  const signal = scopeController.signal;
  const scope = props.umo;
  const current = () => !signal.aborted && request === reviewRequest && scope === props.umo;
  selectedReviewIds.value = [];
  expandedReview.value = null;
  reviewsError.value = "";
  reviewsReady.value = false;
  reviews.value = [];
  reviewsTotal.value = 0;
  reviewsLoading.value = true;
  try {
    const res = await apiGet<{ items?: ReviewItem[]; total?: number }>(`${props.apiPrefix}/reviews`, {
      umo: props.umo || undefined,
      review_id: focusReview.value || undefined,
      review_ids: retryIds.value.join(",") || undefined,
      quarantined: reviewFilters.quarantined || undefined,
      status: reviewFilters.status || "all",
      domain: reviewFilters.domain || undefined,
      limit: PAGE_SIZE,
      offset: reviewsOffset.value,
    });
    if (!current()) return;
    if (!Array.isArray(res?.items)) throw Error("审核列表无效");
    const items = res.items.filter(row => (!scope || row.umo === scope) &&
      (!retryIds.value.length || (retryIds.value.includes(row.id) && row.status === "pending" &&
        batchFailures.value.some(f => f.review_id === row.id && f.umo === row.umo))));
    const total = items.length === res.items.length ? res.total ?? items.length : items.length;
    reviews.value = items;
    reviewsTotal.value = total;
    reviewsReady.value = true;
    if (focusReview.value && items.length === 1) expandedReview.value = items[0]!.id;
    if (retryIds.value.length) selectedReviewIds.value = pendingReviews.value.map(r => r.id);
    const clamped = resolveClampedPageOffset(reviewsOffset.value, items.length, total, PAGE_SIZE);
    if (clamped.nextOffset !== reviewsOffset.value) {
      reviewsOffset.value = clamped.nextOffset;
      if (clamped.shouldReload && allowClampRetry) {
        await loadReviews(false, false);
      }
    }
  } catch (err) {
    if (current()) reviewsError.value = err instanceof Error ? err.message : String(err);
  } finally {
    if (current()) reviewsLoading.value = false;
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
  const signal = scopeController.signal;
  if (batchReviewBusy.value) return;
  if (action !== "approve" || item.review_quarantined) {
    const ok = await confirmAction({
      title: `确认${labels[action]}审核条目`,
      target: `${item.umo} · #${item.id} · ${item.title}`,
      message: action === "repropose" ? "将按当前版本复核证据并生成新提案，仍需单独通过才能公开。" :
        action === "approve" ? "通过后，仅此版本的释义会在原群公开。" : "确定执行该操作吗？",
      confirmLabel: `确认${labels[action]}`,
      danger: true,
    }, signal);
    if (!ok) return;
  }
  if (signal.aborted || batchReviewBusy.value || scope !== props.umo || (scope && item.umo !== scope)) return;
  try {
    await apiPost(`${props.apiPrefix}/reviews/action`, {
      review_id: item.id,
      umo: item.umo,
      action,
      actor: "admin",
    });
    void logAudit("memory", `review_${action}`, { review_id: item.id });
    if (signal.aborted) return;
    batch.resolved([item.id]);
    pushToast(`审核条目 #${item.id} 已${labels[action]}`, "success");
    boardVersion.value++;
    focusReview.value = 0;
    invalidateTraits();
    invalidateMembers();
    await loadReviews();
    if (!signal.aborted) emit("changed");
  } catch (err) {
    if (!signal.aborted) pushToast(`审核操作失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

function toggleReviewSelect(id: number) {
  if (batchReviewBusy.value || !pendingReviews.value.some(r => r.id === id)) return;
  if (selectedReviewIds.value.includes(id)) {
    selectedReviewIds.value = selectedReviewIds.value.filter((x) => x !== id);
  } else {
    selectedReviewIds.value = [...selectedReviewIds.value, id];
  }
}

function toggleSelectAllPending() {
  if (batchReviewBusy.value) return;
  const ids = pendingReviews.value.map((r) => r.id);
  if (ids.length && ids.every((id) => selectedReviewIds.value.includes(id))) {
    selectedReviewIds.value = [];
  } else {
    selectedReviewIds.value = ids;
  }
}

async function batchActReviews(action: "approve" | "reject") {
  if (batchReviewBusy.value || !selectedReviewIds.value.length) return;
  const signal = scopeController.signal;
  const page = reviewRequest;
  const selected = pendingReviews.value.filter(item => selectedReviewIds.value.includes(item.id));
  if (selected.length !== selectedReviewIds.value.length) {
    pushToast("所选记录已失效，请重新勾选", "error");
    return;
  }
  const label = action === "approve" ? "批量通过" : "批量驳回";
  batchReviewBusy.value = true;
  try {
    const ok = await confirmAction({
      title: `${label}待审核条目`,
      target: `已选 ${selected.length} 条审核记录`,
      message: batchSummary(selected),
      warning: action === "reject" ? "驳回后对应提案将不会生效。" : "通过后将立即写入记忆、特质或群史库。",
      confirmLabel: `确认${label}`,
      danger: action === "reject",
      highDanger: selected.length >= 2 && action === "reject",
    }, signal);
    if (!ok || signal.aborted || page !== reviewRequest || selected.length !== selectedReviewIds.value.length ||
        selected.some(item => !canBatch(item) || !selectedReviewIds.value.includes(item.id))) return;
    const { failedIds, succeeded } = await batch.submit(action, selected, signal);
    if (signal.aborted) return;
    if (page === reviewRequest) {
      selectedReviewIds.value = failedIds;
      reviews.value = reviews.value.filter(item => !succeeded.includes(item.id));
      reviewsTotal.value = Math.max(0, reviewsTotal.value - succeeded.length);
      if (retryIds.value.length) retryIds.value = retryIds.value.filter(id => !succeeded.includes(id));
    }
    if (succeeded.length) {
      boardVersion.value++;
      if (!failedIds.length && page === reviewRequest) void loadReviews();
      invalidateTraits();
      invalidateMembers();
      if (!signal.aborted) emit("changed");
    }
  } catch (err) {
    if (!signal.aborted) pushToast(`${label}失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    if (!signal.aborted) batchReviewBusy.value = false;
  }
}

function invalidateTraits() {
  beginTraits();
  traits.value = [];
  traitsReady.value = false;
  traitsLoading.value = false;
  traitsTotal.value = 0;
  if (innerSection.value === "traits") void loadTraits();
}

function invalidateMembers() {
  beginMembers();
  membersLoaded.value = false;
  membersLoading.value = false;
  members.value = [];
  membersTotal.value = 0;
  for (const key of Object.keys(expandedMembers)) delete expandedMembers[key];
  if (innerSection.value === "members") void loadMembers();
}

async function loadTraits(resetOffset = false, allowClampRetry = true) {
  if (resetOffset) traitsOffset.value = 0;
  const latest = beginTraits();
  const signal = scopeController.signal;
  const room = props.umo;
  const offset = traitsOffset.value;
  const current = () => !signal.aborted && latest() && room === props.umo && traitsOffset.value === offset;
  traits.value = [];
  traitsTotal.value = 0;
  traitsReady.value = false;
  traitsLoading.value = true;
  try {
    const res = await apiGet<{ items?: LearningTrait[]; total?: number }>(`${props.apiPrefix}/traits`, {
      umo: room || undefined,
      category: traitFilters.category || undefined,
      status: traitFilters.status || "all",
      member_id: traitFilters.member_id || undefined,
      limit: PAGE_SIZE, offset,
    });
    if (!current()) return;
    if (!Array.isArray(res?.items)) throw Error("特质列表无效，请刷新");
    const items = res.items.filter(item => item.umo && (!room || item.umo === room));
    const total = items.length === res.items.length ? res.total ?? items.length : items.length;
    const clamped = resolveClampedPageOffset(offset, items.length, total, PAGE_SIZE);
    traitsOffset.value = clamped.nextOffset;
    if (clamped.shouldReload && allowClampRetry) return await loadTraits(false, false);
    traits.value = items;
    traitsTotal.value = total;
    traitsReady.value = true;
  } catch (err) {
    if (current()) pushToast(`加载学习特质失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    if (latest()) traitsLoading.value = false;
  }
}

function pageTraits(delta: number) {
  const next = Math.max(0, traitsOffset.value + delta * PAGE_SIZE);
  if (next >= traitsTotal.value && delta > 0) return;
  traitsOffset.value = next;
  void loadTraits();
}

function openCreateTrait() {
  if (!traitsReady.value || traitBusy.value) return;
  editingTrait.value = null;
  editingTraitId.value = null;
  traitForm.umo = props.umo;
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
  if (traitBusy.value || !currentTrait(t)) return;
  editingTrait.value = { ...t };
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
  if (!traitModalOpen.value || traitBusy.value || !traitsReady.value) return;
  const signal = scopeController.signal;
  const original = editingTrait.value;
  const room = traitForm.umo.trim();
  if ((props.umo && room !== props.umo) || (original?.id ?? null) !== editingTraitId.value ||
      (original && (room !== original.umo || !currentTrait(original)))) {
    pushToast("会话或特质已变化，请刷新并重新编辑", "error");
    return;
  }
  traitSaving.value = true;
  try {
    const parsedValue = parseTraitValue(traitForm.valueText);
    if (!original) {
      if (!room || !traitForm.trait_key.trim()) {
        pushToast("请填写会话 UMO 和特质键名 (trait_key)", "error");
        return;
      }
      const res = await apiPost<{ status?: string }>(`${props.apiPrefix}/traits/create`, {
        umo: room, expected_umo: props.umo || room, expected_revision: 0,
        category: traitForm.category,
        trait_key: traitForm.trait_key.trim(),
        member_id: traitForm.member_id.trim() || undefined,
        value: parsedValue,
        reason: traitForm.reason.trim() || "admin_manual",
        auto_approve: traitForm.auto_approve,
        actor: "admin",
      });
      if (signal.aborted) return;
      pushToast(
        res?.status === "pending_review"
          ? "已提交特质变更至待审核队列"
          : "已新增学习特质（已通过人格红线校验）",
        "success"
      );
    } else {
      await apiPost(`${props.apiPrefix}/traits/update`, {
        ...traitGuard(original),
        value: parsedValue,
        status: traitForm.status,
        reason: traitForm.reason.trim() || "manual_edit",
        actor: "admin",
      });
      if (signal.aborted) return;
      pushToast(`已更新特质 #${original.id} 并记录新版本`, "success");
    }
    closeTraitEditor();
    reviewRequest++;
    reviewsReady.value = reviewsLoading.value = false;
    invalidateMembers();
    if (innerSection.value === "reviews") void loadReviews();
    await loadTraits();
    if (!signal.aborted) emit("changed");
  } catch (err) {
    if (!signal.aborted) pushToast(`保存特质失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    if (!signal.aborted) traitSaving.value = false;
  }
}

async function deleteTrait(t: LearningTrait) {
  if (traitBusy.value || !currentTrait(t)) return;
  const signal = scopeController.signal;
  const original = { ...t };
  deletingTrait.value = true;
  try {
    const ok = await confirmAction({
      title: "删除学习特质",
      target: `${t.umo} · ${t.trait_key} (#${t.id} · v${t.revision})`,
      message: "确认删除此特质及其全部版本记录吗？",
      confirmLabel: "确认删除",
      danger: true,
    }, signal);
    if (!ok || signal.aborted || !currentTrait(original)) return;
    const res = await apiPost<{ deleted?: boolean }>(`${props.apiPrefix}/traits/delete`, traitGuard(original));
    if (res?.deleted === false) throw Error("特质已不存在，请刷新后核对");
    void logAudit("memory", "delete_trait", { ...traitGuard(original), trait_key: original.trait_key });
    if (signal.aborted) return;
    pushToast(`已删除学习特质 ${original.trait_key}`, "success");
    invalidateMembers();
    await loadTraits();
    if (!signal.aborted) emit("changed");
  } catch (err) {
    if (!signal.aborted) pushToast(`删除特质失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    if (!signal.aborted) deletingTrait.value = false;
  }
}

async function openTraitRevisions(t: LearningTrait) {
  if (traitBusy.value || !currentTrait(t)) return;
  const latest = beginHistory();
  const signal = scopeController.signal;
  revDrawerTrait.value = { ...t };
  revDrawerList.value = [];
  revDrawerOpen.value = true;
  revDrawerLoading.value = true;
  try {
    const res = await apiGet<{ trait?: LearningTrait; revisions?: TraitRevision[] }>(
      `${props.apiPrefix}/traits/revisions`, { trait_id: t.id, umo: t.umo }
    );
    if (!latest() || signal.aborted || !revDrawerOpen.value) return;
    const head = res?.trait;
    if (!head || head.id !== t.id || head.umo !== t.umo || head.revision !== t.revision ||
        !currentTrait(head) || res.revisions?.some(row => row.trait_id !== t.id)) {
      throw Error("特质或版本已变化，请刷新后重试");
    }
    revDrawerList.value = res.revisions ?? [];
  } catch (err) {
    if (!latest() || signal.aborted) return;
    closeHistory();
    pushToast(`加载版本历史失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    if (latest()) revDrawerLoading.value = false;
  }
}

async function rollbackTraitTo(traitId: number, targetRevision?: number) {
  const t = revDrawerTrait.value;
  if (traitBusy.value || !revDrawerOpen.value || revDrawerLoading.value || !t ||
      t.id !== traitId || !currentTrait(t) || (targetRevision != null &&
      !revDrawerList.value.some(r => r.trait_id === traitId && r.revision === targetRevision && r.revision !== t.revision))) return;
  const signal = scopeController.signal;
  const target = targetRevision != null ? `v${targetRevision}` : "上一版本";
  rollingBackKey.value = `${traitId}:${targetRevision ?? "prev"}`;
  try {
    const ok = await confirmAction({
      title: "确认回滚已发布特质",
      target: `${t.umo} · ${t.trait_key} (#${traitId} · v${t.revision}) → ${target}`,
      message: "回滚会立即覆盖当前生效的特质内容并生成新修订记录，是否继续？",
      confirmLabel: "确认回滚",
      danger: true,
    }, signal);
    if (!ok || signal.aborted || !revDrawerOpen.value || revDrawerTrait.value !== t || !currentTrait(t)) return;
    const guard = traitGuard(t);
    const res = await apiPost<{ trait?: LearningTrait; revisions?: TraitRevision[] }>(
      `${props.apiPrefix}/traits/rollback`, { ...guard, target_revision: targetRevision, actor: "admin" }
    );
    void logAudit("memory", "rollback_trait", { ...guard, target_revision: targetRevision ?? "prev" });
    if (signal.aborted) return;
    pushToast(`已回滚到${target}`, "success");
    invalidateMembers();
    if (revDrawerOpen.value && revDrawerTrait.value === t) {
      if (res?.trait?.id === traitId && res.trait.umo === t.umo && res.revisions?.every(r => r.trait_id === traitId)) {
        revDrawerTrait.value = res.trait;
        revDrawerList.value = res.revisions;
      } else closeHistory();
    }
    await loadTraits();
    if (!signal.aborted) emit("changed");
  } catch (err) {
    if (!signal.aborted) pushToast(`回滚失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    if (!signal.aborted) rollingBackKey.value = "";
  }
}

async function loadMembers(resetOffset = false, allowClampRetry = true) {
  if (resetOffset) membersOffset.value = 0;
  const latest = beginMembers();
  const signal = scopeController.signal;
  membersLoading.value = true;
  membersLoaded.value = false;
  members.value = [];
  try {
    const res = await apiGet<{ items?: MemberProfile[]; total?: number }>(`${props.apiPrefix}/members`, {
      umo: props.umo || undefined,
      limit: PAGE_SIZE,
      offset: membersOffset.value,
    });
    if (!latest() || signal.aborted) return;
    const items = (res?.items ?? []).filter(row => !props.umo || row.umo === props.umo);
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
    if (latest() && !signal.aborted) pushToast(`加载成员画像失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    if (latest() && !signal.aborted) membersLoading.value = false;
  }
}

function pageMembers(delta: number) {
  const next = Math.max(0, membersOffset.value + delta * PAGE_SIZE);
  if (next >= membersTotal.value && delta > 0) return;
  membersOffset.value = next;
  void loadMembers();
}

async function loadRedlines() {
  if (redlinesLoading.value || redlinesSaving.value) return;
  const current = beginRedlines();
  redlinesLoading.value = true;
  redlinesReady.value = false;
  try {
    const res = await apiGet<RedlinesState>(`${props.apiPrefix}/redlines`);
    if (!current()) return;
    redlines.policy = res?.policy ?? "";
    redlines.builtin_phrases = res?.builtin_phrases ?? [];
    redlines.custom_phrases = [...(res?.custom_phrases ?? [])];
    redlinesReady.value = true;
  } catch (err) {
    if (current()) pushToast(`加载人格红线失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    if (current()) redlinesLoading.value = false;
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
  if (!redlinesReady.value || redlinesSaving.value) return;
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

async function loadSection(force = false) {
  switch (innerSection.value) {
    case "reviews":
      if (force || (!reviewsLoading.value && !reviewsReady.value)) {
        if (force && boardOpen.value) boardVersion.value++;
        void batch.restore();
        await loadReviews();
      }
      break;
    case "traits":
      if (force || (!traitsLoading.value && !traitsReady.value)) await loadTraits();
      break;
    case "members":
      if (force || (!membersLoading.value && !membersLoaded.value)) await loadMembers();
      break;
    case "redlines":
      if (force || !redlinesReady.value) await loadRedlines();
      break;
    case "relations":
      if (force) await relationsRef.value?.refresh();
      break;
    case "feedback":
      if (force) await feedbackRef.value?.refresh();
      break;
  }
}

function refreshAll() {
  return loadSection(true);
}

watch(
  [() => props.umo, () => props.apiPrefix],
  ([, prefix], [, previousPrefix]) => {
    scopeController.abort();
    scopeController = new AbortController();
    closeTraitEditor();
    closeHistory();
    deletingTrait.value = false;
    rollingBackKey.value = "";
    traitSaving.value = false;
    traitFilters.member_id = "";
    traitMemberLabel.value = "";
    focusReview.value = 0;
    retryIds.value = [];
    batchReviewBusy.value = false;
    batch.reset();
    boardOpen.value = false;
    expandedReview.value = null;
    reviewsReady.value = reviewsLoading.value = false;
    reviewsError.value = "";
    reviews.value = [];
    selectedReviewIds.value = [];
    reviewsOffset.value = reviewsTotal.value = 0;
    traitsOffset.value = 0;
    invalidateTraits();
    membersOffset.value = 0;
    invalidateMembers();
    if (prefix !== previousPrefix) {
      beginRedlines();
      redlinesReady.value = redlinesLoading.value = false;
    }
    void loadSection();
  },
  { flush: "sync" }
);

watch(innerSection, (next) => {
  if (position.value.tab === "memory" && position.value.sub === "learning") remember({ section: next });
  void loadSection();
});

onMounted(() => { void loadSection(); });

defineExpose({ refresh: refreshAll });
</script>

<template>
  <div class="stack">
    <div class="row-between">
      <div class="chip-bar">
        <button class="chip" :class="{ active: innerSection === 'reviews' }" @click="innerSection = 'reviews'">
          <AppIcon name="shield" :size="13" />
          <span>审核与冲突<template v-if="reviewsReady">（{{ reviewsTotal }}）</template></span>
        </button>
        <button class="chip" :class="{ active: innerSection === 'traits' }" @click="innerSection = 'traits'">
          <AppIcon name="sparkles" :size="13" />
          <span>学习特质与版本<template v-if="traitsReady">（{{ traitsTotal }}）</template></span>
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
      <button v-if="innerSection === 'traits'" class="btn btn-sm btn-primary" :disabled="!traitsReady || traitBusy" @click="openCreateTrait">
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

      <template v-if="groupSelected">
        <div class="row">
          <button class="btn btn-sm" type="button" :aria-expanded="boardOpen" @click="boardOpen = !boardOpen">
            {{ boardOpen ? "收起审核工作台" : "打开学习审核工作台" }}
          </button>
          <span v-if="!boardOpen" class="muted">每日精选、相似候选与过期归档</span>
        </div>
        <ReviewWorkbench v-if="boardOpen" :key="boardVersion" :umo="umo" :api-prefix="apiPrefix" @inspect="inspectReview" @changed="inspectReview(0)" />
      </template>
      <p v-else class="muted">选择群后可查看每日精选、相似候选和过期归档。</p>
      <div v-if="batchResult || batchFailures.length || auditWarning" class="card-subtle stack"
           :role="batchFailures.length || auditWarning ? 'alert' : 'status'" style="gap: 8px">
        <strong v-if="batchResult" style="overflow-wrap: anywhere">{{ batchResult }}</strong>
        <span v-if="auditWarning" class="muted">{{ auditWarning }}</span>
        <div v-if="batchFailures.length" class="row-between">
          <span class="badge badge-danger">失败记录 {{ batchFailures.length }} 条</span>
          <button class="btn btn-sm" :disabled="batchReviewBusy" @click="recheckFailures">
            仅复核失败项{{ batchFailures.length > 100 ? '（最近 100 条）' : '' }}
          </button>
        </div>
        <ul v-if="batchFailures.length" style="margin: 0; padding-left: 20px; max-height: 220px; overflow: auto">
          <li v-for="f in failurePage" :key="f.review_id" style="overflow-wrap: anywhere">
            <strong>#{{ f.review_id }}</strong> · <span class="mono">{{ f.umo }}</span> · {{ f.error }}
          </li>
        </ul>
        <div v-if="batchFailures.length > FAILURE_PAGE_SIZE" class="row">
          <button type="button" class="btn btn-sm" :disabled="!failureOffset" @click="failureOffset -= FAILURE_PAGE_SIZE">上一页失败项</button>
          <span>{{ failureOffset + 1 }}–{{ failureOffset + failurePage.length }} / {{ batchFailures.length }}</span>
          <button type="button" class="btn btn-sm" :disabled="failureOffset + FAILURE_PAGE_SIZE >= batchFailures.length"
            @click="failureOffset += FAILURE_PAGE_SIZE">下一页失败项</button>
        </div>
      </div>
      <button v-if="retryIds.length" class="btn btn-sm" @click="resetFocus">
        仅显示失败记录中仍待审核的条目 · 返回队列
      </button>
      <button v-if="focusReview" class="btn btn-sm" @click="inspectReview(0)">正在单独查看 #{{ focusReview }} · 返回队列</button>
      <div v-if="pendingReviews.length" class="row-between card-subtle" style="padding: 8px 12px">
        <label class="row" style="font-size: 12.5px; cursor: pointer">
          <input
            type="checkbox"
            :checked="pendingReviews.length > 0 && pendingReviews.every((r) => selectedReviewIds.includes(r.id))"
            style="width: 15px; height: 15px; accent-color: var(--ds-accent)"
            :disabled="batchReviewBusy"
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

      <div v-if="reviewsLoading" class="empty-state" role="status">正在加载审核队列…</div>
      <div v-else-if="reviewsError" class="empty-state" role="alert">
        加载审核队列失败，{{ reviewsError }}
        <button class="btn btn-sm" @click="loadReviews()">重试</button>
      </div>
      <div v-else-if="reviews.length" class="stack" style="gap: 12px">
        <article v-for="r in reviews" :key="r.id" class="card-subtle stack review-card" style="gap: 10px">
          <div class="row-between">
            <div class="row" style="flex-wrap: wrap">
              <input
                v-if="canBatch(r)"
                type="checkbox"
                :checked="selectedReviewIds.includes(r.id)"
                style="width: 15px; height: 15px; accent-color: var(--ds-accent); cursor: pointer"
                :disabled="batchReviewBusy"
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

          <div v-if="r.old_memory_content || (r.before && Object.keys(r.before).length) || (r.payload && Object.keys(r.payload).length) || r.evidence_ids?.length" class="row">
            <button type="button" class="btn btn-sm" :aria-expanded="expandedReview === r.id"
              @click="expandedReview = expandedReview === r.id ? null : r.id">
              {{ expandedReview === r.id ? "收起详情" : "查看变更与证据" }}
            </button>
            <span v-if="r.evidence_ids?.length" class="muted">{{ r.evidence_ids.length }} 条证据</span>
          </div>
          <div v-if="expandedReview === r.id" class="diff-box">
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

          <div v-if="expandedReview === r.id && r.evidence_ids?.length" class="mono muted review-sources">
            溯源证据 #{{ r.evidence_ids.join('、#') }}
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
          <button class="btn btn-sm" :disabled="reviewsOffset <= 0 || reviewsLoading || batchReviewBusy" @click="pageReviews(-1)">上一页</button>
          <button class="btn btn-sm" :disabled="reviewsOffset + PAGE_SIZE >= reviewsTotal || reviewsLoading || batchReviewBusy" @click="pageReviews(1)">下一页</button>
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

      <div v-if="traitsLoading" class="empty-state" role="status">正在加载学习特质…</div>
      <div v-else-if="!traitsReady" class="empty-state" role="alert">
        加载学习特质失败
        <button class="btn btn-sm" @click="loadTraits()">重试</button>
      </div>
      <div v-else-if="traits.length" class="grid-2">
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
              <button class="btn btn-sm" :disabled="traitBusy || !currentTrait(t)" @click="openTraitRevisions(t)">
                <AppIcon name="clock" :size="12" /> 版本历史
              </button>
              <button class="btn btn-sm" :disabled="traitBusy || !currentTrait(t)" @click="openEditTrait(t)">编辑</button>
              <button class="btn btn-sm btn-danger" title="删除特质" :disabled="traitBusy || !currentTrait(t)" @click="deleteTrait(t)">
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
          <button class="btn btn-sm" :disabled="traitsOffset <= 0 || traitsLoading" @click="pageTraits(-1)">上一页</button>
          <button class="btn btn-sm" :disabled="traitsOffset + PAGE_SIZE >= traitsTotal || traitsLoading" @click="pageTraits(1)">下一页</button>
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

      <div v-if="membersLoading" class="empty-state" role="status">正在加载成员画像…</div>
      <div v-else-if="!membersLoaded" class="empty-state" role="alert">
        加载成员画像失败
        <button class="btn btn-sm" @click="loadMembers()">重试</button>
      </div>
      <div v-else-if="members.length" class="grid-2">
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
          <button class="btn btn-sm" :disabled="membersOffset <= 0 || membersLoading" @click="pageMembers(-1)">上一页</button>
          <button class="btn btn-sm" :disabled="membersOffset + PAGE_SIZE >= membersTotal || membersLoading" @click="pageMembers(1)">下一页</button>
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
    <div v-else-if="redlinesLoading" class="empty-state" role="status">正在加载人格红线…</div>
    <div v-else-if="!redlinesReady" class="empty-state" role="alert">
      加载人格红线失败
      <button class="btn btn-sm" @click="loadRedlines()">重试</button>
    </div>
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
      @close="closeTraitEditor"
    >
      <div class="stack" style="gap: 12px">
        <p v-if="editingTrait" class="mono">{{ editingTrait.umo }} · {{ editingTrait.trait_key }} · v{{ editingTrait.revision }}</p>
        <div v-if="editingTraitId == null" class="grid-2">
          <div class="field">
            <label class="field-label">所属会话 (UMO)</label>
            <input v-model="traitForm.umo" :readonly="!!umo" list="trait-umo-list" type="text" class="input mono" />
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
        <button class="btn" @click="closeTraitEditor">取消</button>
        <button class="btn btn-primary" :disabled="!traitsReady || traitBusy || !!(editingTrait && !currentTrait(editingTrait))" @click="saveTrait">
          {{ traitSaving ? "保存中..." : "保存特质" }}
        </button>
      </template>
    </BaseModal>

    <!-- Trait Revision History & Diff Drawer -->
    <BaseDrawer
      :open="revDrawerOpen"
      :title="`特质版本历史：${revDrawerTrait?.trait_key || ''}`"
      :subtitle="revDrawerTrait ? `${revDrawerTrait.umo} · 当前版本 v${revDrawerTrait.revision} · 分类 ${CATEGORY_LABELS[revDrawerTrait.category] || revDrawerTrait.category}` : ''"
      width="580px"
      @close="closeHistory"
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
              :disabled="traitBusy || !currentTrait(revDrawerTrait)"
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

<style scoped>
.review-card {
  content-visibility: auto;
  contain-intrinsic-block-size: auto 150px;
  overflow-wrap: anywhere;
}
.review-card pre, .review-sources { max-height: 320px; overflow: auto; }
.review-card .diff-pane:only-child { grid-column: 1 / -1; }
@media (max-width: 680px) {
  .review-card .diff-box { grid-template-columns: minmax(0, 1fr); }
}
</style>
