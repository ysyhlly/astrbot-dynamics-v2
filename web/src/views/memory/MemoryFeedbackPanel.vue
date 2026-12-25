<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from "vue";
import { apiGet, apiPost, resolveClampedPageOffset } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import { downloadTextFile, logAudit } from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import BaseModal from "@/components/BaseModal.vue";
import BaseDrawer from "@/components/BaseDrawer.vue";
import FeedbackRetries from "./FeedbackRetries.vue";
import FeedbackHealth from "./FeedbackHealth.vue";
import FeedbackReview from "./FeedbackReview.vue";
const reviewedOnly = ref(true);
const split = ref("all");

export interface FeedbackStats {
  total?: number;
  pending?: number;
  evaluated?: number;
  eligible_evaluated?: number;
  timing_miss?: number;
  failed?: number;
  positive?: number;
  neutral?: number;
  negative?: number;
  cold_room?: number;
  human_verified?: number;
  with_emoji?: number;
  late_quotes?: number;
  positive_rate?: number;
  cold_room_rate?: number;
  lessons_active?: number;
  lessons_group?: number;
  lessons_global?: number;
  rl_dpo_ready?: number;
  rl_kto_ready?: number;
  rl_sft_ready?: number;
  rl_decision_ready?: number;
}

export interface ReactionEntry {
  sender_id?: string;
  sender_name?: string;
  role?: string;
  text?: string;
  dt?: number;
  dt_s?: number;
  dt_seconds?: number;
  offset_s?: number;
  timestamp?: number;
  is_reply?: boolean;
  is_reply_to_bot?: boolean;
  reply_to_bot?: boolean;
  is_mention?: boolean;
  mentions_bot?: boolean;
  mention_bot?: boolean;
  is_target_member?: boolean;
  same_sender?: boolean;
}

export interface EmojiReaction {
  emoji_id: string;
  emoji_name: string;
  polarity: "positive" | "sarcastic_neg" | "negative" | "neutral" | string;
  reactor_id: string;
  reactor_name?: string;
  is_trusted?: boolean;
  timestamp?: number;
}

export interface EmojiReactionGroup {
  key: string;
  emoji_id: string;
  emoji_name: string;
  polarity: string;
  count: number;
  hasTrusted: boolean;
  reactors: Array<{ id: string; name: string; is_trusted: boolean; timestamp?: number }>;
}

export interface UtteranceFeedback {
  redacted?: boolean;
  rating_conflict?: boolean;
  effective_signal?: string;
  id: number;
  umo: string;
  group_id?: string;
  persona_id?: string;
  is_private?: boolean;
  bot_evidence_id?: number;
  bot_msg_id?: string;
  trigger_msg_id?: string;
  target_member_id?: string;
  target_member_name?: string;
  context_summary?: string;
  trigger_text?: string;
  reply_text: string;
  draft_text?: string;
  sent_segments?: string[];
  vibe_mode?: string;
  is_direct?: boolean;
  is_ongoing?: boolean;
  replied_at?: number;
  window_status?: string;
  window_closed_at?: number;
  followup_count?: number;
  reaction_summary?: string;
  reaction_window?: ReactionEntry[];
  platform_msg_ids?: string[];
  emoji_reactions?: EmojiReaction[];
  emoji_reaction_bonus?: number;
  evidence_ids?: number[];
  verdict?: string;
  effective_verdict?: string;
  signal_type?: string;
  is_cold_room?: boolean;
  confidence?: number;
  reward?: number;
  reward_breakdown?: Record<string, unknown>;
  tags?: string[];
  diagnosis?: string;
  suggested_rewrite?: string;
  eval_model?: string;
  human_verdict?: string;
  human_rewrite?: string;
  human_note?: string;
  human_verified?: boolean;
  pinned?: boolean;
  status?: string;
  rl_excluded?: boolean;
  injected_case_ids?: number[];
  injected_lesson_ids?: number[];
  hit_count?: number;
  outcome_pos?: number;
  outcome_neu?: number;
  outcome_neg?: number;
  outcome_cold?: number;
  effectiveness_score?: number;
  last_injected_at?: number;
  provider_id?: string;
  model_name?: string;
  distilled?: boolean;
  created_at?: number;
  updated_at?: number;
}

export interface ExpressionLesson {
  redacted?: boolean;
  injectable?: boolean;
  restricted?: boolean;
  quarantined?: boolean;
  source_members?: number;
  span_hours?: number;
  id: number;
  scope_type: string;
  umo?: string;
  persona_id?: string;
  member_id?: string;
  lesson_key?: string;
  kind: string;
  situation: string;
  guidance: string;
  examples?: Array<Record<string, unknown> | string>;
  source_feedback_ids?: number[];
  confidence?: number;
  revision: number;
  status: string;
  hit_count?: number;
  outcome_pos?: number;
  outcome_neu?: number;
  outcome_neg?: number;
  outcome_cold?: number;
  effectiveness_score?: number;
  last_injected_at?: number;
  created_at?: number;
  updated_at?: number;
}

export interface LessonRevision {
  id?: number;
  lesson_id?: number;
  revision: number;
  situation?: string;
  guidance?: string;
  kind?: string;
  scope_type?: string;
  status?: string;
  snapshot?: Record<string, unknown>;
  value?: Record<string, unknown>;
  diff?: Record<string, { before: unknown; after: unknown }>;
  reason?: string;
  actor?: string;
  created_at?: number;
}

export interface ExportResult {
  format: string;
  count: number;
  filename: string;
  jsonl: string;
  stats?: {
    scanned?: number;
    exported?: number;
    skipped_by_reason?: Record<string, number>;
  };
}

type CaseFilterChip =
  | "all"
  | "positive"
  | "neutral"
  | "negative"
  | "cold_room"
  | "human_verified"
  | "has_emoji"
  | "pending";

type ExportFormat = "dpo" | "kto" | "sft" | "rl_trajectory" | "decision_timing";
const DEFAULT_EXPORT_LIMIT = 5000;

const props = defineProps<{
  apiPrefix: string;
  umo: string;
  availableUmos: string[];
}>();

const emit = defineEmits<{
  changed: [];
}>();

const PAGE_SIZE = 20;

const CASE_FILTER_CHIPS: Array<{ key: CaseFilterChip; label: string }> = [
  { key: "all", label: "全部" },
  { key: "positive", label: "正向" },
  { key: "neutral", label: "中性" },
  { key: "negative", label: "负向" },
  { key: "cold_room", label: "冷场" },
  { key: "human_verified", label: "人工核验" },
  { key: "has_emoji", label: "有表情反馈" },
  { key: "pending", label: "待评估" },
];

const LESSON_KIND_META: Record<string, { label: string; cls: string }> = {
  do: { label: "推荐做法 (do)", cls: "badge-accent" },
  avoid: { label: "避坑禁止 (avoid)", cls: "badge-danger" },
  rhythm: { label: "互动节奏 (rhythm)", cls: "badge-info" },
  tone: { label: "语气分寸 (tone)", cls: "badge-terracotta" },
};

const LESSON_STATUS_META: Record<string, { label: string; cls: string }> = {
  active: { label: "已启用", cls: "badge-accent" },
  pending_review: { label: "待审核", cls: "badge-warn" },
  disabled: { label: "已禁用", cls: "badge-danger" },
  rolled_back: { label: "已回滚", cls: "badge-warn" },
};

const EXPORT_FORMATS: Array<{ value: ExportFormat; title: string; desc: string }> = [
  { value: "dpo", title: "DPO 偏好对", desc: "prompt / chosen / rejected 对比样本，适合 DPO / SimPO 微调" },
  { value: "kto", title: "KTO 二元反馈", desc: "prompt / completion / label + reward，全量覆盖真实正负回复" },
  { value: "sft", title: "SFT 精调对话", desc: "标准 messages 格式，收录高分正向回复与人工改进示范" },
  { value: "decision_timing", title: "接话时机", desc: "收录应当沉默的案例，用于调整接话决策" },
  { value: "rl_trajectory", title: "RL 完整轨迹", desc: "无损上下文、反应窗口、Reward 细项，适合 GRPO / RM / 离线重标" },
];

const activeView = ref<"cases" | "lessons">("cases");
const stats = ref<FeedbackStats>({});
const statsLoading = ref(false);

// Cases state
const casesLoading = ref(false);
const caseChip = ref<CaseFilterChip>("all");
const caseSearch = ref("");
const cases = ref<UtteranceFeedback[]>([]);
const casesTotal = ref(0);
const casesOffset = ref(0);
const expandedCases = reactive<Record<number, boolean>>({});
const caseActionBusyId = ref<number | null>(null);

// Case override modal
const overrideModalOpen = ref(false);
const overrideSaving = ref(false);
const overrideTarget = ref<UtteranceFeedback | null>(null);
const overrideForm = reactive({
  human_verdict: "",
  human_rewrite: "",
  human_note: "",
  pinned: false,
  status: "active",
  rl_excluded: false,
});

// Lessons state
const lessonsLoading = ref(false);
const lessonFilters = reactive({
  scope_type: "all",
  status: "active",
  q: "",
});
const lessons = ref<ExpressionLesson[]>([]);
const lessonsTotal = ref(0);
const lessonsOffset = ref(0);
const lessonActionBusyId = ref<number | null>(null);

// Lesson edit modal
const lessonModalOpen = ref(false);
const lessonSaving = ref(false);
const editingLessonId = ref<number | null>(null);
const lessonForm = reactive({
  umo: "",
  kind: "do",
  scope_type: "group",
  status: "active",
  situation: "",
  guidance: "",
  reason: "admin_edit",
});

// Lesson revision history drawer
const revDrawerOpen = ref(false);
const revDrawerLesson = ref<ExpressionLesson | null>(null);
const revDrawerList = ref<LessonRevision[]>([]);
const revDrawerLoading = ref(false);
const rollingBackKey = ref("");

// Evaluate modal
const evalModalOpen = ref(false);
const evalRunning = ref(false);
const evalForm = reactive({
  force_all: false,
  limit: 10,
});

// Distill modal
const distillModalOpen = ref(false);
const distillRunning = ref(false);
const distillForm = reactive({
  umo: "",
  force: false,
});

// RL Export modal
const exportModalOpen = ref(false);
const exportRunning = ref(false);
const exportResult = ref<ExportResult | null>(null);
const exportForm = reactive<{
  format: ExportFormat;
  min_confidence: number;
  include_cold_room: boolean;
  human_verified_only: boolean;
  human_signal_only: boolean;
  allow_synthetic_rewrite: boolean;
  anonymize: boolean;
  dedup: boolean;
  limit: number;
}>({
  format: "dpo",
  min_confidence: 0.55,
  include_cold_room: true,
  human_verified_only: false,
  human_signal_only: false,
  allow_synthetic_rewrite: false,
  anonymize: true,
  dedup: true,
  limit: DEFAULT_EXPORT_LIMIT,
});

const skippedReasonEntries = computed(() => {
  const map = exportResult.value?.stats?.skipped_by_reason;
  if (!map || typeof map !== "object") return [];
  return Object.entries(map).filter(([, count]) => Number(count) > 0);
});

function defaultUmo(): string {
  return props.umo.trim() || props.availableUmos[0] || "";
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

function formatRate(val?: number | null): string {
  if (val == null || !Number.isFinite(Number(val))) return "—";
  const num = Number(val);
  const pct = num > 1 ? num : num * 100;
  return `${Math.max(0, Math.min(100, pct)).toFixed(1)}%`;
}

function scorePercentValue(val?: number | null): number {
  if (val == null || !Number.isFinite(Number(val))) return 50;
  const num = Number(val);
  const pct = num > 1 ? num : num * 100;
  return Math.max(0, Math.min(100, Math.round(pct)));
}

function formatReward(val?: number | null): string {
  if (val == null || !Number.isFinite(Number(val))) return "—";
  const num = Number(val);
  const sign = num > 0 ? "+" : "";
  return `${sign}${num.toFixed(2)}`;
}

function effectiveVerdict(c: UtteranceFeedback): string {
  return (c.human_verdict || c.effective_verdict || c.verdict || "").toLowerCase();
}

function verdictMeta(c: UtteranceFeedback): { label: string; cls: string } {
  const v = effectiveVerdict(c);
  if (v === "positive") return { label: "正向", cls: "badge-accent" };
  if (v === "neutral") return { label: "中性", cls: "badge-info" };
  if (v === "negative") return { label: "负向", cls: "badge-danger" };
  if (c.window_status === "failed") return { label: "评估失败", cls: "badge-danger" };
  if (c.window_status === "ready") return { label: "待批评估", cls: "badge-warn" };
  return { label: "待评估", cls: "badge-warn" };
}

function rewardClass(val?: number | null): string {
  if (val == null || !Number.isFinite(Number(val))) return "";
  const n = Number(val);
  if (n >= 0.2) return "badge-accent";
  if (n <= -0.2) return "badge-danger";
  return "badge-info";
}

function reactionDtLabel(entry: ReactionEntry, repliedAt?: number): string {
  const raw =
    entry.dt_s ??
    entry.dt_seconds ??
    entry.dt ??
    entry.offset_s ??
    (entry.timestamp && repliedAt ? entry.timestamp - repliedAt : undefined);
  if (raw == null || !Number.isFinite(Number(raw))) return "";
  return `+${Math.max(0, Math.round(Number(raw)))}s`;
}

function isReactionReply(entry: ReactionEntry): boolean {
  return Boolean(entry.is_reply || entry.is_reply_to_bot || entry.reply_to_bot);
}

function isReactionMention(entry: ReactionEntry): boolean {
  return Boolean(entry.is_mention || entry.mentions_bot || entry.mention_bot);
}

function isReactionTarget(entry: ReactionEntry, item: UtteranceFeedback): boolean {
  if (entry.is_target_member || entry.same_sender) return true;
  if (item.target_member_id && entry.sender_id && entry.sender_id === item.target_member_id) return true;
  return false;
}

function emojiPolarityMeta(polarity?: string): { label: string; cls: string; tooltip: string } {
  const p = (polarity || "").toLowerCase();
  if (p === "positive") return { label: "正向表情", cls: "badge-accent", tooltip: "正向真人表情反馈" };
  if (p === "sarcastic_neg") return { label: "玩梗/反讽偏负向", cls: "badge-warn", tooltip: "玩梗/反讽偏负向" };
  if (p === "negative") return { label: "负向表情", cls: "badge-danger", tooltip: "负向真人表情反馈" };
  return { label: "中性表情", cls: "", tooltip: "中性表情反馈" };
}

function aggregateEmojiReactions(reactions?: EmojiReaction[]): EmojiReactionGroup[] {
  if (!reactions?.length) return [];
  const map = new Map<string, EmojiReactionGroup>();
  for (const r of reactions) {
    const eid = String(r.emoji_id ?? "");
    const ename = String(r.emoji_name || eid || "表情");
    const pol = String(r.polarity || "neutral");
    const key = `${eid}::${ename}::${pol}`;
    let grp = map.get(key);
    if (!grp) {
      grp = {
        key,
        emoji_id: eid,
        emoji_name: ename,
        polarity: pol,
        count: 0,
        hasTrusted: false,
        reactors: [],
      };
      map.set(key, grp);
    }
    grp.count += 1;
    if (r.is_trusted) grp.hasTrusted = true;
    grp.reactors.push({
      id: String(r.reactor_id || ""),
      name: String(r.reactor_name || r.reactor_id || "群友"),
      is_trusted: Boolean(r.is_trusted),
      timestamp: r.timestamp,
    });
  }
  return Array.from(map.values());
}

function emojiGroupTooltip(grp: EmojiReactionGroup): string {
  const meta = emojiPolarityMeta(grp.polarity);
  const who = grp.reactors.map((r) => (r.is_trusted ? `${r.name}(可信)` : r.name)).join("、");
  return `${meta.tooltip}${who ? ` · ${who}` : ""}`;
}

function effectiveEmojiBonus(item: UtteranceFeedback): number {
  const direct = item.emoji_reaction_bonus;
  if (direct != null && Number.isFinite(Number(direct)) && Number(direct) !== 0) {
    return Number(direct);
  }
  const fromBreakdown = item.reward_breakdown?.emoji_reaction_bonus;
  if (fromBreakdown != null && Number.isFinite(Number(fromBreakdown))) {
    return Number(fromBreakdown);
  }
  return Number(direct ?? 0) || 0;
}

function formatEmojiBonus(val: number): string {
  const sign = val > 0 ? "+" : "";
  return `${sign}${val.toFixed(2)}`;
}

function effectivenessFillClass(score?: number | null): string {
  const pct = scorePercentValue(score);
  if (pct < 35) return "is-danger";
  if (pct < 60) return "is-terracotta";
  return "";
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

let statsRequest = 0;
let casesRequest = 0;
let lessonsRequest = 0;
let revisionRequest = 0;
async function loadStats() {
  const ticket = ++statsRequest;
  statsLoading.value = true;
  try {
    const res = await apiGet<FeedbackStats>(`${props.apiPrefix}/feedback/stats`, {
      umo: props.umo || undefined,
    });
    if (ticket === statsRequest) stats.value = res ?? {};
  } catch (err) {
    pushToast(`加载发言效果统计失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    if (ticket === statsRequest) statsLoading.value = false;
  }
}

async function loadCases(resetOffset = false, allowClampRetry = true) {
  const ticket = ++casesRequest;
  if (resetOffset) casesOffset.value = 0;
  casesLoading.value = true;
  try {
    const query: Record<string, string | number | boolean | undefined> = {
      umo: props.umo || undefined,
      q: caseSearch.value.trim() || undefined,
      limit: PAGE_SIZE,
      offset: casesOffset.value,
    };
    if (caseChip.value === "positive" || caseChip.value === "neutral" || caseChip.value === "negative") {
      query.verdict = caseChip.value;
    } else if (caseChip.value === "cold_room") {
      query.is_cold_room = true;
    } else if (caseChip.value === "human_verified") {
      query.human_verified = true;
    } else if (caseChip.value === "has_emoji") {
      query.has_emoji = true;
    } else if (caseChip.value === "pending") {
      query.window_status = "pending";
    }

    const res = await apiGet<{ items?: UtteranceFeedback[]; total?: number }>(
      `${props.apiPrefix}/feedback/cases`,
      query,
    );
    const items = res?.items ?? [];
    const total = res?.total ?? items.length;
    if (ticket !== casesRequest) return;
    cases.value = items;
    casesTotal.value = total;
    const clamped = resolveClampedPageOffset(casesOffset.value, items.length, total, PAGE_SIZE);
    if (clamped.nextOffset !== casesOffset.value) {
      casesOffset.value = clamped.nextOffset;
      if (clamped.shouldReload && allowClampRetry) {
        await loadCases(false, false);
      }
    }
  } catch (err) {
    pushToast(`加载发言效果案例失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    if (ticket === casesRequest) casesLoading.value = false;
  }
}

function selectCaseChip(chip: CaseFilterChip) {
  caseChip.value = chip;
  void loadCases(true);
}

function pageCases(delta: number) {
  const next = Math.max(0, casesOffset.value + delta * PAGE_SIZE);
  if (next >= casesTotal.value && delta > 0) return;
  casesOffset.value = next;
  void loadCases(false);
}

function openOverrideModal(item: UtteranceFeedback) {
  overrideTarget.value = item;
  overrideForm.human_verdict = item.human_verdict || "";
  overrideForm.human_rewrite = item.human_rewrite || "";
  overrideForm.human_note = item.human_note || "";
  overrideForm.pinned = Boolean(item.pinned);
  overrideForm.status = item.status || "active";
  overrideForm.rl_excluded = Boolean(item.rl_excluded);
  overrideModalOpen.value = true;
}

async function saveCaseOverride() {
  const target = overrideTarget.value;
  if (!target) return;
  overrideSaving.value = true;
  try {
    const res = await apiPost<{ item?: UtteranceFeedback }>(`${props.apiPrefix}/feedback/cases/override`, {
      feedback_id: target.id,
      human_verdict: overrideForm.human_verdict,
      human_rewrite: overrideForm.human_rewrite.trim(),
      human_note: overrideForm.human_note.trim(),
      pinned: overrideForm.pinned,
      status: overrideForm.status,
      rl_excluded: overrideForm.rl_excluded,
      actor: "admin",
    });
    void logAudit("memory", "feedback_case_override", {
      feedback_id: target.id,
      human_verdict: overrideForm.human_verdict,
      pinned: overrideForm.pinned,
      rl_excluded: overrideForm.rl_excluded,
    });
    if (res?.item) {
      const idx = cases.value.findIndex((c) => c.id === target.id);
      if (idx >= 0) cases.value[idx] = res.item;
    }
    overrideModalOpen.value = false;
    pushToast(`已保存案例 #${target.id} 的人工改判与示范`, "success");
    await Promise.all([loadStats(), loadCases(false)]);
    emit("changed");
  } catch (err) {
    pushToast(`保存人工改判失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    overrideSaving.value = false;
  }
}

async function quickPatchCase(
  item: UtteranceFeedback,
  patch: Partial<{ pinned: boolean; status: string; rl_excluded: boolean }>,
  successText: string,
) {
  caseActionBusyId.value = item.id;
  try {
    const res = await apiPost<{ item?: UtteranceFeedback }>(`${props.apiPrefix}/feedback/cases/override`, {
      feedback_id: item.id,
      ...patch,
      actor: "admin",
    });
    if (res?.item) {
      const idx = cases.value.findIndex((c) => c.id === item.id);
      if (idx >= 0) cases.value[idx] = res.item;
    }
    pushToast(successText, "success");
    await loadStats();
    emit("changed");
  } catch (err) {
    pushToast(`更新案例失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    caseActionBusyId.value = null;
  }
}

async function deleteCase(item: UtteranceFeedback) {
  const ok = await confirmAction({
    title: "删除发言效果案例",
    target: `#${item.id} · ${(item.reply_text || "").slice(0, 36)}`,
    message: "确定删除该发言效果记录吗？删除后将不再参与回复注入和 RL 数据集导出。",
    confirmLabel: "确认删除",
    danger: true,
  });
  if (!ok) return;
  caseActionBusyId.value = item.id;
  try {
    await apiPost(`${props.apiPrefix}/feedback/cases/delete`, { feedback_id: item.id });
    void logAudit("memory", "feedback_case_delete", { feedback_id: item.id });
    pushToast(`已删除案例 #${item.id}`, "success");
    await Promise.all([loadStats(), loadCases(false)]);
    emit("changed");
  } catch (err) {
    pushToast(`删除案例失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    caseActionBusyId.value = null;
  }
}

async function loadLessons(resetOffset = false, allowClampRetry = true) {
  const ticket = ++lessonsRequest;
  if (resetOffset) lessonsOffset.value = 0;
  lessonsLoading.value = true;
  try {
    const res = await apiGet<{ items?: ExpressionLesson[]; total?: number }>(
      `${props.apiPrefix}/feedback/lessons`,
      {
        umo: props.umo || undefined,
        scope_type: lessonFilters.scope_type,
        status: lessonFilters.status,
        q: lessonFilters.q.trim() || undefined,
        limit: PAGE_SIZE,
        offset: lessonsOffset.value,
      },
    );
    const items = res?.items ?? [];
    const total = res?.total ?? items.length;
    if (ticket !== lessonsRequest) return;
    lessons.value = items;
    lessonsTotal.value = total;
    const clamped = resolveClampedPageOffset(lessonsOffset.value, items.length, total, PAGE_SIZE);
    if (clamped.nextOffset !== lessonsOffset.value) {
      lessonsOffset.value = clamped.nextOffset;
      if (clamped.shouldReload && allowClampRetry) {
        await loadLessons(false, false);
      }
    }
  } catch (err) {
    pushToast(`加载表达策略失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    if (ticket === lessonsRequest) lessonsLoading.value = false;
  }
}

function pageLessons(delta: number) {
  const next = Math.max(0, lessonsOffset.value + delta * PAGE_SIZE);
  if (next >= lessonsTotal.value && delta > 0) return;
  lessonsOffset.value = next;
  void loadLessons(false);
}

function openEditLesson(lesson: ExpressionLesson) {
  editingLessonId.value = lesson.id;
  lessonForm.umo = (lesson.umo || "").trim();
  lessonForm.kind = lesson.kind || "do";
  lessonForm.scope_type = lesson.scope_type || "group";
  lessonForm.status = lesson.status || "active";
  lessonForm.situation = lesson.situation || "";
  lessonForm.guidance = lesson.guidance || "";
  lessonForm.reason = "admin_edit";
  lessonModalOpen.value = true;
}

async function saveLesson() {
  if (editingLessonId.value == null) return;
  if (!lessonForm.guidance.trim()) {
    pushToast("请填写策略指导内容", "error");
    return;
  }
  if (lessonForm.scope_type === "group" && !lessonForm.umo.trim()) {
    pushToast("该跨群策略未绑定原会话 UMO，无法降级为本群专属 (group)", "error");
    return;
  }
  lessonSaving.value = true;
  try {
    await apiPost<{ lesson?: ExpressionLesson }>(`${props.apiPrefix}/feedback/lessons/update`, {
      lesson_id: editingLessonId.value,
      kind: lessonForm.kind,
      scope_type: lessonForm.scope_type,
      status: lessonForm.status,
      situation: lessonForm.situation.trim(),
      guidance: lessonForm.guidance.trim(),
      reason: lessonForm.reason.trim() || "admin_edit",
      actor: "admin",
    });
    void logAudit("memory", "feedback_lesson_update", {
      lesson_id: editingLessonId.value,
      scope_type: lessonForm.scope_type,
      status: lessonForm.status,
    });
    lessonModalOpen.value = false;
    pushToast(`已更新表达策略 #${editingLessonId.value} 并记录新版本`, "success");
    await Promise.all([loadStats(), loadLessons(false)]);
    emit("changed");
  } catch (err) {
    pushToast(`保存表达策略失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    lessonSaving.value = false;
  }
}

async function toggleLessonStatus(lesson: ExpressionLesson) {
  const nextStatus = lesson.status === "active" ? "disabled" : "active";
  lessonActionBusyId.value = lesson.id;
  try {
    await apiPost(`${props.apiPrefix}/feedback/lessons/update`, {
      lesson_id: lesson.id,
      status: nextStatus,
      reason: nextStatus === "active" ? "admin_enable" : "admin_disable",
      actor: "admin",
    });
    pushToast(`策略 #${lesson.id} 已${nextStatus === "active" ? "启用" : "禁用"}`, "success");
    await Promise.all([loadStats(), loadLessons(false)]);
    emit("changed");
  } catch (err) {
    pushToast(`切换策略状态失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    lessonActionBusyId.value = null;
  }
}

async function openLessonRevisions(lesson: ExpressionLesson) {
  const ticket = ++revisionRequest;
  revDrawerLesson.value = lesson;
  revDrawerList.value = [];
  revDrawerOpen.value = true;
  revDrawerLoading.value = true;
  try {
    const res = await apiGet<{ lesson?: ExpressionLesson; revisions?: LessonRevision[] }>(
      `${props.apiPrefix}/feedback/lessons/revisions`,
      { lesson_id: lesson.id },
    );
    if (ticket !== revisionRequest) return;
    if (res?.lesson) revDrawerLesson.value = res.lesson;
    revDrawerList.value = res?.revisions ?? [];
  } catch (err) {
    pushToast(`加载策略版本历史失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    revDrawerLoading.value = false;
  }
}

async function rollbackLessonTo(lessonId: number, targetRevision?: number) {
  const targetText =
    targetRevision != null ? `策略 #${lessonId} → v${targetRevision}` : `策略 #${lessonId} → 上一版本`;
  const ok = await confirmAction({
    title: "确认回滚表达策略",
    target: targetText,
    message: "回滚会立即恢复该版本的策略内容并生成新修订记录，确定继续吗？",
    confirmLabel: "确认回滚",
    danger: true,
  });
  if (!ok) return;
  const key = `${lessonId}:${targetRevision ?? "prev"}`;
  if (rollingBackKey.value) return;
  rollingBackKey.value = key;
  try {
    const res = await apiPost<{ lesson?: ExpressionLesson; revisions?: LessonRevision[] }>(
      `${props.apiPrefix}/feedback/lessons/rollback`,
      {
        lesson_id: lessonId,
        target_revision: targetRevision,
        actor: "admin",
      },
    );
    void logAudit("memory", "feedback_lesson_rollback", {
      lesson_id: lessonId,
      target_revision: targetRevision ?? "prev",
    });
    if (res?.lesson && revDrawerLesson.value?.id === lessonId) {
      revDrawerLesson.value = res.lesson;
    }
    if (res?.revisions) revDrawerList.value = res.revisions;
    pushToast(targetRevision != null ? `已回滚至版本 v${targetRevision}` : "已回滚至上一版本", "success");
    await Promise.all([loadStats(), loadLessons(false)]);
    emit("changed");
  } catch (err) {
    pushToast(`策略回滚失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    rollingBackKey.value = "";
  }
}

async function deleteLesson(lesson: ExpressionLesson) {
  const ok = await confirmAction({
    title: "删除表达策略",
    target: `#${lesson.id} · ${(lesson.situation || lesson.guidance).slice(0, 36)}`,
    message: "确定删除该表达策略及其全部版本历史吗？此操作不可撤销。",
    confirmLabel: "确认删除",
    danger: true,
  });
  if (!ok) return;
  lessonActionBusyId.value = lesson.id;
  try {
    await apiPost(`${props.apiPrefix}/feedback/lessons/delete`, { lesson_id: lesson.id });
    void logAudit("memory", "feedback_lesson_delete", { lesson_id: lesson.id });
    pushToast(`已删除表达策略 #${lesson.id}`, "success");
    await Promise.all([loadStats(), loadLessons(false)]);
    emit("changed");
  } catch (err) {
    pushToast(`删除策略失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    lessonActionBusyId.value = null;
  }
}

function openEvalModal() {
  evalForm.force_all = false;
  evalForm.limit = 10;
  evalModalOpen.value = true;
}

async function runEvaluate() {
  evalRunning.value = true;
  try {
    const res = await apiPost<{ evaluated?: number; failed?: number; skipped?: number }>(
      `${props.apiPrefix}/feedback/evaluate`,
      {
        umo: props.umo || undefined,
        force_all: evalForm.force_all,
        limit: Math.max(1, Math.min(100, Math.round(Number(evalForm.limit) || 10))),
      },
    );
    evalModalOpen.value = false;
    const evaluated = res?.evaluated ?? 0;
    const failed = res?.failed ?? 0;
    const skipped = res?.skipped ?? 0;
    pushToast(
      `评估完成：成功 ${evaluated} 条${failed ? `，失败 ${failed} 条` : ""}${skipped ? `，跳过 ${skipped} 条` : ""}`,
      failed > 0 && evaluated === 0 ? "error" : "success",
    );
    await refreshAll(false);
    emit("changed");
  } catch (err) {
    pushToast(`执行效果评估失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    evalRunning.value = false;
  }
}

function openDistillModal() {
  distillForm.umo = defaultUmo();
  distillForm.force = false;
  distillModalOpen.value = true;
}

async function runDistill() {
  const targetUmo = distillForm.umo.trim();
  if (!targetUmo) {
    pushToast("请先选择或输入需要提炼策略的目标会话 UMO", "error");
    return;
  }
  distillRunning.value = true;
  try {
    const res = await apiPost<{
      distilled_cases?: number;
      group_lessons?: number;
      global_lessons?: number;
      queued_reviews?: number;
      skipped_reason?: string;
    }>(`${props.apiPrefix}/feedback/distill`, {
      umo: targetUmo,
      force: distillForm.force,
    });
    distillModalOpen.value = false;
    if (res?.skipped_reason) {
      pushToast(`未执行提炼：${res.skipped_reason}`, "info");
    } else {
      pushToast(
        `策略提炼完成：分析 ${res?.distilled_cases ?? 0} 条案例，本群 ${res?.group_lessons ?? 0} 条 / 跨群 ${res?.global_lessons ?? 0} 条` +
          (res?.queued_reviews ? `（入审 ${res.queued_reviews} 条）` : ""),
        "success",
      );
    }
    await refreshAll(false);
    emit("changed");
  } catch (err) {
    pushToast(`提炼表达策略失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    distillRunning.value = false;
  }
}

function openExportModal() {
  exportResult.value = null;
  exportModalOpen.value = true;
}

function triggerExportDownload(res: ExportResult) {
  const filename = res.filename || `dynamics_${res.format || exportForm.format}.jsonl`;
  downloadTextFile(filename, res.jsonl || "", "application/x-ndjson;charset=utf-8");
}

async function runExport() {
  exportRunning.value = true;
  try {
    const res = await apiPost<ExportResult>(`${props.apiPrefix}/feedback/export`, {
      format: exportForm.format,
      umo: props.umo || undefined,
      min_confidence: Number(exportForm.min_confidence),
      include_cold_room: exportForm.include_cold_room,
      human_verified_only: exportForm.human_verified_only,
      human_signal_only: exportForm.human_signal_only,
      reviewed_only: reviewedOnly.value, split: split.value,
      allow_synthetic_rewrite: !reviewedOnly.value && exportForm.allow_synthetic_rewrite,
      anonymize: exportForm.anonymize,
      dedup: exportForm.dedup,
      limit: Math.max(1, Math.round(Number(exportForm.limit) || DEFAULT_EXPORT_LIMIT)),
    });
    exportResult.value = res;
    void logAudit("memory", "feedback_rl_export", {
      format: res.format,
      count: res.count,
      anonymize: exportForm.anonymize,
      human_signal_only: exportForm.human_signal_only,
    });
    if (res.count > 0 && res.jsonl) {
      triggerExportDownload(res);
      pushToast(`已导出 ${res.count} 条 ${res.format.toUpperCase()} 训练样本`, "success");
    } else {
      pushToast("当前筛选条件下没有可导出的样本，请适当放宽置信度或过滤条件", "info");
    }
  } catch (err) {
    pushToast(`导出 RL 数据集失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    exportRunning.value = false;
  }
}

const retryRefresh = ref(0);
async function refreshAll(resetOffset = false) {
  retryRefresh.value++;
  await Promise.all([loadStats(), loadCases(resetOffset), loadLessons(resetOffset)]);
}

watch(
  () => props.umo,
  () => {
    revisionRequest++;
    revDrawerOpen.value = overrideModalOpen.value = lessonModalOpen.value = false;
    revDrawerLesson.value = overrideTarget.value = editingLessonId.value = null;
    revDrawerList.value = [];
    cases.value = [];
    lessons.value = [];
    stats.value = {};
    void refreshAll(true);
  },
  { flush: "sync" },
);

onMounted(() => {
  void refreshAll(true);
});

defineExpose({ refresh: () => refreshAll(false) });
</script>

<template>
  <div class="stack">
    <FeedbackHealth v-if="umo" :umo="umo" :api-prefix="apiPrefix" :refresh="retryRefresh" @changed="refreshAll(false)" />
    <FeedbackRetries v-if="umo" :umo="umo" :api-prefix="apiPrefix" :refresh="retryRefresh" />
    <!-- Top Header & Actions -->
    <section class="card stack" style="gap: 14px">
      <div class="card-header" style="margin-bottom: 0; flex-wrap: wrap">
        <div>
          <h3 class="card-title">发言效果反馈与 RL 训练素材</h3>
          <p class="card-desc">
            查看发言后的群聊反应、冷场归因和表达策略，按审核结果导出回复与接话时机样本。
          </p>
        </div>
        <div class="row" style="flex-wrap: wrap">
          <button class="btn btn-sm" :disabled="statsLoading || evalRunning" @click="openEvalModal">
            <AppIcon name="zap" :size="13" />
            <span>立即评估</span>
          </button>
          <button class="btn btn-sm" :disabled="statsLoading || distillRunning" @click="openDistillModal">
            <AppIcon name="sparkles" :size="13" />
            <span>提炼策略</span>
          </button>
          <button class="btn btn-sm btn-primary" @click="openExportModal">
            <AppIcon name="download" :size="13" />
            <span>导出 RL 数据集</span>
          </button>
          <button class="btn btn-sm btn-ghost" :disabled="statsLoading" title="刷新数据" @click="refreshAll(false)">
            <AppIcon name="refresh" :size="13" />
          </button>
        </div>
      </div>

      <!-- 5-Column Hairline KPI Strip -->
      <div class="kpi-strip cols-5">
        <div class="kpi-cell">
          <div class="kpi-cell-label">
            <span :title="`基于 ${stats.eligible_evaluated ?? 0} 条有效评价，含 ${stats.timing_miss ?? 0} 条误插话`">好评率</span>
            <AppIcon name="check-circle" :size="13" />
          </div>
          <div class="kpi-cell-value" style="color: var(--ds-accent)">
            {{ formatRate(stats.positive_rate) }}
          </div>
          <div class="kpi-cell-sub">
            正向 {{ stats.positive ?? 0 }} · 中性 {{ stats.neutral ?? 0 }} · 负向 {{ stats.negative ?? 0 }}
          </div>
        </div>

        <div class="kpi-cell">
          <div class="kpi-cell-label">
            <span>冷场率</span>
            <AppIcon name="alert" :size="13" />
          </div>
          <div class="kpi-cell-value" :style="{ color: (stats.cold_room ?? 0) > 0 ? 'var(--ds-warning)' : undefined }">
            {{ formatRate(stats.cold_room_rate) }}
          </div>
          <div class="kpi-cell-sub">
            冷场 {{ stats.cold_room ?? 0 }} · 人工核验 {{ stats.human_verified ?? 0 }}
            <span title="未纳入原评分的可见精确引用，仅计互动"> · 窗口外引用 {{ stats.late_quotes ?? 0 }}</span>
          </div>
        </div>

        <div class="kpi-cell">
          <div class="kpi-cell-label">
            <span>待评估</span>
            <AppIcon name="clock" :size="13" />
          </div>
          <div class="kpi-cell-value">{{ stats.pending ?? 0 }}</div>
          <div
            class="kpi-cell-sub"
            :title="`已评估 ${stats.evaluated ?? 0} / 共 ${stats.total ?? 0} · 含表情反馈 ${stats.with_emoji ?? 0} 条`"
          >
            已评估 {{ stats.evaluated ?? 0 }} / 共 {{ stats.total ?? 0 }} · 含表情反馈 {{ stats.with_emoji ?? 0 }} 条<template v-if="stats.failed"> · 失败 {{ stats.failed }}</template>
          </div>
        </div>

        <div class="kpi-cell">
          <div class="kpi-cell-label">
            <span>已保存且启用的策略</span>
            <AppIcon name="sparkles" :size="13" />
          </div>
          <div class="kpi-cell-value">{{ stats.lessons_active ?? 0 }}</div>
          <div class="kpi-cell-sub">
            本群 {{ stats.lessons_group ?? 0 }} · 跨群 {{ stats.lessons_global ?? 0 }}
          </div>
        </div>

        <div class="kpi-cell">
          <div class="kpi-cell-label">
            <span :title="`仅人工审核的群聊样本，按默认配置脱敏去重，最多扫描 ${DEFAULT_EXPORT_LIMIT} 条`">默认可导出素材</span>
            <AppIcon name="box" :size="13" />
          </div>
          <div class="kpi-cell-sub mono" style="white-space: normal">
            DPO {{ stats.rl_dpo_ready ?? 0 }} · KTO {{ stats.rl_kto_ready ?? 0 }}
          </div>
          <div class="kpi-cell-sub mono" style="white-space: normal">
            SFT {{ stats.rl_sft_ready ?? 0 }} · 决策 {{ stats.rl_decision_ready ?? 0 }}
          </div>
        </div>
      </div>

      <FeedbackReview :key="props.umo" :prefix="props.apiPrefix" :umo="props.umo" @saved="loadStats(); loadCases()" />
      <!-- Sub-view Switcher -->
      <div class="row-between" style="flex-wrap: wrap">
        <div class="subtabs" role="tablist" aria-label="发言效果子视图">
          <button
            type="button"
            class="subtab"
            :class="{ active: activeView === 'cases' }"
            @click="activeView = 'cases'"
          >
            <AppIcon name="message" :size="13" />
            <span>发言效果案例</span>
            <span class="subtab-count">{{ casesTotal }}</span>
          </button>
          <button
            type="button"
            class="subtab"
            :class="{ active: activeView === 'lessons' }"
            @click="activeView = 'lessons'"
          >
            <AppIcon name="book" :size="13" />
            <span>表达策略与避坑</span>
            <span class="subtab-count">{{ lessonsTotal }}</span>
          </button>
        </div>
        <span v-if="umo" class="badge mono muted">当前会话：{{ umo }}</span>
        <span v-else class="badge muted">范围：全部会话</span>
      </div>

      <!-- ==================== 1. Utterance Feedback Cases ==================== -->
      <template v-if="activeView === 'cases'">
        <div class="row-between" style="flex-wrap: wrap; gap: 10px">
          <div class="chip-bar">
            <button
              v-for="chip in CASE_FILTER_CHIPS"
              :key="chip.key"
              type="button"
              class="chip"
              :class="{ active: caseChip === chip.key }"
              @click="selectCaseChip(chip.key)"
            >
              <span>{{ chip.label }}</span>
              <span v-if="chip.key === 'has_emoji' && (stats.with_emoji ?? 0) > 0" class="mono muted" style="font-size: 11px">
                {{ stats.with_emoji }}
              </span>
            </button>
          </div>
          <form class="row" style="gap: 6px" @submit.prevent="loadCases(true)">
            <input
              v-model="caseSearch"
              type="text"
              class="input"
              style="width: 240px"
              placeholder="搜索原话、触发语、诊断或改写..."
            />
            <button type="submit" class="btn btn-sm" :disabled="casesLoading">
              <AppIcon name="search" :size="12" />
              <span>搜索</span>
            </button>
          </form>
        </div>

        <div v-if="cases.length" class="stack" style="gap: 12px">
          <article
            v-for="c in cases"
            :key="c.id"
            class="card-subtle stack fb-case-card"
            :class="{ 'is-disabled': c.status === 'disabled', 'is-pinned': c.pinned }"
            style="gap: 10px"
          >
            <!-- Card Top Row -->
            <div class="row-between" style="align-items: flex-start; gap: 8px">
              <div class="row" style="flex-wrap: wrap; gap: 6px">
                <span class="badge mono">#{{ c.id }}</span>
                <span class="badge" :class="verdictMeta(c).cls">{{ verdictMeta(c).label }}</span>
                <span v-if="c.is_cold_room" class="badge badge-warn">
                  <AppIcon name="alert" :size="11" /> 冷场
                </span>
                <span v-if="c.human_verified" class="badge badge-accent">
                  <AppIcon name="check" :size="11" /> 人工核验
                </span>
                <span v-if="c.pinned" class="badge badge-terracotta">
                  <AppIcon name="star" :size="11" /> 置顶标杆
                </span>
                <span v-if="c.status === 'disabled'" class="badge badge-danger">已禁用注入</span>
                <span v-if="c.rl_excluded" class="badge badge-warn">已排除 RL</span>
                <span v-if="c.reward != null" class="badge mono" :class="rewardClass(c.reward)">
                  Reward {{ formatReward(c.reward) }}
                </span>
                <span v-if="c.confidence != null" class="badge mono">
                  置信 {{ formatRate(c.confidence) }}
                </span>
                <span v-if="c.redacted" class="badge badge-warn">来源受限，正文已隐藏</span>
                <span v-if="c.rating_conflict" class="badge badge-danger">判词冲突，等待人工评级 · 不参与学习或导出</span>
                <span v-if="c.rating_conflict" class="badge mono">{{ c.reward_breakdown?.original_verdict || c.verdict }} / {{ c.reward_breakdown?.original_signal || c.signal_type }}</span>
                <span v-else-if="c.effective_signal || c.signal_type" class="badge mono muted">{{ c.effective_signal || c.signal_type }}</span>
                <span
                  v-for="grp in aggregateEmojiReactions(c.emoji_reactions)"
                  :key="grp.key"
                  class="badge fb-emoji-pill"
                  :class="emojiPolarityMeta(grp.polarity).cls"
                  :title="emojiGroupTooltip(grp)"
                >
                  <span>{{ grp.emoji_name }} ×{{ grp.count }}</span>
                  <AppIcon v-if="grp.hasTrusted" name="shield" :size="11" />
                </span>
                <span
                  v-if="effectiveEmojiBonus(c) !== 0"
                  class="badge mono"
                  :class="effectiveEmojiBonus(c) > 0 ? 'badge-accent' : 'badge-danger'"
                  title="真人表情反馈对 Reward 的叠加修正值"
                >
                  表情加权 {{ formatEmojiBonus(effectiveEmojiBonus(c)) }}
                </span>
              </div>
              <div class="row" style="gap: 6px; flex-shrink: 0">
                <span class="muted mono" style="font-size: 11px">
                  {{ formatTs(c.replied_at || c.created_at) }}
                </span>
                <button
                  type="button"
                  class="btn btn-sm btn-ghost"
                  @click="expandedCases[c.id] = !expandedCases[c.id]"
                >
                  <AppIcon :name="expandedCases[c.id] ? 'eye-off' : 'eye'" :size="12" />
                  <span>{{ expandedCases[c.id] ? "收起详情" : "展开详情" }}</span>
                </button>
              </div>
            </div>

            <template v-if="!c.redacted">
            <!-- Compact Preview (Always Visible) -->
            <div class="fb-preview-block">
              <div v-if="c.trigger_text || c.target_member_name || c.target_member_id" class="fb-trigger-line muted">
                <span class="badge" style="font-size: 10.5px">
                  {{ c.is_private ? "私聊" : "触发" }} · {{ c.target_member_name || c.target_member_id || "群聊上下文" }}
                </span>
                <span class="fb-truncate">{{ c.trigger_text || c.context_summary || "—" }}</span>
              </div>
              <div class="fb-reply-line">
                <span class="badge badge-accent" style="font-size: 10.5px; flex-shrink: 0">Bot 原话</span>
                <span class="fb-reply-text">{{ c.reply_text }}</span>
              </div>
              <div v-if="!expandedCases[c.id] && (c.diagnosis || c.human_rewrite || c.suggested_rewrite)" class="row" style="gap: 8px; font-size: 12px">
                <span v-if="c.diagnosis" class="muted fb-truncate">诊断：{{ c.diagnosis }}</span>
                <span v-if="c.human_rewrite" class="badge badge-accent">含人工示范</span>
                <span v-else-if="c.suggested_rewrite" class="badge badge-info">含改进建议</span>
              </div>
            </div>

            <!-- Expanded Causal Chain -->
            <div v-if="expandedCases[c.id]" class="fb-detail-grid stack" style="gap: 10px">
              <!-- Context & Trigger -->
              <div v-if="c.context_summary || c.trigger_text" class="fb-pane">
                <div class="row-between" style="margin-bottom: 4px">
                  <span class="field-label">前文语境与触发输入</span>
                  <div class="row" style="gap: 5px">
                    <span v-if="c.vibe_mode" class="badge mono">{{ c.vibe_mode }}</span>
                    <span v-if="c.is_direct" class="badge badge-info">定向回复</span>
                    <span v-if="c.is_ongoing" class="badge">连续对话</span>
                    <span v-if="c.persona_id" class="badge mono muted">人设 {{ c.persona_id }}</span>
                  </div>
                </div>
                <div v-if="c.context_summary" class="muted" style="font-size: 12px; white-space: pre-wrap; margin-bottom: 4px">
                  {{ c.context_summary }}
                </div>
                <div v-if="c.trigger_text" style="font-size: 12.5px; white-space: pre-wrap">
                  <strong>{{ c.target_member_name || c.target_member_id || "触发消息" }}：</strong>{{ c.trigger_text }}
                </div>
              </div>

              <!-- Reaction Window -->
              <div class="fb-pane">
                <div class="row-between" style="margin-bottom: 6px">
                  <span class="field-label">
                    后续反应窗口（{{ c.reaction_window?.length ?? c.followup_count ?? 0 }} 条后续消息）
                  </span>
                  <div class="row" style="gap: 5px">
                    <span v-if="c.is_cold_room" class="badge badge-warn">冷场 / 未接话</span>
                    <span v-else-if="c.window_status === 'pending'" class="badge badge-warn">观察窗口进行中</span>
                    <span v-else class="badge badge-info">窗口状态：{{ c.window_status || "evaluated" }}</span>
                  </div>
                </div>

                <div v-if="c.reaction_window?.length" class="stack" style="gap: 6px">
                  <div v-for="(rx, idx) in c.reaction_window" :key="idx" class="fb-reaction-row">
                    <div class="row" style="gap: 5px; flex-wrap: wrap">
                      <span v-if="reactionDtLabel(rx, c.replied_at)" class="badge mono badge-info">
                        {{ reactionDtLabel(rx, c.replied_at) }}
                      </span>
                      <strong style="font-size: 12px">{{ rx.sender_name || rx.sender_id || rx.role || "群友" }}</strong>
                      <span v-if="isReactionReply(rx)" class="badge badge-accent">引用回复</span>
                      <span v-if="isReactionMention(rx)" class="badge badge-terracotta">@Bot</span>
                      <span v-if="isReactionTarget(rx, c)" class="badge">原对象</span>
                    </div>
                    <div style="font-size: 12.5px; margin-top: 3px; white-space: pre-wrap; word-break: break-word">
                      {{ rx.text || "—" }}
                    </div>
                  </div>
                </div>
                <div v-else class="muted" style="font-size: 12.5px">
                  <template v-if="c.is_cold_room">
                    观察窗口内未收到有效接话或被群友直接略过（已标记冷场）。
                  </template>
                  <template v-else-if="c.reaction_summary">
                    {{ c.reaction_summary }}
                  </template>
                  <template v-else>
                    暂无后续反应记录。
                  </template>
                </div>
              </div>

              <!-- Emoji Reactions Breakdown -->
              <div
                v-if="c.emoji_reactions?.length || effectiveEmojiBonus(c) !== 0"
                class="fb-pane stack"
                style="gap: 8px"
              >
                <div class="row-between">
                  <span class="field-label">
                    真人贴表情反馈（{{ c.emoji_reactions?.length ?? 0 }} 次）
                  </span>
                  <span
                    v-if="effectiveEmojiBonus(c) !== 0"
                    class="badge mono"
                    :class="effectiveEmojiBonus(c) > 0 ? 'badge-accent' : 'badge-danger'"
                  >
                    表情加权 {{ formatEmojiBonus(effectiveEmojiBonus(c)) }}
                  </span>
                </div>
                <div v-if="c.emoji_reactions?.length" class="stack" style="gap: 6px">
                  <div
                    v-for="grp in aggregateEmojiReactions(c.emoji_reactions)"
                    :key="grp.key"
                    class="fb-reaction-row"
                  >
                    <div class="row-between" style="gap: 6px; flex-wrap: wrap">
                      <div class="row" style="gap: 5px; flex-wrap: wrap">
                        <span
                          class="badge"
                          :class="emojiPolarityMeta(grp.polarity).cls"
                          :title="emojiPolarityMeta(grp.polarity).tooltip"
                        >
                          {{ grp.emoji_name }} ×{{ grp.count }}
                        </span>
                        <span class="badge" :class="emojiPolarityMeta(grp.polarity).cls">
                          {{ emojiPolarityMeta(grp.polarity).label }}
                        </span>
                        <span v-if="grp.hasTrusted" class="badge badge-terracotta">
                          <AppIcon name="shield" :size="11" /> 含可信成员
                        </span>
                      </div>
                      <span class="mono muted" style="font-size: 11px">ID {{ grp.emoji_id }}</span>
                    </div>
                    <div class="row" style="gap: 6px; margin-top: 5px; flex-wrap: wrap">
                      <span
                        v-for="(reactor, rIdx) in grp.reactors"
                        :key="`${grp.key}-${reactor.id}-${rIdx}`"
                        class="badge"
                        :class="reactor.is_trusted ? 'badge-terracotta' : ''"
                      >
                        <AppIcon v-if="reactor.is_trusted" name="star" :size="10" />
                        <span>{{ reactor.name }}</span>
                        <span v-if="reactor.is_trusted" style="font-size: 10px">可信</span>
                        <span v-if="reactor.timestamp" class="mono muted" style="font-size: 10.5px">
                          {{ formatTs(reactor.timestamp) }}
                        </span>
                      </span>
                    </div>
                  </div>
                </div>
              </div>

              <!-- Diagnosis & Rewrites -->
              <div class="fb-pane stack" style="gap: 8px">
                <div class="row-between">
                  <span class="field-label">评估诊断与改进示范</span>
                  <div class="row" style="gap: 5px; flex-wrap: wrap">
                    <span v-if="c.verdict && c.human_verdict && c.verdict !== c.human_verdict" class="badge muted">
                      原 AI 判定：{{ c.verdict }}
                    </span>
                    <span v-if="c.eval_model" class="badge mono muted">评估模型 {{ c.eval_model }}</span>
                    <span v-if="c.model_name" class="badge mono muted">生成模型 {{ c.model_name }}</span>
                  </div>
                </div>

                <div v-if="c.tags?.length" class="row" style="gap: 5px">
                  <span v-for="tag in c.tags" :key="tag" class="badge">{{ tag }}</span>
                </div>

                <div v-if="c.diagnosis" style="font-size: 12.5px; line-height: 1.55">
                  <strong>归因诊断：</strong>{{ c.diagnosis }}
                </div>

                <div v-if="c.suggested_rewrite || c.human_rewrite" class="diff-box">
                  <div v-if="c.suggested_rewrite" class="diff-pane">
                    <div class="field-label" style="margin-bottom: 4px">模型建议示范 (suggested_rewrite)</div>
                    <div style="font-family: var(--ds-font); font-size: 12.5px">{{ c.suggested_rewrite }}</div>
                  </div>
                  <div v-if="c.human_rewrite" class="diff-pane is-after">
                    <div class="field-label" style="margin-bottom: 4px">人工黄金示范 (human_rewrite · RL 优先)</div>
                    <div style="font-family: var(--ds-font); font-size: 12.5px">{{ c.human_rewrite }}</div>
                  </div>
                </div>

                <div v-if="c.human_note" class="muted" style="font-size: 12px">
                  人工备注：{{ c.human_note }}
                </div>

                <!-- Closed-loop injection stats for this case -->
                <div
                  v-if="(c.hit_count ?? 0) > 0 || c.injected_case_ids?.length || c.injected_lesson_ids?.length"
                  class="row"
                  style="gap: 6px; padding-top: 6px; border-top: 1px dashed var(--ds-border)"
                >
                  <span v-if="(c.hit_count ?? 0) > 0" class="badge badge-info">
                    被召回注入 {{ c.hit_count }} 次 · 效果分 {{ formatRate(c.effectiveness_score) }}
                    (正 {{ c.outcome_pos ?? 0 }} / 负 {{ c.outcome_neg ?? 0 }} / 冷 {{ c.outcome_cold ?? 0 }})
                  </span>
                  <span v-if="c.injected_case_ids?.length" class="badge mono muted">
                    本轮参考案例 #{{ c.injected_case_ids.join(", #") }}
                  </span>
                  <span v-if="c.injected_lesson_ids?.length" class="badge mono muted">
                    本轮参考策略 #{{ c.injected_lesson_ids.join(", #") }}
                  </span>
                </div>
              </div>
            </div>

            <!-- Inline Actions Footer -->
            <div class="row-between" style="padding-top: 6px; border-top: 1px solid var(--ds-border)">
              <span class="muted mono" style="font-size: 11px">{{ c.umo }}</span>
              <div class="row" style="gap: 6px; flex-wrap: wrap">
                <button
                  type="button"
                  class="btn btn-sm btn-primary"
                  :disabled="caseActionBusyId === c.id"
                  @click="openOverrideModal(c)"
                >
                  <AppIcon name="wand" :size="12" />
                  <span>改判 / 编辑示范</span>
                </button>
                <button
                  type="button"
                  class="btn btn-sm"
                  :disabled="caseActionBusyId === c.id"
                  @click="quickPatchCase(c, { pinned: !c.pinned }, c.pinned ? `已取消置顶 #${c.id}` : `已置顶标杆案例 #${c.id}`)"
                >
                  <AppIcon name="star" :size="12" />
                  <span>{{ c.pinned ? "取消置顶" : "置顶" }}</span>
                </button>
                <button
                  type="button"
                  class="btn btn-sm"
                  :disabled="caseActionBusyId === c.id"
                  @click="
                    quickPatchCase(
                      c,
                      { status: c.status === 'disabled' ? 'active' : 'disabled' },
                      c.status === 'disabled' ? `已启用案例 #${c.id} 注入` : `已禁用案例 #${c.id} 注入`,
                    )
                  "
                >
                  <span>{{ c.status === "disabled" ? "启用注入" : "禁用注入" }}</span>
                </button>
                <button
                  type="button"
                  class="btn btn-sm"
                  :disabled="caseActionBusyId === c.id"
                  @click="
                    quickPatchCase(
                      c,
                      { rl_excluded: !c.rl_excluded },
                      c.rl_excluded ? `已重新纳入 RL 导出 #${c.id}` : `已从 RL 导出排除 #${c.id}`,
                    )
                  "
                >
                  <span>{{ c.rl_excluded ? "纳入 RL" : "排除 RL" }}</span>
                </button>
                <button
                  type="button"
                  class="btn btn-sm btn-danger"
                  title="删除案例"
                  :disabled="caseActionBusyId === c.id"
                  @click="deleteCase(c)"
                >
                  <AppIcon name="trash" :size="12" />
                </button>
              </div>
            </div>
            </template>
          </article>
        </div>

        <div v-else class="empty-state">
          <AppIcon name="message" :size="24" />
          <span>{{ casesLoading ? "正在加载发言效果案例..." : "当前筛选条件下暂无发言效果案例。" }}</span>
        </div>

        <div
          v-if="casesTotal > PAGE_SIZE || casesOffset > 0"
          class="row-between"
          style="padding-top: 8px; border-top: 1px solid var(--ds-border)"
        >
          <span class="muted" style="font-size: 12px">
            第 {{ Math.floor(casesOffset / PAGE_SIZE) + 1 }} / {{ Math.max(1, Math.ceil(casesTotal / PAGE_SIZE)) }} 页 · 共 {{ casesTotal }} 条案例
          </span>
          <div class="row">
            <button type="button" class="btn btn-sm" :disabled="casesOffset <= 0 || casesLoading" @click="pageCases(-1)">
              上一页
            </button>
            <button
              type="button"
              class="btn btn-sm"
              :disabled="casesOffset + PAGE_SIZE >= casesTotal || casesLoading"
              @click="pageCases(1)"
            >
              下一页
            </button>
          </div>
        </div>
      </template>

      <!-- ==================== 2. Expression Lessons & Pitfalls ==================== -->
      <template v-else>
        <div class="row-between" style="flex-wrap: wrap; gap: 10px">
          <div class="chip-bar">
            <button
              type="button"
              class="chip"
              :class="{ active: lessonFilters.scope_type === 'all' }"
              @click="lessonFilters.scope_type = 'all'; loadLessons(true)"
            >
              全部作用域
            </button>
            <button
              type="button"
              class="chip"
              :class="{ active: lessonFilters.scope_type === 'group' }"
              @click="lessonFilters.scope_type = 'group'; loadLessons(true)"
            >
              <AppIcon name="users" :size="12" />
              <span>本群专属</span>
            </button>
            <button
              type="button"
              class="chip"
              :class="{ active: lessonFilters.scope_type === 'persona_global' }"
              @click="lessonFilters.scope_type = 'persona_global'; loadLessons(true)"
            >
              <AppIcon name="globe" :size="12" />
              <span>跨群通用</span>
            </button>
          </div>

          <form class="row" style="gap: 6px; flex-wrap: wrap" @submit.prevent="loadLessons(true)">
            <select
              v-model="lessonFilters.status"
              class="select"
              style="width: 125px"
              @change="loadLessons(true)"
            >
              <option value="active">已启用</option>
              <option value="pending_review">待审核</option>
              <option value="disabled">已禁用</option>
              <option value="all">全部状态</option>
            </select>
            <input
              v-model="lessonFilters.q"
              type="text"
              class="input"
              style="width: 220px"
              placeholder="搜索适用场景或策略内容..."
            />
            <button type="submit" class="btn btn-sm" :disabled="lessonsLoading">
              <AppIcon name="search" :size="12" />
              <span>搜索</span>
            </button>
          </form>
        </div>

        <div v-if="lessons.length" class="grid-2">
          <article
            v-for="l in lessons"
            :key="l.id"
            class="card-subtle stack fb-lesson-card"
            :class="{ 'is-disabled': l.status === 'disabled' }"
            style="gap: 10px"
          >
            <div class="row-between" style="align-items: flex-start; gap: 8px">
              <div class="row" style="flex-wrap: wrap; gap: 5px">
                <span class="badge mono">#{{ l.id }}</span>
                <span
                  class="badge"
                  :class="l.scope_type === 'persona_global' ? 'badge-info' : 'badge-accent'"
                >
                  <AppIcon :name="l.scope_type === 'persona_global' ? 'globe' : 'users'" :size="11" />
                  <span>{{ l.scope_type === "persona_global" ? "跨群通用" : "本群专属" }}</span>
                </span>
                <span class="badge" :class="LESSON_KIND_META[l.kind]?.cls || ''">
                  {{ LESSON_KIND_META[l.kind]?.label || l.kind }}
                </span>
                <span class="badge mono">v{{ l.revision }}</span>
                <span class="badge" :class="l.injectable ? 'badge-accent' : 'badge-warn'">
                  {{ l.injectable ? l.restricted ? "仅限适用成员" : "允许注入" : l.quarantined ? "已隔离" : "禁止注入" }}
                </span>
              </div>
              <span class="badge" :class="LESSON_STATUS_META[l.status]?.cls || ''">
                {{ LESSON_STATUS_META[l.status]?.label || l.status }}
              </span>
            </div>

            <p v-if="l.redacted" class="muted">来源受限，正文和历史已隐藏。可在来源检查中查看原因。</p>
            <template v-else>
            <span v-if="l.source_members != null" class="muted">来源 {{ l.source_members }} 人 · 时间跨度 {{ l.span_hours }} 小时</span>
            <div class="stack" style="gap: 6px">
              <div>
                <div class="field-label" style="font-size: 11.5px; color: var(--ds-muted)">适用场景</div>
                <div style="font-size: 13px; font-weight: 600">{{ l.situation || "通用互动场景" }}</div>
              </div>
              <div class="fb-guidance-box">
                {{ l.guidance }}
              </div>
            </div>

            <!-- Closed-Loop Effectiveness Metrics -->
            <div class="stack" style="gap: 5px">
              <div class="row-between" style="font-size: 12px">
                <span class="muted">
                  闭环效果分
                  <strong class="mono" style="color: var(--ds-text)">{{ formatRate(l.effectiveness_score) }}</strong>
                </span>
                <span class="mono muted" style="font-size: 11.5px">
                  命中 {{ l.hit_count ?? 0 }} · 正向 {{ l.outcome_pos ?? 0 }} · 冷场 {{ l.outcome_cold ?? 0 }} · 负向 {{ l.outcome_neg ?? 0 }}
                </span>
              </div>
              <div class="progress-track">
                <div
                  class="progress-fill"
                  :class="effectivenessFillClass(l.effectiveness_score)"
                  :style="{ width: `${scorePercentValue(l.effectiveness_score)}%` }"
                />
              </div>
            </div>

            <div class="row-between" style="padding-top: 6px; border-top: 1px solid var(--ds-border)">
              <span class="muted mono" style="font-size: 11px">
                {{ l.scope_type === "persona_global" ? `人设 ${l.persona_id || "default"}` : l.umo || "—" }}
                <template v-if="l.updated_at"> · {{ formatTs(l.updated_at) }}</template>
              </span>
              <div class="row" style="gap: 5px">
                <button type="button" class="btn btn-sm" @click="openLessonRevisions(l)">
                  <AppIcon name="history" :size="12" />
                  <span>版本</span>
                </button>
                <button type="button" class="btn btn-sm" @click="openEditLesson(l)">编辑</button>
                <button
                  type="button"
                  class="btn btn-sm"
                  :disabled="lessonActionBusyId === l.id"
                  @click="toggleLessonStatus(l)"
                >
                  {{ l.status === "active" ? "禁用" : "启用" }}
                </button>
                <button
                  type="button"
                  class="btn btn-sm btn-danger"
                  title="删除策略"
                  :disabled="lessonActionBusyId === l.id"
                  @click="deleteLesson(l)"
                >
                  <AppIcon name="trash" :size="12" />
                </button>
              </div>
            </div>
            </template>
          </article>
        </div>

        <div v-else class="empty-state">
          <AppIcon name="book" :size="24" />
          <span>{{ lessonsLoading ? "正在加载表达策略..." : "当前筛选条件下暂无表达策略，可累积案例后点击上方「提炼策略」。" }}</span>
        </div>

        <div
          v-if="lessonsTotal > PAGE_SIZE || lessonsOffset > 0"
          class="row-between"
          style="padding-top: 8px; border-top: 1px solid var(--ds-border)"
        >
          <span class="muted" style="font-size: 12px">
            第 {{ Math.floor(lessonsOffset / PAGE_SIZE) + 1 }} / {{ Math.max(1, Math.ceil(lessonsTotal / PAGE_SIZE)) }} 页 · 共 {{ lessonsTotal }} 条策略
          </span>
          <div class="row">
            <button
              type="button"
              class="btn btn-sm"
              :disabled="lessonsOffset <= 0 || lessonsLoading"
              @click="pageLessons(-1)"
            >
              上一页
            </button>
            <button
              type="button"
              class="btn btn-sm"
              :disabled="lessonsOffset + PAGE_SIZE >= lessonsTotal || lessonsLoading"
              @click="pageLessons(1)"
            >
              下一页
            </button>
          </div>
        </div>
      </template>
    </section>

    <!-- ==================== Case Override / Demonstration Modal ==================== -->
    <BaseModal
      :open="overrideModalOpen"
      :title="`人工改判与示范标注 #${overrideTarget?.id ?? ''}`"
      subtitle="人工评级会结束观察并将置信度设为 100%。只填示范时，待评案例仍会完成自动评估。"
      width="640px"
      @close="overrideModalOpen = false"
    >
      <div v-if="overrideTarget" class="stack" style="gap: 12px">
        <div class="card-subtle stack" style="gap: 6px; padding: 10px 12px">
          <div class="field-label">Bot 原话</div>
          <div style="font-size: 13px; white-space: pre-wrap">{{ overrideTarget.reply_text }}</div>
          <div v-if="overrideTarget.diagnosis" class="muted" style="font-size: 12px">
            AI 诊断：{{ overrideTarget.diagnosis }}
          </div>
        </div>

        <div class="field">
          <label class="field-label">人工裁定评级 (human_verdict)</label>
          <div class="chip-bar">
            <button
              type="button"
              class="chip"
              :class="{ active: overrideForm.human_verdict === 'positive' }"
              @click="overrideForm.human_verdict = 'positive'"
            >
              正向好评 (positive)
            </button>
            <button
              type="button"
              class="chip"
              :class="{ active: overrideForm.human_verdict === 'neutral' }"
              @click="overrideForm.human_verdict = 'neutral'"
            >
              中性自然 (neutral)
            </button>
            <button
              type="button"
              class="chip"
              :class="{ active: overrideForm.human_verdict === 'negative' }"
              @click="overrideForm.human_verdict = 'negative'"
            >
              负向差评 (negative)
            </button>
            <button
              type="button"
              class="chip"
              :class="{ active: overrideForm.human_verdict === '' }"
              @click="overrideForm.human_verdict = ''"
            >
              {{ overrideTarget.human_verdict ? "恢复自动判定" : "保持自动判定" }}
            </button>
          </div>
        </div>

        <div class="field">
          <div class="row-between" style="gap: 8px">
            <label class="field-label">人工改进示范 (human_rewrite)</label>
            <button
              v-if="overrideTarget.suggested_rewrite"
              type="button"
              class="btn btn-sm btn-ghost"
              @click="overrideForm.human_rewrite = overrideTarget.suggested_rewrite || ''"
            >
              <AppIcon name="wand" :size="12" />
              <span>引用 AI 建议</span>
            </button>
          </div>
          <textarea
            v-model="overrideForm.human_rewrite"
            class="textarea"
            rows="4"
            placeholder="写下在这个语境下更自然、符合人设的理想回复（导出 DPO 时将作为 chosen，导出 SFT 时优先收录）..."
          />
          <div v-if="overrideTarget.suggested_rewrite" class="muted" style="font-size: 11.5px; line-height: 1.45">
            AI 建议参考：{{ overrideTarget.suggested_rewrite }}
          </div>
        </div>

        <div class="field">
          <label class="field-label">人工备注 (human_note)</label>
          <input
            v-model="overrideForm.human_note"
            type="text"
            class="input"
            placeholder="记录改判原因或踩坑点（可选）"
          />
        </div>

        <div class="grid-2">
          <div class="field">
            <label class="field-label">回复召回注入状态</label>
            <select v-model="overrideForm.status" class="select">
              <option value="active">启用注入 (active)</option>
              <option value="disabled">禁用注入 (disabled)</option>
            </select>
          </div>
          <div class="stack" style="gap: 6px; justify-content: flex-end">
            <label class="checkbox-row">
              <input v-model="overrideForm.pinned" type="checkbox" style="accent-color: var(--ds-accent)" />
              <span>置顶为标杆案例（优先召回）</span>
            </label>
            <label class="checkbox-row">
              <input v-model="overrideForm.rl_excluded" type="checkbox" style="accent-color: var(--ds-accent)" />
              <span>从 RL 训练数据导出中排除</span>
            </label>
          </div>
        </div>
      </div>
      <template #footer>
        <button type="button" class="btn" @click="overrideModalOpen = false">取消</button>
        <button type="button" class="btn btn-primary" :disabled="overrideSaving" @click="saveCaseOverride">
          {{ overrideSaving ? "保存中..." : "保存改判" }}
        </button>
      </template>
    </BaseModal>

    <!-- ==================== Lesson Edit Modal ==================== -->
    <BaseModal
      :open="lessonModalOpen"
      :title="`编辑表达策略 #${editingLessonId ?? ''}`"
      subtitle="保存后会通过人格红线校验（跨群策略额外校验脱敏）并生成新修订版本。"
      width="600px"
      @close="lessonModalOpen = false"
    >
      <div class="stack" style="gap: 12px">
        <div class="grid-3">
          <div class="field">
            <label class="field-label">策略类别 (kind)</label>
            <select v-model="lessonForm.kind" class="select">
              <option value="do">推荐做法 (do)</option>
              <option value="avoid">避坑禁止 (avoid)</option>
              <option value="rhythm">互动节奏 (rhythm)</option>
              <option value="tone">语气分寸 (tone)</option>
            </select>
          </div>
          <div class="field">
            <label class="field-label">作用域 (scope_type)</label>
            <select v-model="lessonForm.scope_type" class="select">
              <option value="group" :disabled="!lessonForm.umo.trim()">本群专属 (group)</option>
              <option value="persona_global">跨群通用 (persona_global)</option>
            </select>
            <div v-if="!lessonForm.umo.trim()" class="field-hint">
              未绑定原会话 UMO 的跨群策略不可降级为本群专属。
            </div>
          </div>
          <div class="field">
            <label class="field-label">状态 (status)</label>
            <select v-model="lessonForm.status" class="select">
              <option value="active">已启用 (active)</option>
              <option value="pending_review">待审核 (pending_review)</option>
              <option value="disabled">已禁用 (disabled)</option>
            </select>
          </div>
        </div>

        <div class="field">
          <label class="field-label">适用场景 (situation)</label>
          <input
            v-model="lessonForm.situation"
            type="text"
            class="input"
            placeholder="例如：群友吐槽游戏抽卡歪了、话题自然收尾时..."
          />
        </div>

        <div class="field">
          <label class="field-label">指导内容 (guidance)</label>
          <textarea
            v-model="lessonForm.guidance"
            class="textarea"
            rows="4"
            placeholder="简洁明确地描述应该如何拿捏分寸或避免什么表达习惯..."
          />
        </div>

        <div class="field">
          <label class="field-label">变更说明 (reason)</label>
          <input v-model="lessonForm.reason" type="text" class="input" placeholder="admin_edit" />
        </div>
      </div>
      <template #footer>
        <button type="button" class="btn" @click="lessonModalOpen = false">取消</button>
        <button type="button" class="btn btn-primary" :disabled="lessonSaving" @click="saveLesson">
          {{ lessonSaving ? "保存中..." : "保存策略" }}
        </button>
      </template>
    </BaseModal>

    <!-- ==================== Lesson Revision History Drawer ==================== -->
    <BaseDrawer
      :open="revDrawerOpen"
      :title="`表达策略版本历史 #${revDrawerLesson?.id ?? ''}`"
      :subtitle="
        revDrawerLesson
          ? `当前版本 v${revDrawerLesson.revision} · ${revDrawerLesson.scope_type === 'persona_global' ? '跨群通用' : '本群专属'}`
          : ''
      "
      width="560px"
      @close="revDrawerOpen = false"
    >
      <div v-if="revDrawerLoading" class="stack">
        <div v-for="n in 3" :key="n" class="skeleton" style="height: 88px" />
      </div>
      <div v-else-if="revDrawerList.length" class="stack" style="gap: 12px">
        <article
          v-for="(rev, idx) in revDrawerList"
          :key="rev.id ?? `${rev.revision}-${idx}`"
          class="card-subtle stack"
          style="gap: 8px"
        >
          <div class="row-between">
            <div class="row" style="gap: 6px">
              <span class="badge badge-accent mono">v{{ rev.revision }}</span>
              <span v-if="rev.actor" class="badge">{{ rev.actor }}</span>
              <span v-if="rev.status" class="badge">{{ LESSON_STATUS_META[rev.status]?.label || rev.status }}</span>
              <span class="muted" style="font-size: 11.5px">{{ formatTs(rev.created_at) }}</span>
            </div>
            <button
              v-if="revDrawerLesson && rev.revision !== revDrawerLesson.revision"
              type="button"
              class="btn btn-sm"
              :disabled="Boolean(rollingBackKey)"
              @click="rollbackLessonTo(revDrawerLesson.id, rev.revision)"
            >
              <AppIcon name="undo" :size="12" />
              <span>{{ rollingBackKey === `${revDrawerLesson.id}:${rev.revision}` ? "回滚中..." : "回滚到此版本" }}</span>
            </button>
          </div>

          <div v-if="rev.reason" class="muted" style="font-size: 12px">说明：{{ rev.reason }}</div>

          <div v-if="rev.diff && Object.keys(rev.diff).length" class="stack" style="gap: 6px">
            <div v-for="(change, field) in rev.diff" :key="field" class="diff-pane">
              <div class="field-label mono" style="margin-bottom: 4px">字段：{{ field }}</div>
              <div class="mono" style="font-size: 12px; color: var(--ds-danger)">- {{ summarizeJson(change.before) }}</div>
              <div class="mono" style="font-size: 12px; color: var(--ds-accent)">+ {{ summarizeJson(change.after) }}</div>
            </div>
          </div>
          <div v-else-if="rev.situation || rev.guidance" class="fb-guidance-box">
            <div v-if="rev.situation" class="muted" style="font-size: 11.5px; margin-bottom: 4px">
              场景：{{ rev.situation }}
            </div>
            <div>{{ rev.guidance || "—" }}</div>
          </div>
          <pre
            v-else-if="rev.snapshot || rev.value"
            class="mono muted"
            style="margin: 0; font-size: 12px; white-space: pre-wrap; background: var(--ds-surface); padding: 8px; border-radius: var(--ds-radius-xs)"
          >{{ summarizeJson(rev.snapshot || rev.value) }}</pre>
        </article>
      </div>
      <div v-else class="empty-state">暂无历史版本快照。</div>
    </BaseDrawer>

    <!-- ==================== Trigger Evaluate Modal ==================== -->
    <BaseModal
      :open="evalModalOpen"
      title="立即评估待处理发言"
      subtitle="调用后台评估模型对已完成观察窗口的 Bot 发言进行批量归因评分与闭环回写。"
      width="480px"
      @close="evalModalOpen = false"
    >
      <div class="stack" style="gap: 12px">
        <div class="alert alert-info">
          <AppIcon name="zap" :size="15" />
          <div>
            作用范围：<strong>{{ umo || "全部会话" }}</strong>（当前待评估 {{ stats.pending ?? 0 }} 条）。
          </div>
        </div>

        <div class="field">
          <label class="field-label">单次最大评估条数 (limit)</label>
          <input v-model.number="evalForm.limit" type="number" min="1" max="100" step="1" class="input mono" />
        </div>

        <label class="switch-row">
          <div>
            <div class="field-label">强制评估全部待评发言 (force_all)</div>
            <div class="field-hint">跳过默认 60s~300s 观察窗口等待，立即拉取当前已有后续反应执行评估（适合手动测试验证）。</div>
          </div>
          <span class="switch-control">
            <input v-model="evalForm.force_all" type="checkbox" />
            <span class="switch-track"><span class="switch-thumb" /></span>
          </span>
        </label>
      </div>
      <template #footer>
        <button type="button" class="btn" @click="evalModalOpen = false">取消</button>
        <button type="button" class="btn btn-primary" :disabled="evalRunning" @click="runEvaluate">
          {{ evalRunning ? "评估中..." : "开始评估" }}
        </button>
      </template>
    </BaseModal>

    <!-- ==================== Trigger Distill Modal ==================== -->
    <BaseModal
      :open="distillModalOpen"
      title="提炼表达策略与避坑规则"
      subtitle="从已评估的发言正反案例中归纳本群专属策略与跨群脱敏通用策略。"
      width="500px"
      @close="distillModalOpen = false"
    >
      <div class="stack" style="gap: 12px">
        <div class="field">
          <label class="field-label">目标会话 (UMO)</label>
          <input
            v-model="distillForm.umo"
            list="feedback-distill-umo-list"
            type="text"
            class="input mono"
            placeholder="请选择或输入目标会话 UMO"
          />
          <datalist id="feedback-distill-umo-list">
            <option v-for="u in availableUmos" :key="u" :value="u" />
          </datalist>
        </div>

        <label class="switch-row">
          <div>
            <div class="field-label">强制立即提炼 (force)</div>
            <div class="field-hint">即使未提炼案例数尚未达到默认阈值，也强制触发一次策略提炼。</div>
          </div>
          <span class="switch-control">
            <input v-model="distillForm.force" type="checkbox" />
            <span class="switch-track"><span class="switch-thumb" /></span>
          </span>
        </label>
      </div>
      <template #footer>
        <button type="button" class="btn" @click="distillModalOpen = false">取消</button>
        <button type="button" class="btn btn-primary" :disabled="distillRunning" @click="runDistill">
          {{ distillRunning ? "提炼中..." : "开始提炼" }}
        </button>
      </template>
    </BaseModal>

    <!-- ==================== RL Dataset Export Modal ==================== -->
    <BaseModal
      :open="exportModalOpen"
      title="导出 RL 训练数据集 (JSONL)"
      subtitle="一键按标准格式导出可直接用于 LLaMA-Factory / TRL / GRPO 训练的脱敏样本。"
      width="660px"
      @close="exportModalOpen = false"
    >
      <div class="stack" style="gap: 14px">
        <!-- Export format -->
        <div class="field">
          <label class="field-label">导出格式 (format)</label>
          <div class="grid-2" style="gap: 10px">
            <button
              v-for="fmt in EXPORT_FORMATS"
              :key="fmt.value"
              type="button"
              class="seg-card"
              :class="{ active: exportForm.format === fmt.value }"
              @click="exportForm.format = fmt.value"
            >
              <div class="row-between" style="width: 100%">
                <strong style="font-size: 13px">{{ fmt.title }}</strong>
                <span class="badge mono">{{ fmt.value }}</span>
              </div>
              <span class="field-hint" style="line-height: 1.4">{{ fmt.desc }}</span>
            </button>
          </div>
        </div>

        <!-- Confidence & Limit -->
        <div class="grid-2">
          <div class="field">
            <div class="row-between">
              <label class="field-label">最低置信度 (min_confidence)</label>
              <span class="badge mono badge-accent">{{ exportForm.min_confidence.toFixed(2) }}</span>
            </div>
            <input
              v-model.number="exportForm.min_confidence"
              type="range"
              min="0"
              max="1"
              step="0.05"
              style="width: 100%; accent-color: var(--ds-accent)"
            />
          </div>
          <div class="field">
            <label class="field-label">最多扫描条数 (limit)</label>
            <input
              v-model.number="exportForm.limit"
              type="number"
              min="1"
              max="20000"
              step="100"
              class="input mono"
            />
          </div>
        </div>

        <!-- Export Filter Checkboxes -->
        <div class="card-subtle stack" style="gap: 8px">
          <label class="checkbox-row">
            <input v-model="exportForm.include_cold_room" type="checkbox" style="accent-color: var(--ds-accent)" />
            <span>包含冷场样本 (include_cold_room)</span>
          </label>
          <label class="checkbox-row">
            <input v-model="exportForm.human_verified_only" type="checkbox" style="accent-color: var(--ds-accent)" />
            <span>仅导出人工核验样本 (human_verified_only)</span>
          </label>
          <label class="checkbox-row">
            <input v-model="exportForm.human_signal_only" type="checkbox" style="accent-color: var(--ds-accent)" />
            <span>仅导出含真人信号（人工核验或真人贴表情）(human_signal_only)</span>
          </label>
          <label class="checkbox-row">
            <input v-model="reviewedOnly" type="checkbox" /> 仅人工审核 S / A
          </label>
          <select v-model="split" aria-label="数据分区"><option value="all">全部会话</option><option value="train">训练集</option><option value="validation">验证集</option></select>
          <label v-if="!reviewedOnly">
            <input v-model="exportForm.allow_synthetic_rewrite" type="checkbox" style="accent-color: var(--ds-accent)" />
            <span>允许使用模型改进示范作为 chosen / SFT 正例 (allow_synthetic_rewrite)</span>
          </label>
          <label class="checkbox-row">
            <input v-model="exportForm.anonymize" type="checkbox" style="accent-color: var(--ds-accent)" />
            <span>开启隐私脱敏：将群号 / QQ / 昵称映射为伪匿名 ID 并掩码敏感信息 (anonymize)</span>
          </label>
          <label class="checkbox-row">
            <input v-model="exportForm.dedup" type="checkbox" style="accent-color: var(--ds-accent)" />
            <span>自动去重相同对话样本 (dedup)</span>
          </label>
        </div>

        <!-- Export Summary Result -->
        <div v-if="exportResult" class="card-subtle stack" style="gap: 8px; border-color: var(--ds-accent)">
          <div class="row-between">
            <div class="row" style="gap: 6px">
              <AppIcon name="check-circle" :size="15" />
              <strong>导出汇总（{{ exportResult.format.toUpperCase() }}）</strong>
              <span class="badge badge-accent mono">导出 {{ exportResult.stats?.exported ?? exportResult.count }} 条</span>
              <span v-if="exportResult.stats?.scanned != null" class="badge mono">
                扫描 {{ exportResult.stats.scanned }} 条
              </span>
            </div>
            <button
              v-if="exportResult.count > 0 && exportResult.jsonl"
              type="button"
              class="btn btn-sm"
              @click="triggerExportDownload(exportResult)"
            >
              <AppIcon name="download" :size="12" />
              <span>重新下载 {{ exportResult.filename }}</span>
            </button>
          </div>
          <div v-if="skippedReasonEntries.length" class="row" style="gap: 6px; flex-wrap: wrap">
            <span class="muted" style="font-size: 12px">过滤跳过原因：</span>
            <span v-for="[reason, cnt] in skippedReasonEntries" :key="reason" class="badge badge-warn mono">
              {{ reason }}: {{ cnt }}
            </span>
          </div>
        </div>
      </div>

      <template #footer>
        <button type="button" class="btn" @click="exportModalOpen = false">关闭</button>
        <button type="button" class="btn btn-primary" :disabled="exportRunning" @click="runExport">
          <AppIcon name="download" :size="13" />
          <span>{{ exportRunning ? "生成中..." : "生成并下载 JSONL" }}</span>
        </button>
      </template>
    </BaseModal>
  </div>
</template>

<style scoped>
.fb-case-card.is-disabled,
.fb-lesson-card.is-disabled {
  opacity: 0.72;
}

.fb-case-card.is-pinned {
  border-color: color-mix(in srgb, var(--ds-terracotta) 42%, var(--ds-border));
}

.fb-preview-block {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.fb-trigger-line {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  min-width: 0;
}

.fb-reply-line {
  display: flex;
  align-items: flex-start;
  gap: 8px;
}

.fb-reply-text {
  font-size: 13.5px;
  font-weight: 550;
  white-space: pre-wrap;
  word-break: break-word;
  line-height: 1.5;
}

.fb-truncate {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  min-width: 0;
}

.fb-pane {
  padding: 10px 12px;
  border-radius: var(--ds-radius-xs);
  background: var(--ds-surface);
  border: 1px solid var(--ds-border);
}

.fb-reaction-row {
  padding: 7px 10px;
  border-radius: var(--ds-radius-xs);
  background: var(--ds-surface-subtle);
  border: 1px solid var(--ds-border);
}

.fb-guidance-box {
  font-size: 13px;
  line-height: 1.55;
  white-space: pre-wrap;
  word-break: break-word;
  padding: 9px 11px;
  border-radius: var(--ds-radius-xs);
  background: var(--ds-surface);
  border: 1px solid var(--ds-border);
}

.progress-fill.is-danger {
  background: var(--ds-danger);
}
</style>
