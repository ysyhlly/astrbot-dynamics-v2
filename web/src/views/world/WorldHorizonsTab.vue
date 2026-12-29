<script setup lang="ts">
import { onMounted, onScopeDispose, reactive, ref, watch } from "vue";
import { apiGet, apiPost, resolveClampedPageOffset, unwrapWorld } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import { useLatestRequest } from "@/composables/useLatestRequest";
import { logAudit, registerDirtyGuard, unregisterDirtyGuard } from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import BaseModal from "@/components/BaseModal.vue";
import BaseDrawer from "@/components/BaseDrawer.vue";

interface HorizonSourceItem {
  source_id: string;
  provider_id: string;
  source_kind: string;
  name: string;
  enabled?: boolean;
  last_error?: string;
  config?: Record<string, unknown>;
}

interface HorizonActionPayload {
  status?: string;
  reason?: string;
  error?: string;
  errors?: unknown[];
  polled?: number;
  ingested?: number;
  inserted?: number;
  updated?: number;
  duplicate?: number;
  failed?: number;
  backoff?: number;
}

interface BookItem {
  book_id?: string;
  id?: string;
  title?: string;
  filename?: string;
  author?: string;
  status?: string;
  progress?: number;
  chapter_index?: number;
  current_chapter?: number;
  total_chapters?: number;
}

interface CandidateItem {
  candidate_id: string;
  title: string;
  source_kind?: string;
  creator?: string;
  summary?: string;
  status: string;
}

interface ReadingNoteItem {
  note_id: string;
  title: string;
  source_kind?: string;
  digest?: string;
  reflection?: string;
  review_state?: string;
  visibility?: "session" | "unconfirmed" | "public";
  watch_mode?: string;
  chapter_number?: number;
  chapter_total?: number;
}

function readingScope(note: ReadingNoteItem): string {
  const scopes: Record<string, string> = {
    book_chapter: "章节正文", book_excerpt: "正文节选", full_text: "正文",
    subtitle_only: "仅字幕", audio_transcript: "音频转写", keyframes_only: "关键帧索引",
    keyframes_subtitle: "字幕和关键帧索引", videoshot_only: "缩略图索引",
    videoshot_subtitle: "字幕和缩略图索引", native_video: "视频文字资料", full_video: "完整视频",
  };
  const scope = scopes[note.watch_mode || ""] || "仅标题或简介";
  return note.chapter_number && note.chapter_total
    ? `${scope} · 第 ${note.chapter_number} 章，共 ${note.chapter_total} 章` : scope;
}

interface DiscussionItem {
  topic_id: string;
  group_id?: string;
  topic: string;
  question?: string;
  status: string;
}

interface InterestItem {
  interest_id?: string;
  topic: string;
  heat_score?: number;
  decayed_heat?: number;
}

const props = defineProps<{
  apiPrefix: string;
  personaId: string;
}>();

interface SourceTemplateItem {
  template_id: string;
  source_kind: string;
  provider_id?: string;
  title: string;
  description?: string;
  default_name?: string;
  default_config?: Record<string, unknown>;
  fields?: Array<{ name: string; label: string; type?: string; required?: boolean; placeholder?: string; hint?: string }>;
}

const loading = ref(false);
const sources = ref<HorizonSourceItem[]>([]);
const templates = ref<SourceTemplateItem[]>([]);
const activeTemplate = ref<SourceTemplateItem | null>(null);
const books = ref<BookItem[]>([]);
const candidates = ref<CandidateItem[]>([]);
const notes = ref<ReadingNoteItem[]>([]);
const discussions = ref<DiscussionItem[]>([]);
const interests = ref<InterestItem[]>([]);

// Drawers for clean Showcase surface (move Add Source & Clipping forms into sleek Drawers)
const sourceDrawerOpen = ref(false);
const clipDrawerOpen = ref(false);

// Add Source Form
const sourceForm = reactive({ source_kind: "rss", name: "", url: "", mid: "" });

// Clipping Form
const clipForm = reactive({ title: "", text: "", url: "" });

// Book Reader Modal
const readerOpen = ref(false);
const readerBookId = ref("");
const readerTitle = ref("");
const readerChapters = ref<Array<{ index: number; label: string; chars: number }>>([]);
const readerChapterIdx = ref(0);
const readerText = ref("");

// Interest / Discussion forms
const interestForm = reactive({ topic: "", heat_score: 0.8 });
const discussionForm = reactive({ group_id: "", topic: "", question: "" });

const SOURCE_LABELS: Record<string, string> = {
  rss: "RSS 订阅",
  bilibili: "Bilibili",
  ebook: "电子书",
  clippings: "网页剪报",
  video_media: "音视频",
};

const CAND_PAGE_SIZE = 20;
const candidatesTotal = ref(0);
const candidatesOffset = ref(0);
const candidateStatus = ref("new");
const busyAction = ref("");

const beginRefresh = useLatestRequest();
const beginCandidates = useLatestRequest();
const beginReader = useLatestRequest();
const beginPersona = useLatestRequest();
let personaCurrent = beginPersona();
let pendingFile: FileReader | undefined;
const guardId = "world-horizons";

function hasDraft() {
  return Boolean(pendingFile || sourceForm.name || sourceForm.url || sourceForm.mid ||
    clipForm.title || clipForm.text || clipForm.url || interestForm.topic ||
    discussionForm.group_id || discussionForm.topic || discussionForm.question);
}

function bookProgressPct(bk: BookItem): number {
  const total = Number(bk.total_chapters ?? 0);
  const cursor = bk.chapter_index ?? bk.current_chapter;
  if (total > 0 && cursor != null && Number.isFinite(cursor)) {
    return cursor >= total ? 100 : Math.max(0, Math.min(99, Math.round((cursor / total) * 100)));
  }
  if (typeof bk.progress === "number" && Number.isFinite(bk.progress)) {
    const raw = bk.progress <= 1 ? bk.progress * 100 : bk.progress;
    return Math.max(0, Math.min(100, Math.round(raw)));
  }
  return bk.status === "finished" ? 100 : 0;
}

function bookProgressLabel(bk: BookItem): string {
  const pct = bookProgressPct(bk);
  const total = Number(bk.total_chapters ?? 0);
  const cur = Number(bk.chapter_index ?? bk.current_chapter ?? 0);
  if (pct === 100 && (bk.status === "finished" || total > 0)) {
    return total > 0 ? `已读完 (${total}/${total} 章)` : "已读完 · 100%";
  }
  if (total > 0) return `${cur}/${total} 章 · ${pct}%`;
  return `${pct}%`;
}

async function loadCandidates(resetOffset = false, allowClampRetry = true) {
  const current = beginCandidates();
  if (resetOffset) candidatesOffset.value = 0;
  try {
    const res = await apiGet(`${props.apiPrefix}/horizons/candidates`, {
      persona_id: props.personaId,
      status: candidateStatus.value || "all",
      limit: CAND_PAGE_SIZE,
      offset: candidatesOffset.value,
    });
    if (!current()) return;
    const unwrapped = unwrapWorld<{ items?: CandidateItem[]; total?: number }>(res);
    const items = unwrapped.items ?? [];
    const total = unwrapped.total ?? items.length;
    candidates.value = items;
    candidatesTotal.value = total;
    const clamped = resolveClampedPageOffset(candidatesOffset.value, items.length, total, CAND_PAGE_SIZE);
    if (clamped.nextOffset !== candidatesOffset.value) {
      candidatesOffset.value = clamped.nextOffset;
      if (clamped.shouldReload && allowClampRetry) {
        await loadCandidates(false, false);
      }
    }
  } catch (err) {
    if (!current()) return;
    pushToast(`加载待读候选失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

function pageCandidates(delta: number) {
  const next = Math.max(0, candidatesOffset.value + delta * CAND_PAGE_SIZE);
  if (next >= candidatesTotal.value && delta > 0) return;
  candidatesOffset.value = next;
  void loadCandidates(false);
}

async function loadAll() {
  const current = beginRefresh();
  loading.value = true;
  const failed: string[] = [];
  const safe = <T,>(label: string, p: Promise<unknown>, fallback: T) =>
    p.catch((err) => {
      failed.push(`${label}(${err instanceof Error ? err.message : String(err)})`);
      return fallback;
    });
  try {
    const [srcRes, bookRes, noteRes, discRes, intRes, tplRes] = await Promise.all([
      safe("信息源", apiGet(`${props.apiPrefix}/horizons/sources`, { persona_id: props.personaId }), { items: [] }),
      safe("书架", apiGet(`${props.apiPrefix}/horizons/bookshelf`, { persona_id: props.personaId }), { items: [] }),
      safe("深度笔记", apiGet(`${props.apiPrefix}/horizons/notes`, { persona_id: props.personaId }), { notes: [] }),
      safe("讨论话题", apiGet(`${props.apiPrefix}/horizons/discussions`, { persona_id: props.personaId }), { items: [] }),
      safe("兴趣主题", apiGet(`${props.apiPrefix}/horizons/interests`, { persona_id: props.personaId }), { items: [] }),
      safe("模板", apiGet(`${props.apiPrefix}/horizons/templates`), { items: [] }),
      loadCandidates(),
    ]);
    if (!current()) return;
    sources.value = unwrapWorld<{ items?: HorizonSourceItem[] }>(srcRes).items ?? [];
    books.value = unwrapWorld<{ items?: BookItem[] }>(bookRes).items ?? [];
    const noteData = unwrapWorld<{ notes?: ReadingNoteItem[]; items?: ReadingNoteItem[] }>(noteRes);
    notes.value = noteData.notes ?? noteData.items ?? [];
    discussions.value = unwrapWorld<{ items?: DiscussionItem[] }>(discRes).items ?? [];
    if (failed.length) {
      pushToast(`部分视野数据加载失败：${failed[0]}${failed.length > 1 ? ` 等 ${failed.length} 项` : ""}`, "error");
    }
    interests.value = unwrapWorld<{ items?: InterestItem[] }>(intRes).items ?? [];
    templates.value = unwrapWorld<{ items?: SourceTemplateItem[] }>(tplRes).items ?? [];
  } finally {
    if (current()) loading.value = false;
  }
}

const HORIZON_REASON_LABELS: Record<string, string> = {
  inflight: "当前已有深度阅读任务正在进行中",
  min_read_interval: "距离上次阅读间隔过短，暂未触发",
  daily_limit_reached: "今日深度阅读次数已达上限",
  candidate_persona_mismatch: "候选条目不属于当前角色",
  candidate_unavailable: "该候选已读、已跳过或已删除",
  candidate_changed: "精读期间候选已变更，未生成笔记或讨论",
  provider_changed: "信息源已重新加载，候选仍保留在待读列表",
  reading_disabled: "自主精读已暂停",
  book_changed: "阅读期间书籍进度已变更，已保留最新设置",
  book_finished: "这本书已经读完",
  no_unread_items: "暂无未读候选或连载章节",
  chapter_missing: "未找到对应章节正文",
  not_worth_recording: "内容评估为暂不值得记录笔记，已跳过",
};

function formatHorizonReason(data: HorizonActionPayload): string {
  const raw = String(data.reason || data.status || "").trim();
  if (!raw) return "未执行新的阅读";
  if (HORIZON_REASON_LABELS[raw]) return HORIZON_REASON_LABELS[raw];
  if (raw.startsWith("clock_state=")) return `当前角色状态不支持阅读（${raw}）`;
  return raw;
}

function toastHorizonOutcome(rawRes: unknown, successMessage: string, kind: "poll" | "read" = "read") {
  const data = unwrapWorld<HorizonActionPayload>(rawRes) || {};
  if (kind === "poll" && typeof data.polled === "number" && !data.error) {
    const failed = data.failed ?? data.errors?.length ?? 0;
    const backoff = data.backoff ?? 0;
    if (!data.polled && !failed && !backoff) {
      pushToast("暂无活跃订阅源", "info");
      return;
    }
    const summary = `检查 ${data.polled} 个源，新增 ${data.inserted ?? data.ingested ?? 0}、更新 ${data.updated ?? 0}、重复 ${data.duplicate ?? 0}`;
    const detail = data.errors?.length ? `（${data.errors[0]}）` : "";
    pushToast(`${summary}，失败 ${failed}、退避 ${backoff}${detail}`, failed ? "error" : backoff ? "info" : "success");
    return;
  }
  if (Array.isArray(data.errors) && data.errors.length > 0) {
    const firstErr = String(data.errors[0] ?? "未知错误");
    const extra = data.errors.length > 1 ? ` 等 ${data.errors.length} 项错误` : "";
    const prefix = kind === "poll" ? "源轮询失败" : "执行失败";
    pushToast(`${prefix}：${firstErr}${extra}`, "error");
    return;
  }
  if (data.error) {
    pushToast(`${kind === "poll" ? "源轮询失败" : "执行失败"}：${String(data.error)}`, "error");
    return;
  }
  const st = String(data.status || "").trim();
  if (
    st === "skipped" ||
    st === "idle_empty" ||
    st === "not_worth_recording" ||
    (Boolean(data.reason) && st !== "ok" && st !== "completed" && st !== "read" && st !== "approved")
  ) {
    pushToast(`未生成新笔记：${formatHorizonReason(data)}`, "info");
    return;
  }
  pushToast(successMessage, "success");
}

function applySourceTemplate(tpl: SourceTemplateItem) {
  activeTemplate.value = tpl;
  sourceForm.source_kind = tpl.source_kind || "rss";
  sourceForm.name = tpl.default_name || tpl.title;
  const def = tpl.default_config || {};
  const firstUrl = Array.isArray(def.urls) && def.urls.length ? String(def.urls[0] || "") : "";
  const firstItem = Array.isArray(def.items) ? def.items[0] : undefined;
  sourceForm.url = String(def.url || def.feed_url || firstUrl || firstItem?.url || "");
  sourceForm.mid = String(def.mid || def.uid || "");
  pushToast(`已套用模板「${tpl.title}」，按需补全参数即可添加`, "info");
}

function onSourceKindChange() {
  activeTemplate.value = null;
}

async function addSource() {
  const current = personaCurrent;
  if (!sourceForm.name.trim()) return;
  const cfg: Record<string, unknown> = { ...(activeTemplate.value?.default_config || {}) };
  const trimmedUrl = sourceForm.url.trim();
  const trimmedMid = sourceForm.mid.trim();
  if (sourceForm.source_kind === "video_media") {
    if (!trimmedUrl) {
      pushToast("请填写音视频链接", "error");
      return;
    }
    const [first, ...rest] = Array.isArray(cfg.items) ? cfg.items : [];
    cfg.items = [{ ...first, title: sourceForm.name.trim(), url: trimmedUrl }, ...rest];
  } else if (trimmedUrl) {
    if (sourceForm.source_kind === "clippings") {
      cfg.urls = [trimmedUrl];
      cfg.url = trimmedUrl;
    } else {
      cfg.url = trimmedUrl;
    }
  }
  if (trimmedMid && sourceForm.source_kind === "bilibili") {
    cfg.mid = trimmedMid;
    cfg.mode = cfg.mode || "up";
  }
  try {
    await apiPost(`${props.apiPrefix}/horizons/sources`, {
      persona_id: props.personaId,
      action: "add",
      source_kind: sourceForm.source_kind,
      provider_id: activeTemplate.value?.provider_id || undefined,
      name: sourceForm.name.trim(),
      config: cfg,
    });
    if (!current()) return;
    sourceForm.name = "";
    sourceForm.url = "";
    sourceForm.mid = "";
    activeTemplate.value = null;
    sourceDrawerOpen.value = false;
    pushToast("已添加见闻订阅源", "success");
    await loadAll();
  } catch (err) {
    if (!current()) return;
    pushToast(`添加失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function mutateSource(sourceId: string, action: "toggle" | "delete" | "poll", enabled?: boolean) {
  const current = personaCurrent;
  if (action === "poll" && busyAction.value) return;
  if (action === "delete") {
    const ok = await confirmAction({
      title: "删除见闻订阅源",
      target: sourceId,
      message: "确定删除该订阅源吗？已沉淀的阅读笔记不受影响。",
      confirmLabel: "确认删除",
      danger: true,
    });
    if (!ok || !current()) return;
  }
  if (action === "poll") busyAction.value = "poll";
  try {
    const res = await apiPost(`${props.apiPrefix}/horizons/sources`, {
      persona_id: props.personaId,
      action,
      source_id: sourceId || undefined,
      enabled,
    });
    if (!current()) return;
    if (action === "delete") void logAudit("world", "delete_horizon_source", { source_id: sourceId });
    if (action === "poll") {
      toastHorizonOutcome(res, "已完成全部源轮询", "poll");
    } else {
      pushToast("订阅源已更新", "success");
    }
    await loadAll();
  } catch (err) {
    if (!current()) return;
    pushToast(`操作失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    if (current() && action === "poll") busyAction.value = "";
  }
}

async function uploadBookFile(ev: Event) {
  const current = personaCurrent;
  const input = ev.target as HTMLInputElement;
  const file = input.files?.[0];
  if (!file) return;
  const personaId = props.personaId;
  pendingFile?.abort();
  const reader = new FileReader();
  pendingFile = reader;
  try {
    const b64 = await new Promise<string>((resolve, reject) => {
      reader.onload = () => {
        const res = String(reader.result || "");
        const idx = res.indexOf(",");
        resolve(idx >= 0 ? res.slice(idx + 1) : res);
      };
      reader.onabort = () => resolve("");
      reader.onerror = () => reject(reader.error || new Error("读取电子书失败"));
      reader.readAsDataURL(file);
    });
    if (!current() || pendingFile !== reader) return;
    await apiPost(`${props.apiPrefix}/horizons/bookshelf`, {
      persona_id: personaId,
      action: "upload",
      filename: file.name,
      content_base64: b64,
    });
    if (!current()) return;
    pushToast(`已上传电子书：${file.name}`, "success");
    await loadAll();
  } catch (err) {
    if (!current()) return;
    pushToast(`上传失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    if (pendingFile === reader) {
      pendingFile = undefined;
      input.value = "";
    }
  }
}

async function openBookReader(bk: BookItem) {
  const bid = bk.book_id || bk.id || "";
  if (!bid) return;
  const current = beginReader();
  readerBookId.value = bid;
  readerTitle.value = bk.title || bk.filename || bid;
  readerChapters.value = [];
  readerChapterIdx.value = 0;
  readerText.value = "";
  readerOpen.value = true;
  try {
    const res = await apiGet(`${props.apiPrefix}/horizons/bookshelf/chapters`, { book_id: bid, persona_id: props.personaId });
    if (!current() || !readerOpen.value || readerBookId.value !== bid) return;
    const data = unwrapWorld<{
      chapters_meta?: typeof readerChapters.value;
      chapter_index?: number;
      current_chapter?: number;
    }>(res);
    const chapters = (data.chapters_meta ?? []).filter(ch => Number.isInteger(ch.index) && ch.index >= 0);
    readerChapters.value = chapters;
    // The next unread cursor can be one past the last chapter.
    const cursor = data.chapter_index ?? data.current_chapter ?? bk.chapter_index ?? bk.current_chapter ?? 0;
    const chapter = chapters.find(ch => ch.index >= cursor) ?? chapters[chapters.length - 1];
    if (chapter) await loadChapter(chapter.index);
    else readerText.value = "暂无可阅读的章节。";
  } catch (err) {
    if (!current() || !readerOpen.value || readerBookId.value !== bid) return;
    readerText.value = "未能加载章节目录。";
    pushToast(`加载章节目录失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function loadChapter(idx: number) {
  if (!readerChapters.value.some(ch => ch.index === idx)) return;
  const current = beginReader();
  const bid = readerBookId.value;
  readerChapterIdx.value = idx;
  readerText.value = "";
  try {
    const res = await apiGet(`${props.apiPrefix}/horizons/bookshelf/chapter`, {
      book_id: bid,
      persona_id: props.personaId,
      index: idx,
    });
    if (!current() || !readerOpen.value || readerBookId.value !== bid || readerChapterIdx.value !== idx) return;
    readerText.value = unwrapWorld<{ text?: string }>(res).text ?? "";
  } catch {
    if (!current() || !readerOpen.value || readerBookId.value !== bid || readerChapterIdx.value !== idx) return;
    readerText.value = "未能读取该章节正文。";
  }
}

async function bookAction(bookId: string, action: "read_next" | "delete" | "update_progress", chapterIndex?: number) {
  const current = personaCurrent;
  if (action === "delete") {
    const ok = await confirmAction({
      title: "从书架删除电子书",
      target: bookId,
      message: "确定从个人书架永久删除这本电子书及阅读进度吗？",
      warning: "删除后需要重新上传原始 .epub/.txt 文件。",
      confirmLabel: "确认删除电子书",
      danger: true,
      highDanger: true,
    });
    if (!ok || !current()) return;
  }
  if (action === "read_next" && busyAction.value) return;
  if (action === "read_next") busyAction.value = `book:${bookId}`;
  try {
    const res = await apiPost(`${props.apiPrefix}/horizons/bookshelf`, {
      persona_id: props.personaId,
      action,
      book_id: bookId,
      chapter_index: chapterIndex,
    });
    if (!current()) return;
    if (action === "delete") void logAudit("world", "delete_book", { book_id: bookId });
    if (action === "read_next") {
      toastHorizonOutcome(res, "已推进阅读下一章", "read");
    } else {
      pushToast("书架已更新", "success");
    }
    await loadAll();
  } catch (err) {
    if (!current()) return;
    pushToast(`操作失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    if (current() && action === "read_next") busyAction.value = "";
  }
}

async function actCandidate(cid: string, action: "read_now" | "dismiss" | "restore" | "delete") {
  const current = personaCurrent;
  if (action === "read_now" && busyAction.value) return;
  if (action === "delete") {
    const ok = await confirmAction({
      title: "删除待读候选条目",
      target: cid,
      message: "删除后将撤销关联笔记的公开权限，取消仍在等待的讨论发言。",
      confirmLabel: "确认删除",
      danger: true,
    });
    if (!ok || !current()) return;
  }
  if (action === "read_now") busyAction.value = `cand:${cid}`;
  try {
    const res = await apiPost(`${props.apiPrefix}/horizons/candidates`, {
      persona_id: props.personaId,
      action,
      candidate_id: cid,
    });
    if (!current()) return;
    if (action === "read_now") {
      toastHorizonOutcome(res, "已完成候选精读", "read");
    } else {
      pushToast("候选条目已更新", "success");
    }
    await loadAll();
  } catch (err) {
    if (!current()) return;
    pushToast(`操作失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    if (current() && action === "read_now") busyAction.value = "";
  }
}

async function addClipping() {
  const current = personaCurrent;
  if (!clipForm.title.trim() || !clipForm.text.trim()) return;
  try {
    await apiPost(`${props.apiPrefix}/horizons/clippings`, {
      persona_id: props.personaId,
      title: clipForm.title.trim(),
      text: clipForm.text.trim(),
      url: clipForm.url.trim(),
    });
    if (!current()) return;
    clipForm.title = "";
    clipForm.text = "";
    clipForm.url = "";
    clipDrawerOpen.value = false;
    pushToast("剪报已加入待读队列", "success");
    await loadAll();
  } catch (err) {
    if (!current()) return;
    pushToast(`添加失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function actNote(noteId: string, action: "review" | "delete" | "read_now" | "publish", state?: string) {
  const current = personaCurrent;
  if (action === "read_now" && busyAction.value) return;
  if (action === "delete") {
    const ok = await confirmAction({
      title: "删除深度阅读笔记",
      target: noteId,
      message: "确定永久删除这条阅读笔记吗？",
      confirmLabel: "确认删除",
      danger: true,
    });
    if (!ok || !current()) return;
  }
  if (action === "publish") {
    const ok = await confirmAction({
      title: "确认跨会话公开笔记",
      target: notes.value.find(n => n.note_id === noteId)?.title || noteId,
      message: "公开后，其他会话也能看到笔记内容和作者信息。审核通过本身只改变审核状态。",
      confirmLabel: "确认公开",
      danger: true,
    });
    if (!ok || !current()) return;
  }
  if (action === "read_now") busyAction.value = "read_now";
  try {
    const res = await apiPost(`${props.apiPrefix}/horizons/notes`, {
      persona_id: props.personaId,
      action,
      note_id: noteId || undefined,
      state,
      confirm_public: action === "publish" ? true : undefined,
      force: action === "read_now" ? true : undefined,
    });
    if (!current()) return;
    if (action === "read_now") {
      toastHorizonOutcome(res, "已完成空闲深度阅读", "read");
    } else {
      pushToast("笔记状态已更新", "success");
    }
    await loadAll();
  } catch (err) {
    if (!current()) return;
    pushToast(`操作失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    if (current() && action === "read_now") busyAction.value = "";
  }
}

async function mutateInterest(action: "upsert" | "boost" | "delete", item?: InterestItem) {
  const current = personaCurrent;
  if (action === "delete") {
    const ok = await confirmAction({
      title: "删除兴趣主题",
      target: item?.topic || "",
      message: `确定移除兴趣主题「${item?.topic || ""}」吗？`,
      confirmLabel: "确认删除",
      danger: true,
    });
    if (!ok || !current()) return;
  }
  try {
    await apiPost(`${props.apiPrefix}/horizons/interests`, {
      persona_id: props.personaId,
      action,
      interest_id: item?.interest_id,
      topic: item?.topic || interestForm.topic.trim(),
      heat_score: interestForm.heat_score,
      delta: 0.2,
    });
    if (!current()) return;
    if (action === "upsert") interestForm.topic = "";
    pushToast("兴趣主题已更新", "success");
    await loadAll();
  } catch (err) {
    if (!current()) return;
    pushToast(`操作失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function mutateDiscussion(action: "create" | "update" | "delete", item?: DiscussionItem, status?: string) {
  const current = personaCurrent;
  if (action === "delete") {
    const ok = await confirmAction({
      title: "删除群聊讨论话题",
      target: item?.topic || "",
      message: `确定删除话题「${item?.topic || ""}」吗？`,
      confirmLabel: "确认删除",
      danger: true,
    });
    if (!ok || !current()) return;
  }
  if (action === "create") {
    if (!discussionForm.topic.trim() || !discussionForm.question.trim()) {
      pushToast("请填写话题名称和引子提问", "error");
      return;
    }
  }
  try {
    const payload: Record<string, unknown> = {
      persona_id: props.personaId,
      action,
    };
    if (action === "create") {
      payload.group_id = discussionForm.group_id.trim();
      payload.topic = discussionForm.topic.trim();
      payload.question = discussionForm.question.trim();
    } else if (action === "update") {
      payload.topic_id = item?.topic_id;
      payload.status = status;
    } else if (action === "delete") {
      payload.topic_id = item?.topic_id;
    }
    await apiPost(`${props.apiPrefix}/horizons/discussions`, payload);
    if (!current()) return;
    if (action === "create") {
      discussionForm.group_id = "";
      discussionForm.topic = "";
      discussionForm.question = "";
    }
    pushToast("讨论话题已更新", "success");
    await loadAll();
  } catch (err) {
    if (!current()) return;
    pushToast(`操作失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

watch(
  () => props.personaId,
  () => {
    personaCurrent = beginPersona();
    beginReader();
    pendingFile?.abort();
    pendingFile = undefined;
    sourceDrawerOpen.value = clipDrawerOpen.value = false;
    activeTemplate.value = null;
    Object.assign(sourceForm, { source_kind: "rss", name: "", url: "", mid: "" });
    Object.assign(clipForm, { title: "", text: "", url: "" });
    Object.assign(interestForm, { topic: "", heat_score: 0.8 });
    Object.assign(discussionForm, { group_id: "", topic: "", question: "" });
    sources.value = [];
    books.value = [];
    candidates.value = [];
    notes.value = [];
    interests.value = [];
    discussions.value = [];
    busyAction.value = "";
    candidatesTotal.value = 0;
    candidateStatus.value = "new";
    readerOpen.value = false;
    readerBookId.value = "";
    readerTitle.value = "";
    readerChapterIdx.value = 0;
    readerChapters.value = [];
    readerText.value = "";
    candidatesOffset.value = 0;
    void loadAll();
  },
  { flush: "sync" },
);
onMounted(() => {
  registerDirtyGuard(guardId, hasDraft, () => "见闻订阅、书架或讨论草稿");
  return loadAll();
});
onScopeDispose(() => {
  pendingFile?.abort();
  unregisterDirtyGuard(guardId);
});
</script>

<template>
  <div class="stack">
    <!-- Sources + Bookshelf -->
    <div class="grid-2" style="align-items: start">
      <section class="card stack">
        <div class="row-between">
          <div>
            <div class="eyebrow">MULTI-SOURCE FEEDS</div>
            <h3 class="card-title">多源订阅管理（{{ sources.length }}）</h3>
          </div>
          <div class="row">
            <button class="btn btn-sm" :disabled="Boolean(busyAction)" @click="mutateSource('', 'poll')">
              {{ busyAction === "poll" ? "轮询中..." : "轮询全部" }}
            </button>
            <button class="btn btn-sm" :disabled="Boolean(busyAction)" @click="actNote('', 'read_now')">
              {{ busyAction === "read_now" ? "深读中..." : "立即深读" }}
            </button>
            <button class="btn btn-sm btn-primary" @click="sourceDrawerOpen = true">+ 添加订阅源</button>
          </div>
        </div>

        <div v-if="sources.length" class="stack" style="gap: 8px">
          <article v-for="s in sources" :key="s.source_id" class="card-subtle row-between" style="align-items: flex-start; flex-wrap: wrap; gap: 8px">
            <div style="min-width: 0; flex: 1 1 165px; overflow-wrap: anywhere">
              <div class="row">
                <strong>{{ s.name || s.source_id }}</strong>
                <span class="badge badge-info">{{ SOURCE_LABELS[s.source_kind] || s.source_kind }}</span>
              </div>
              <div class="mono muted" style="font-size: 11px">{{ s.provider_id }}</div>
              <div
                v-if="s.last_error"
                class="mono"
                style="font-size: 11px; color: var(--ds-danger); margin-top: 3px; word-break: break-word"
              >
                最近错误：{{ s.last_error }}
              </div>
            </div>
            <div class="row" style="flex-shrink: 0">
              <button class="btn btn-sm" :disabled="Boolean(busyAction) || s.enabled === false" @click="mutateSource(s.source_id, 'poll')">
                {{ s.last_error ? "重试" : "轮询" }}
              </button>
              <button class="btn btn-sm" @click="mutateSource(s.source_id, 'toggle', s.enabled === false)">
                {{ s.enabled !== false ? "停用" : "启用" }}
              </button>
              <button class="btn btn-sm btn-danger" @click="mutateSource(s.source_id, 'delete')">删</button>
            </div>
          </article>
        </div>
        <div v-else class="empty-state">暂未配置订阅源，点击右上角即可套用 6 种一键模板快速添加。</div>
      </section>

      <section class="card stack">
        <div class="row-between">
          <div>
            <div class="eyebrow">PERSONAL BOOKSHELF</div>
            <h3 class="card-title">个人书架与章节阅读器（{{ books.length }}）</h3>
          </div>
          <div class="row">
            <button class="btn btn-sm" @click="clipDrawerOpen = true">+ 投喂剪报</button>
            <label class="btn btn-sm btn-primary">
              <AppIcon name="upload" :size="13" /> 上传 .epub/.txt
              <input type="file" accept=".txt,.epub" style="display: none" @change="uploadBookFile" />
            </label>
          </div>
        </div>

        <div v-if="books.length" class="stack" style="gap: 8px">
          <article v-for="bk in books" :key="bk.book_id || bk.id" class="card-subtle stack" style="gap: 6px">
            <div class="row-between">
              <div class="row" style="gap: 6px; min-width: 0">
                <strong>{{ bk.title || bk.filename }}</strong>
                <span class="badge mono" style="font-size: 10.5px">{{ bookProgressLabel(bk) }}</span>
              </div>
              <div class="row">
                <button class="btn btn-sm" @click="openBookReader(bk)">阅读章节</button>
                <button
                  class="btn btn-sm btn-primary"
                  :disabled="Boolean(busyAction)"
                  @click="bookAction(bk.book_id || bk.id || '', 'read_next')"
                >
                  {{ busyAction === `book:${bk.book_id || bk.id || ""}` ? "深读中..." : "深读下章" }}
                </button>
                <button class="btn btn-sm btn-danger" @click="bookAction(bk.book_id || bk.id || '', 'delete')">删</button>
              </div>
            </div>
            <div class="progress-track">
              <div
                class="progress-fill is-terracotta"
                :style="{ width: `${bookProgressPct(bk)}%` }"
              />
            </div>
          </article>
        </div>
        <div v-else class="empty-state">书架为空，支持上传 .epub 或 .txt 电子书。</div>
      </section>
    </div>

    <!-- Candidates + Notes Review -->
    <div class="grid-2" style="align-items: start">
      <section class="card stack">
        <div class="row-between" style="flex-wrap: wrap; gap: 8px">
          <h3 class="card-title">待读候选队列（{{ candidatesTotal }}）</h3>
          <select
            v-model="candidateStatus"
            class="select"
            style="width: 115px; padding: 4px 8px; font-size: 12px"
            @change="loadCandidates(true)"
          >
            <option value="new">待读 (new)</option>
            <option value="read">已读 (read)</option>
            <option value="skipped">已跳过</option>
            <option value="all">全部状态</option>
          </select>
        </div>
        <div v-if="candidates.length" class="stack" style="gap: 8px; max-height: 360px; overflow-y: auto">
          <article v-for="c in candidates" :key="c.candidate_id" class="card-subtle stack" style="gap: 6px">
            <div class="row-between">
              <strong style="font-size: 13px">{{ c.title }}</strong>
              <span class="badge">{{ c.status }}</span>
            </div>
            <div class="row">
              <button
                class="btn btn-sm btn-primary"
                :disabled="Boolean(busyAction) || c.status !== 'new'"
                @click="actCandidate(c.candidate_id, 'read_now')"
              >
                {{ busyAction === `cand:${c.candidate_id}` ? "精读中..." : "立即精读" }}
              </button>
              <button class="btn btn-sm" @click="actCandidate(c.candidate_id, c.status === 'skipped' ? 'restore' : 'dismiss')">
                {{ c.status === "skipped" ? "恢复" : "跳过" }}
              </button>
              <button class="btn btn-sm btn-danger" @click="actCandidate(c.candidate_id, 'delete')">删</button>
            </div>
          </article>
        </div>
        <div v-else class="empty-state">暂无待读候选条目。</div>
        <div v-if="candidatesTotal > CAND_PAGE_SIZE || candidatesOffset > 0" class="row-between" style="padding-top: 8px; border-top: 1px solid var(--ds-border)">
          <span class="muted" style="font-size: 12px">
            第 {{ Math.floor(candidatesOffset / CAND_PAGE_SIZE) + 1 }} / {{ Math.max(1, Math.ceil(candidatesTotal / CAND_PAGE_SIZE)) }} 页 · 共 {{ candidatesTotal }} 条
          </span>
          <div class="row">
            <button class="btn btn-sm" :disabled="candidatesOffset <= 0" @click="pageCandidates(-1)">上一页</button>
            <button class="btn btn-sm" :disabled="candidatesOffset + CAND_PAGE_SIZE >= candidatesTotal" @click="pageCandidates(1)">下一页</button>
          </div>
        </div>
      </section>

      <section class="card stack">
        <h3 class="card-title">深度阅读笔记与复核（{{ notes.length }}）</h3>
        <div v-if="notes.length" class="stack" style="gap: 8px; max-height: 360px; overflow-y: auto">
          <article v-for="n in notes" :key="n.note_id" class="card-subtle stack" style="gap: 6px">
            <div class="row-between">
              <strong>{{ n.title }}</strong>
              <span
                class="badge"
                :class="n.review_state === 'approved' ? 'badge-accent' : n.review_state === 'held' ? 'badge-warn' : ''"
              >
                {{ n.review_state || "approved" }}
              </span>
            </div>
            <small class="muted">
              {{ readingScope(n) }} · {{ n.visibility === 'public' ? '跨会话公开' : n.visibility === 'session' ? '仅来源会话' : '范围待确认' }}
            </small>
            <p class="muted" style="margin: 0; font-size: 12.5px">{{ n.reflection || n.digest }}</p>
            <div class="row">
              <button class="btn btn-sm btn-primary" @click="actNote(n.note_id, 'review', 'approved')">通过</button>
              <button class="btn btn-sm" @click="actNote(n.note_id, 'review', 'held')">暂留</button>
              <button v-if="n.visibility !== 'public' && n.review_state === 'approved'"
                class="btn btn-sm" @click="actNote(n.note_id, 'publish')">跨会话公开</button>
              <button class="btn btn-sm btn-danger" @click="actNote(n.note_id, 'delete')">删除</button>
            </div>
          </article>
        </div>
        <div v-else class="empty-state">暂无深度阅读笔记。</div>
      </section>
    </div>

    <!-- Interests + Group Discussions -->
    <div class="grid-2" style="align-items: start">
      <section class="card stack">
        <h3 class="card-title">衰减兴趣主题管理（{{ interests.length }}）</h3>
        <div v-if="interests.length" class="stack" style="gap: 8px; max-height: 260px; overflow-y: auto">
          <div v-for="it in interests" :key="it.topic" class="card-subtle stack" style="gap: 5px">
            <div class="row-between">
              <strong>{{ it.topic }}</strong>
              <div class="row">
                <span class="mono muted">{{ (it.decayed_heat ?? it.heat_score ?? 0).toFixed(2) }}</span>
                <button class="btn btn-sm" @click="mutateInterest('boost', it)">+热度</button>
                <button class="btn btn-sm btn-danger" @click="mutateInterest('delete', it)">删</button>
              </div>
            </div>
            <div class="progress-track">
              <div
                class="progress-fill is-terracotta"
                :style="{ width: `${Math.min(100, Math.round((it.decayed_heat ?? it.heat_score ?? 0) * 100))}%` }"
              />
            </div>
          </div>
        </div>
        <form class="row" @submit.prevent="mutateInterest('upsert')">
          <input v-model="interestForm.topic" class="input" style="flex: 1" placeholder="新增兴趣主题" required />
          <input v-model.number="interestForm.heat_score" type="number" step="any" min="0.1" max="2" class="input" style="width: 80px" />
          <button type="submit" class="btn btn-primary btn-sm">添加</button>
        </form>
      </section>

      <section class="card stack">
        <h3 class="card-title">群聊讨论话题池（{{ discussions.length }}）</h3>
        <div v-if="discussions.length" class="stack" style="gap: 8px; max-height: 260px; overflow-y: auto">
          <article v-for="d in discussions" :key="d.topic_id" class="card-subtle stack" style="gap: 5px">
            <div class="row-between">
              <strong>{{ d.topic }}</strong>
              <span class="badge">{{ d.status }}</span>
            </div>
            <p v-if="d.question" class="muted" style="margin: 0; font-size: 12px">{{ d.question }}</p>
            <div class="row">
              <button class="btn btn-sm" @click="mutateDiscussion('update', d, d.status === 'open' ? 'used' : 'open')">
                {{ d.status === "open" ? "标为已聊" : "重新开启" }}
              </button>
              <button class="btn btn-sm btn-danger" @click="mutateDiscussion('delete', d)">删</button>
            </div>
          </article>
        </div>
        <form class="stack" style="gap: 8px" @submit.prevent="mutateDiscussion('create')">
          <div class="grid-2">
            <input v-model="discussionForm.group_id" class="input" placeholder="群号或完整 UMO（留空全局）" />
            <input v-model="discussionForm.topic" class="input" placeholder="新话题名称" required />
          </div>
          <div class="row">
            <input v-model="discussionForm.question" class="input" style="flex: 1" placeholder="引子提问（必填）" required />
            <button type="submit" class="btn btn-primary btn-sm">新增话题</button>
          </div>
        </form>
      </section>
    </div>

    <!-- Chapter Reader Modal -->
    <BaseModal :open="readerOpen" :title="readerTitle" width="780px" @close="readerOpen = false">
      <div class="row-between">
        <select v-model.number="readerChapterIdx" class="select" style="flex: 1" @change="loadChapter(readerChapterIdx)">
          <option v-for="ch in readerChapters" :key="ch.index" :value="ch.index">
            #{{ ch.index + 1 }} {{ ch.label }}（{{ ch.chars }} 字）
          </option>
        </select>
        <button class="btn btn-sm btn-primary" :disabled="!readerChapters.length"
                @click="bookAction(readerBookId, 'update_progress', readerChapterIdx)">
          设为当前进度
        </button>
      </div>
      <div class="card-subtle" style="max-height: 56dvh; overflow-y: auto; white-space: pre-wrap; line-height: 1.75; font-size: 13.5px">
        {{ readerText || "正在读取章节正文..." }}
      </div>
    </BaseModal>

    <!-- Add Source Drawer (with 1-Click Templates) -->
    <BaseDrawer
      :open="sourceDrawerOpen"
      title="添加见闻订阅源"
      subtitle="支持套用 6 种官方一键模板（B站 UP / 热门 / RSS / 电子书 / 视频 / 剪报）。"
      @close="sourceDrawerOpen = false"
    >
      <div v-if="templates.length" class="stack" style="gap: 8px">
        <span class="field-label">一键套用预设模板</span>
        <div class="grid-2" style="gap: 8px">
          <button
            v-for="tpl in templates"
            :key="tpl.template_id"
            type="button"
            class="seg-card"
            :class="{ active: activeTemplate?.template_id === tpl.template_id }"
            @click="applySourceTemplate(tpl)"
          >
            <strong style="font-size: 12.5px">{{ tpl.title }}</strong>
            <span class="muted" style="font-size: 11px">{{ tpl.description }}</span>
          </button>
        </div>
      </div>

      <form class="stack" style="gap: 10px" @submit.prevent="addSource">
        <label class="field">
          <span class="field-label">源类型</span>
          <select v-model="sourceForm.source_kind" class="select" @change="onSourceKindChange">
            <option value="rss">RSS 订阅</option>
            <option value="bilibili">Bilibili UP 主 / 热门</option>
            <option value="ebook">电子书源</option>
            <option value="clippings">剪报源</option>
            <option value="video_media">音视频源</option>
          </select>
        </label>
        <label class="field">
          <span class="field-label">订阅源名称</span>
          <input v-model="sourceForm.name" class="input" placeholder="如：机核网 RSS" required />
        </label>
        <label class="field">
          <span class="field-label">{{ sourceForm.source_kind === 'video_media' ? '音视频链接（必填）' : 'RSS URL / 链接（可选）' }}</span>
          <input v-model="sourceForm.url" :required="sourceForm.source_kind === 'video_media'" class="input" placeholder="https://..." />
        </label>
        <label v-if="sourceForm.source_kind === 'bilibili'" class="field">
          <span class="field-label">Bilibili UP 主 UID（可选）</span>
          <input v-model="sourceForm.mid" class="input mono" placeholder="如：123456" />
        </label>
        <div class="row" style="justify-content: flex-end">
          <button type="button" class="btn" @click="sourceDrawerOpen = false">取消</button>
          <button type="submit" class="btn btn-primary">确认添加订阅源</button>
        </div>
      </form>
    </BaseDrawer>

    <!-- Clipping Drawer -->
    <BaseDrawer
      :open="clipDrawerOpen"
      title="手动投喂网页剪报"
      subtitle="粘贴感兴趣的长文摘录，角色将在空闲时段深度阅读并生成笔记。"
      @close="clipDrawerOpen = false"
    >
      <form class="stack" style="gap: 10px" @submit.prevent="addClipping">
        <label class="field">
          <span class="field-label">文章标题</span>
          <input v-model="clipForm.title" class="input" required />
        </label>
        <label class="field">
          <span class="field-label">来源链接（可选）</span>
          <input v-model="clipForm.url" class="input" placeholder="https://..." />
        </label>
        <label class="field">
          <span class="field-label">正文摘录</span>
          <textarea v-model="clipForm.text" class="textarea" rows="8" required />
        </label>
        <div class="row" style="justify-content: flex-end">
          <button type="button" class="btn" @click="clipDrawerOpen = false">取消</button>
          <button type="submit" class="btn btn-primary">加入待读队列</button>
        </div>
      </form>
    </BaseDrawer>
  </div>
</template>
