<script setup lang="ts">
import { onMounted, reactive, ref, watch } from "vue";
import { apiGet, apiPost, unwrapWorld } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import { logAudit } from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import BaseModal from "@/components/BaseModal.vue";
import BaseDrawer from "@/components/BaseDrawer.vue";

interface HorizonSourceItem {
  source_id: string;
  provider_id: string;
  source_kind: string;
  name: string;
  enabled?: boolean;
  config?: Record<string, unknown>;
}

interface BookItem {
  book_id?: string;
  id?: string;
  title?: string;
  filename?: string;
  author?: string;
  progress?: number;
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

async function loadAll() {
  loading.value = true;
  try {
    const [srcRes, bookRes, candRes, noteRes, discRes, intRes, tplRes] = await Promise.all([
      apiGet(`${props.apiPrefix}/horizons/sources`, {
        persona_id: props.personaId,
      }).catch(() => ({ items: [] })),
      apiGet(`${props.apiPrefix}/horizons/bookshelf`, {
        persona_id: props.personaId,
      }).catch(() => ({ items: [] })),
      apiGet(`${props.apiPrefix}/horizons/candidates`, {
        persona_id: props.personaId,
        limit: 20,
      }).catch(() => ({ items: [] })),
      apiGet(`${props.apiPrefix}/horizons/notes`, {
        persona_id: props.personaId,
      }).catch(() => ({ notes: [] })),
      apiGet(`${props.apiPrefix}/horizons/discussions`, {
        persona_id: props.personaId,
      }).catch(() => ({ items: [] })),
      apiGet(`${props.apiPrefix}/horizons/interests`, {
        persona_id: props.personaId,
      }).catch(() => ({ items: [] })),
      apiGet(`${props.apiPrefix}/horizons/templates`).catch(() => ({ items: [] })),
    ]);
    sources.value = unwrapWorld<{ items?: HorizonSourceItem[] }>(srcRes).items ?? [];
    books.value = unwrapWorld<{ items?: BookItem[] }>(bookRes).items ?? [];
    candidates.value = unwrapWorld<{ items?: CandidateItem[] }>(candRes).items ?? [];
    const noteData = unwrapWorld<{ notes?: ReadingNoteItem[]; items?: ReadingNoteItem[] }>(noteRes);
    notes.value = noteData.notes ?? noteData.items ?? [];
    discussions.value = unwrapWorld<{ items?: DiscussionItem[] }>(discRes).items ?? [];
    interests.value = unwrapWorld<{ items?: InterestItem[] }>(intRes).items ?? [];
    templates.value = unwrapWorld<{ items?: SourceTemplateItem[] }>(tplRes).items ?? [];
  } finally {
    loading.value = false;
  }
}

function applySourceTemplate(tpl: SourceTemplateItem) {
  activeTemplate.value = tpl;
  sourceForm.source_kind = tpl.source_kind || "rss";
  sourceForm.name = tpl.default_name || tpl.title;
  const def = tpl.default_config || {};
  sourceForm.url = String(def.url || def.feed_url || "");
  sourceForm.mid = String(def.mid || def.uid || "");
  pushToast(`已套用模板「${tpl.title}」，按需补全参数即可添加`, "info");
}

async function addSource() {
  if (!sourceForm.name.trim()) return;
  const cfg: Record<string, unknown> = { ...(activeTemplate.value?.default_config || {}) };
  if (sourceForm.url.trim()) cfg.url = sourceForm.url.trim();
  if (sourceForm.mid.trim()) cfg.mid = sourceForm.mid.trim();
  try {
    await apiPost(`${props.apiPrefix}/horizons/sources`, {
      persona_id: props.personaId,
      action: "add",
      source_kind: sourceForm.source_kind,
      provider_id: activeTemplate.value?.provider_id || undefined,
      name: sourceForm.name.trim(),
      config: cfg,
    });
    sourceForm.name = "";
    sourceForm.url = "";
    sourceForm.mid = "";
    activeTemplate.value = null;
    sourceDrawerOpen.value = false;
    pushToast("已添加见闻订阅源", "success");
    await loadAll();
  } catch (err) {
    pushToast(`添加失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function mutateSource(sourceId: string, action: "toggle" | "delete" | "poll", enabled?: boolean) {
  if (action === "delete") {
    const ok = await confirmAction({
      title: "删除见闻订阅源",
      target: sourceId,
      message: "确定删除该订阅源吗？已沉淀的阅读笔记不受影响。",
      confirmLabel: "确认删除",
      danger: true,
    });
    if (!ok) return;
  }
  try {
    await apiPost(`${props.apiPrefix}/horizons/sources`, {
      persona_id: props.personaId,
      action,
      source_id: sourceId || undefined,
      enabled,
    });
    if (action === "delete") void logAudit("world", "delete_horizon_source", { source_id: sourceId });
    pushToast(action === "poll" ? "已完成全部源轮询" : "订阅源已更新", "success");
    await loadAll();
  } catch (err) {
    pushToast(`操作失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function uploadBookFile(ev: Event) {
  const file = (ev.target as HTMLInputElement).files?.[0];
  if (!file) return;
  try {
    const reader = new FileReader();
    const b64 = await new Promise<string>((resolve, reject) => {
      reader.onload = () => {
        const res = String(reader.result || "");
        const idx = res.indexOf(",");
        resolve(idx >= 0 ? res.slice(idx + 1) : res);
      };
      reader.onerror = () => reject(reader.error || new Error("读取电子书失败"));
      reader.readAsDataURL(file);
    });
    await apiPost(`${props.apiPrefix}/horizons/bookshelf`, {
      persona_id: props.personaId,
      action: "upload",
      filename: file.name,
      content_base64: b64,
    });
    pushToast(`已上传电子书：${file.name}`, "success");
    await loadAll();
  } catch (err) {
    pushToast(`上传失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function openBookReader(bk: BookItem) {
  const bid = bk.book_id || bk.id || "";
  if (!bid) return;
  readerBookId.value = bid;
  readerTitle.value = bk.title || bk.filename || bid;
  readerOpen.value = true;
  try {
    const res = await apiGet(`${props.apiPrefix}/horizons/bookshelf/chapters`, { book_id: bid });
    const data = unwrapWorld<{ chapters_meta?: typeof readerChapters.value; current_chapter?: number }>(res);
    readerChapters.value = data.chapters_meta ?? [];
    await loadChapter(data.current_chapter ?? 0);
  } catch (err) {
    pushToast(`加载章节目录失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function loadChapter(idx: number) {
  readerChapterIdx.value = idx;
  try {
    const res = await apiGet(`${props.apiPrefix}/horizons/bookshelf/chapter`, {
      book_id: readerBookId.value,
      index: idx,
    });
    readerText.value = unwrapWorld<{ text?: string }>(res).text ?? "";
  } catch {
    readerText.value = "未能读取该章节正文。";
  }
}

async function bookAction(bookId: string, action: "read_next" | "delete" | "update_progress", chapterIndex?: number) {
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
    if (!ok) return;
  }
  try {
    await apiPost(`${props.apiPrefix}/horizons/bookshelf`, {
      persona_id: props.personaId,
      action,
      book_id: bookId,
      chapter_index: chapterIndex,
    });
    if (action === "delete") void logAudit("world", "delete_book", { book_id: bookId });
    pushToast(action === "read_next" ? "已推进阅读下一章" : "书架已更新", "success");
    await loadAll();
  } catch (err) {
    pushToast(`操作失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function actCandidate(cid: string, action: "read_now" | "dismiss" | "restore" | "delete") {
  if (action === "delete") {
    const ok = await confirmAction({
      title: "删除待读候选条目",
      target: cid,
      message: "确定永久删除这条待读候选吗？",
      confirmLabel: "确认删除",
      danger: true,
    });
    if (!ok) return;
  }
  try {
    await apiPost(`${props.apiPrefix}/horizons/candidates`, {
      persona_id: props.personaId,
      action,
      candidate_id: cid,
    });
    pushToast("候选条目已更新", "success");
    await loadAll();
  } catch (err) {
    pushToast(`操作失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function addClipping() {
  if (!clipForm.title.trim() || !clipForm.text.trim()) return;
  try {
    await apiPost(`${props.apiPrefix}/horizons/clippings`, {
      persona_id: props.personaId,
      title: clipForm.title.trim(),
      text: clipForm.text.trim(),
      url: clipForm.url.trim(),
    });
    clipForm.title = "";
    clipForm.text = "";
    clipForm.url = "";
    clipDrawerOpen.value = false;
    pushToast("剪报已加入待读队列", "success");
    await loadAll();
  } catch (err) {
    pushToast(`添加失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function actNote(noteId: string, action: "review" | "delete" | "read_now", state?: string) {
  if (action === "delete") {
    const ok = await confirmAction({
      title: "删除深度阅读笔记",
      target: noteId,
      message: "确定永久删除这条阅读笔记吗？",
      confirmLabel: "确认删除",
      danger: true,
    });
    if (!ok) return;
  }
  try {
    await apiPost(`${props.apiPrefix}/horizons/notes`, {
      persona_id: props.personaId,
      action,
      note_id: noteId || undefined,
      state,
      force: true,
    });
    pushToast(action === "read_now" ? "已完成空闲深度阅读" : "笔记状态已更新", "success");
    await loadAll();
  } catch (err) {
    pushToast(`操作失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function mutateInterest(action: "upsert" | "boost" | "delete", item?: InterestItem) {
  if (action === "delete") {
    const ok = await confirmAction({
      title: "删除兴趣主题",
      target: item?.topic || "",
      message: `确定移除兴趣主题「${item?.topic || ""}」吗？`,
      confirmLabel: "确认删除",
      danger: true,
    });
    if (!ok) return;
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
    if (action === "upsert") interestForm.topic = "";
    pushToast("兴趣主题已更新", "success");
    await loadAll();
  } catch (err) {
    pushToast(`操作失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function mutateDiscussion(action: "create" | "update" | "delete", item?: DiscussionItem, status?: string) {
  if (action === "delete") {
    const ok = await confirmAction({
      title: "删除群聊讨论话题",
      target: item?.topic || "",
      message: `确定删除话题「${item?.topic || ""}」吗？`,
      confirmLabel: "确认删除",
      danger: true,
    });
    if (!ok) return;
  }
  try {
    await apiPost(`${props.apiPrefix}/horizons/discussions`, {
      persona_id: props.personaId,
      action,
      topic_id: item?.topic_id,
      group_id: discussionForm.group_id.trim(),
      topic: discussionForm.topic.trim(),
      question: discussionForm.question.trim(),
      status,
    });
    if (action === "create") {
      discussionForm.topic = "";
      discussionForm.question = "";
    }
    pushToast("讨论话题已更新", "success");
    await loadAll();
  } catch (err) {
    pushToast(`操作失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

watch(() => props.personaId, loadAll);
onMounted(loadAll);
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
            <button class="btn btn-sm" @click="mutateSource('', 'poll')">轮询全部</button>
            <button class="btn btn-sm" @click="actNote('', 'read_now')">立即深读</button>
            <button class="btn btn-sm btn-primary" @click="sourceDrawerOpen = true">+ 添加订阅源</button>
          </div>
        </div>

        <div v-if="sources.length" class="stack" style="gap: 8px">
          <article v-for="s in sources" :key="s.source_id" class="card-subtle row-between">
            <div>
              <div class="row">
                <strong>{{ s.name || s.source_id }}</strong>
                <span class="badge badge-info">{{ SOURCE_LABELS[s.source_kind] || s.source_kind }}</span>
              </div>
              <div class="mono muted" style="font-size: 11px">{{ s.provider_id }}</div>
            </div>
            <div class="row">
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
              <strong>{{ bk.title || bk.filename }}</strong>
              <div class="row">
                <button class="btn btn-sm" @click="openBookReader(bk)">阅读章节</button>
                <button class="btn btn-sm btn-primary" @click="bookAction(bk.book_id || bk.id || '', 'read_next')">深读下章</button>
                <button class="btn btn-sm btn-danger" @click="bookAction(bk.book_id || bk.id || '', 'delete')">删</button>
              </div>
            </div>
            <div class="progress-track">
              <div
                class="progress-fill is-terracotta"
                :style="{ width: `${Math.min(100, Math.round((bk.progress ?? 0) * ((bk.progress ?? 0) <= 1 ? 100 : 1)))}%` }"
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
        <h3 class="card-title">待读候选队列（{{ candidates.length }}）</h3>
        <div v-if="candidates.length" class="stack" style="gap: 8px; max-height: 360px; overflow-y: auto">
          <article v-for="c in candidates" :key="c.candidate_id" class="card-subtle stack" style="gap: 6px">
            <div class="row-between">
              <strong style="font-size: 13px">{{ c.title }}</strong>
              <span class="badge">{{ c.status }}</span>
            </div>
            <div class="row">
              <button class="btn btn-sm btn-primary" @click="actCandidate(c.candidate_id, 'read_now')">立即精读</button>
              <button class="btn btn-sm" @click="actCandidate(c.candidate_id, c.status === 'skipped' ? 'restore' : 'dismiss')">
                {{ c.status === "skipped" ? "恢复" : "跳过" }}
              </button>
              <button class="btn btn-sm btn-danger" @click="actCandidate(c.candidate_id, 'delete')">删</button>
            </div>
          </article>
        </div>
        <div v-else class="empty-state">暂无待读候选条目。</div>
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
            <p class="muted" style="margin: 0; font-size: 12.5px">{{ n.reflection || n.digest }}</p>
            <div class="row">
              <button class="btn btn-sm btn-primary" @click="actNote(n.note_id, 'review', 'approved')">通过</button>
              <button class="btn btn-sm" @click="actNote(n.note_id, 'review', 'held')">暂留</button>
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
            <input v-model="discussionForm.group_id" class="input" placeholder="群号（留空全局）" />
            <input v-model="discussionForm.topic" class="input" placeholder="新话题名称" required />
          </div>
          <div class="row">
            <input v-model="discussionForm.question" class="input" style="flex: 1" placeholder="引子提问（可选）" />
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
        <button class="btn btn-sm btn-primary" @click="bookAction(readerBookId, 'update_progress', readerChapterIdx)">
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
          <select v-model="sourceForm.source_kind" class="select">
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
          <span class="field-label">RSS URL / 链接（可选）</span>
          <input v-model="sourceForm.url" class="input" placeholder="https://..." />
        </label>
        <label class="field">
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
