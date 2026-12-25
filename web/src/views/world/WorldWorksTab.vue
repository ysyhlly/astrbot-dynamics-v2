<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from "vue";
import { apiGet, apiPost, unwrapWorld } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import { downloadTextFile, logAudit } from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import BaseModal from "@/components/BaseModal.vue";
import BaseDrawer from "@/components/BaseDrawer.vue";

interface WorkChapter {
  index?: number;
  section?: number;
  title?: string;
  stage?: string;
  carrier_name?: string;
  note_id?: string;
  text: string;
  revised?: boolean;
  created_at?: string | number;
}

interface CreativeWork {
  project_id: string;
  revision?: number;
  title: string;
  outline?: string;
  concept?: string;
  stage?: string;
  status?: string;
  carrier_name?: string;
  total_chars?: number;
  target_parts?: number;
  excerpt?: string;
  chapters?: WorkChapter[];
  parts?: WorkChapter[];
}

interface CarrierNote {
  id: string;
  carrier?: string;
  carrier_name?: string;
  title?: string;
  text: string;
  created_at?: string | number;
}

interface WorksPayload {
  persona_id?: string;
  works_count?: number;
  projects?: CreativeWork[];
  works?: CreativeWork[];
  commitments?: CreativeWork[];
  carrier_notes?: CarrierNote[];
}

const props = defineProps<{
  apiPrefix: string;
  personaId: string;
}>();

const emit = defineEmits<{ changed: [] }>();

const loading = ref(false);
const data = ref<WorksPayload>({});

// Editorial Book Reader Modal
const readerOpen = ref(false);
const activeWork = ref<CreativeWork | null>(null);
const chapterEditorOpen = ref(false);
const chapterBusy = ref(false);
const chapterDraft = reactive({ title: "", text: "", section: 1 });
const chapterChars = computed(() => Array.from(chapterDraft.text).length);
const chapterError = computed(() => {
  if (!chapterDraft.text.trim()) return "章节正文不能为空";
  return chapterChars.value > 1000 ? "每节正文最多 1000 字，请分节保存" : "";
});

// Note Reader Modal
const noteModalOpen = ref(false);
const activeNote = ref<CarrierNote | null>(null);

// New Story Drawer
const createDrawerOpen = ref(false);
const createBusy = ref(false);
const newWorkForm = reactive({ title: "", outline: "", target_parts: 3 });

const works = computed(() => data.value.projects ?? data.value.works ?? []);
const carrierNotes = computed(() => data.value.carrier_notes ?? []);
const commitments = computed(() => data.value.commitments ?? []);

const STAGE_META: Record<string, { label: string; cls: string }> = {
  completed: { label: "已定稿", cls: "badge-accent" },
  finished: { label: "已完结", cls: "badge-accent" },
  revision: { label: "修订中", cls: "badge-terracotta" },
  draft: { label: "初稿中", cls: "badge-info" },
  drafting: { label: "撰写中", cls: "badge-info" },
  concept: { label: "构思中", cls: "badge-warn" },
  note: { label: "随笔手稿", cls: "" },
  commitment: { label: "约定立项", cls: "badge-warn" },
};

function stageBadge(stage?: string): { label: string; cls: string } {
  const k = (stage || "").toLowerCase();
  return STAGE_META[k] || { label: stage || "创作中", cls: "badge-info" };
}

function workChapters(w: CreativeWork): WorkChapter[] {
  return w.chapters?.length ? w.chapters : w.parts ?? [];
}

function workCharCount(w: CreativeWork): number {
  if (w.total_chars != null) return w.total_chars;
  return workChapters(w).reduce((sum, c) => sum + Array.from(c.text || "").length, 0);
}

function workExcerpt(w: CreativeWork): string {
  if (w.excerpt) return w.excerpt;
  const first = workChapters(w).find((c) => c.text?.trim());
  const raw = first?.text || w.outline || w.concept || "点击翻阅完整作品与手稿章节。";
  return raw.length > 150 ? `${raw.slice(0, 150)}…` : raw;
}

function formatDate(v?: string | number): string {
  if (!v) return "";
  if (typeof v === "number") {
    try {
      return new Date(v * (v > 1e12 ? 1 : 1000)).toLocaleString("zh-CN", {
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
      });
    } catch {
      return String(v);
    }
  }
  return String(v).replace("T", " ").slice(0, 16);
}

async function loadWorks() {
  loading.value = true;
  try {
    const raw = await apiGet(`${props.apiPrefix}/works`, { persona_id: props.personaId });
    data.value = unwrapWorld<WorksPayload>(raw);
  } catch (err) {
    pushToast(`加载生活作品与手稿失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    loading.value = false;
  }
}

function openWorkReader(w: CreativeWork) {
  activeWork.value = w;
  const count = workChapters(w).length;
  chapterDraft.section = count + 1;
  chapterDraft.title = `第 ${count + 1} 节`;
  chapterDraft.text = "";
  chapterEditorOpen.value = false;
  readerOpen.value = true;
}

function exportWorkMarkdown(w: CreativeWork) {
  const chs = workChapters(w);
  const lines = [
    `# ${w.title}`,
    "",
    `> 状态：${stageBadge(w.stage || w.status).label}` +
      (w.carrier_name ? ` · 载体：${w.carrier_name}` : "") +
      ` · 共 ${chs.length} 段 / ${workCharCount(w)} 字`,
    "",
  ];
  if (w.outline || w.concept) {
    lines.push("## 构思与大纲", "", w.outline || w.concept || "", "");
  }
  chs.forEach((c, idx) => {
    lines.push(`## ${c.title || `第 ${c.section ?? idx + 1} 节`}${c.stage ? `（${stageBadge(c.stage).label}）` : ""}`);
    lines.push("", c.text || "", "");
  });
  const safeName = (w.title || w.project_id).replace(/[\\/:*?"<>|]/g, "_");
  downloadTextFile(`${safeName}.md`, lines.join("\n"), "text/markdown;charset=utf-8");
  pushToast(`已导出《${w.title}》Markdown 全文`, "success");
}

function exportNoteMarkdown(n: CarrierNote) {
  const title = n.title || `${n.carrier || n.carrier_name || "手稿"}_${n.id}`;
  const md = `# ${title}\n\n${n.text}\n`;
  downloadTextFile(`${title.replace(/[\\/:*?"<>|]/g, "_")}.md`, md, "text/markdown;charset=utf-8");
  pushToast(`已导出手稿《${title}》`, "success");
}

async function submitChapter(action: "write" | "revise" | "finish" | "delete") {
  const project = activeWork.value;
  if (!project || chapterBusy.value) return;
  const editing = action === "write" || action === "revise";
  if (editing && chapterError.value) {
    pushToast(chapterError.value, "error");
    return;
  }
  const { title, text, section } = chapterDraft;
  if (action === "revise" && (!Number.isInteger(section) || section < 1)) {
    pushToast("请选择要修订的节号", "error");
    return;
  }
  if (action === "delete") {
    const ok = await confirmAction({
      title: "删除创作作品",
      target: `《${project.title}》`,
      message: `确定永久删除作品《${project.title}》及其全部手稿章节吗？建议先导出 .md 备份。`,
      confirmLabel: "确认删除作品",
      danger: true,
      highDanger: true,
    });
    if (!ok) return;
  }
  chapterBusy.value = true;
  try {
    const raw = await apiPost(`${props.apiPrefix}/projects`, {
      persona_id: props.personaId,
      project_id: project.project_id,
      action,
      ...(editing ? { expected_revision: project.revision, title: title.trim(), text, section } : {}),
    });
    const updated = unwrapWorld<CreativeWork>(raw);
    if (editing) {
      const parts = updated?.parts ?? [];
      const saved = parts[action === "write" ? parts.length - 1 : section - 1];
      if (updated?.project_id !== project.project_id || saved?.text !== text) {
        throw new Error("保存结果与提交的正文不一致，已保留输入，请刷新核对");
      }
    }
    void logAudit("world", `work_${action}`, { project_id: project.project_id, title: project.title });
    pushToast(action === "delete" ? "已删除作品" : "作品已更新", "success");
    if (action === "delete" && activeWork.value === project) {
      readerOpen.value = false;
      activeWork.value = null;
    }
    await loadWorks();
    if (activeWork.value === project) {
      const refreshed = [...works.value, ...commitments.value].find(
        (x) => x.project_id === project.project_id,
      );
      if (refreshed) activeWork.value = refreshed;
      if (editing && chapterDraft.text === text && chapterDraft.section === section && chapterDraft.title === title) {
        chapterDraft.text = "";
        chapterEditorOpen.value = false;
      }
    }
    emit("changed");
  } catch (err) {
    pushToast(`更新作品失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    chapterBusy.value = false;
  }
}

async function createNewWork() {
  if (!newWorkForm.title.trim()) return;
  createBusy.value = true;
  try {
    await apiPost(`${props.apiPrefix}/projects`, {
      persona_id: props.personaId,
      action: "start",
      title: newWorkForm.title.trim(),
      outline: newWorkForm.outline.trim(),
      target_parts: newWorkForm.target_parts,
    });
    newWorkForm.title = "";
    newWorkForm.outline = "";
    createDrawerOpen.value = false;
    pushToast("已立项新生活作品", "success");
    await loadWorks();
    emit("changed");
  } catch (err) {
    pushToast(`立项失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    createBusy.value = false;
  }
}

watch(() => props.personaId, loadWorks);
onMounted(loadWorks);
</script>

<template>
  <div class="stack">
    <!-- Section 1: Editorial Book Showcase — Real Written Stories First -->
    <section class="card stack">
      <div class="row-between" style="flex-wrap: wrap; gap: 10px">
        <div>
          <div class="eyebrow">WRITTEN WORKS &amp; MANUSCRIPTS</div>
          <h3 class="card-title" style="margin-top: 2px">生活原创作品集（{{ works.length }} 部）</h3>
          <p class="card-desc">完整收录角色在日常生活中创作的短篇故事、构思、初稿与修订定稿，点击即可沉浸阅读全文。</p>
        </div>
        <div class="row">
          <button type="button" class="btn btn-sm btn-primary" @click="createDrawerOpen = true">
            <AppIcon name="sparkles" :size="13" /> 新建作品立项
          </button>
          <button type="button" class="btn btn-sm" :disabled="loading" @click="loadWorks">
            <AppIcon name="refresh" :size="13" />
          </button>
        </div>
      </div>

      <div v-if="loading && !works.length" class="grid-2">
        <div v-for="n in 2" :key="n" class="skeleton" style="height: 180px" />
      </div>

      <div v-else-if="works.length" class="grid-2" style="gap: 16px">
        <article
          v-for="w in works"
          :key="w.project_id"
          class="card-subtle stack"
          style="gap: 10px; padding: 18px 20px; border-left: 4px solid var(--ds-accent); cursor: pointer"
          @click="openWorkReader(w)"
        >
          <div class="row-between" style="align-items: flex-start; gap: 8px">
            <div>
              <div class="row" style="gap: 6px; flex-wrap: wrap">
                <span class="badge" :class="stageBadge(w.stage || w.status).cls">
                  {{ stageBadge(w.stage || w.status).label }}
                </span>
                <span v-if="w.carrier_name" class="badge badge-terracotta">
                  <AppIcon name="book" :size="11" /> {{ w.carrier_name }}
                </span>
              </div>
              <h4 style="margin: 8px 0 0; font-size: 18px; font-weight: 750; letter-spacing: -0.02em">
                《{{ w.title }}》
              </h4>
            </div>
            <div class="stack" style="align-items: flex-end; gap: 3px; flex: none">
              <span class="badge mono">{{ workChapters(w).length }} 节/稿</span>
              <span class="muted mono" style="font-size: 11px">{{ workCharCount(w).toLocaleString("zh-CN") }} 字</span>
            </div>
          </div>

          <p class="muted" style="margin: 0; font-size: 13px; line-height: 1.72">
            {{ workExcerpt(w) }}
          </p>

          <div class="row-between" style="padding-top: 8px; border-top: 1px solid var(--ds-border)" @click.stop>
            <span class="muted mono" style="font-size: 11px">{{ w.project_id }}</span>
            <div class="row">
              <button type="button" class="btn btn-sm" @click="exportWorkMarkdown(w)">
                <AppIcon name="download" :size="12" /> 导出 .md
              </button>
              <button type="button" class="btn btn-sm btn-primary" @click="openWorkReader(w)">
                <AppIcon name="book" :size="12" /> 阅读全文
              </button>
            </div>
          </div>
        </article>
      </div>
      <div v-else class="empty-state">
        <AppIcon name="book" :size="24" />
        <span>当前角色尚无已落笔的生活故事作品。</span>
      </div>
    </section>

    <!-- Section 2 & 3: Carrier Notes (随身素描本) + Chat Commitments -->
    <div class="grid-2" style="align-items: start">
      <section class="card stack">
        <div class="row-between">
          <div>
            <div class="eyebrow">SKETCHBOOK &amp; LOOSE MANUSCRIPTS</div>
            <h3 class="card-title" style="margin-top: 2px">随身素描本与零散手稿（{{ carrierNotes.length }}）</h3>
          </div>
          <span class="badge badge-terracotta">手记档案</span>
        </div>

        <div v-if="carrierNotes.length" class="stack" style="gap: 8px; max-height: 440px; overflow-y: auto">
          <article
            v-for="note in carrierNotes"
            :key="note.id"
            class="card-subtle stack"
            style="gap: 6px; cursor: pointer"
            @click="
              activeNote = note;
              noteModalOpen = true;
            "
          >
            <div class="row-between">
              <div class="row" style="gap: 6px">
                <strong style="font-size: 13.5px">{{ note.title || `手稿 #${note.id.slice(0, 8)}` }}</strong>
                <span v-if="note.carrier || note.carrier_name" class="badge badge-info">
                  {{ note.carrier || note.carrier_name }}
                </span>
              </div>
              <span class="muted mono" style="font-size: 11px">{{ (note.text || "").length }} 字</span>
            </div>
            <p class="muted" style="margin: 0; font-size: 12.5px; line-height: 1.6">
              {{ (note.text || "").length > 120 ? `${note.text.slice(0, 120)}…` : note.text }}
            </p>
          </article>
        </div>
        <div v-else class="empty-state">暂无零散手稿记录。</div>
      </section>

      <section class="card stack">
        <div class="row-between">
          <div>
            <div class="eyebrow">CHAT COMMITMENTS &amp; PLANS</div>
            <h3 class="card-title" style="margin-top: 2px">聊天约定与待写立项（{{ commitments.length }}）</h3>
          </div>
          <span class="badge">独立分区</span>
        </div>

        <div v-if="commitments.length" class="stack" style="gap: 8px; max-height: 440px; overflow-y: auto">
          <article v-for="c in commitments" :key="c.project_id" class="card-subtle stack" style="gap: 6px">
            <div class="row-between">
              <strong>{{ c.title }}</strong>
              <div class="row">
                <span class="badge badge-warn">{{ stageBadge(c.stage || c.status).label }}</span>
                <button type="button" class="btn btn-sm" @click="openWorkReader(c)">查看</button>
              </div>
            </div>
            <p v-if="c.outline" class="muted" style="margin: 0; font-size: 12.5px">{{ c.outline }}</p>
          </article>
        </div>
        <div v-else class="empty-state">暂无待履行的聊天约定。</div>
      </section>
    </div>

    <!-- Editorial Full-Text Story Book Reader Modal -->
    <BaseModal
      :open="readerOpen"
      :title="activeWork ? `《${activeWork.title}》` : '作品全文阅读'"
      :subtitle="
        activeWork
          ? `${stageBadge(activeWork.stage || activeWork.status).label}${activeWork.carrier_name ? ` · ${activeWork.carrier_name}` : ''} · 共 ${workChapters(activeWork).length} 节 / ${workCharCount(activeWork).toLocaleString('zh-CN')} 字`
          : ''
      "
      width="860px"
      @close="readerOpen = false"
    >
      <template v-if="activeWork">
        <div class="row-between" style="flex-wrap: wrap; gap: 8px">
          <div class="row" style="gap: 6px">
            <span class="badge" :class="stageBadge(activeWork.stage || activeWork.status).cls">
              {{ stageBadge(activeWork.stage || activeWork.status).label }}
            </span>
            <span v-if="activeWork.carrier_name" class="badge badge-terracotta">{{ activeWork.carrier_name }}</span>
          </div>
          <div class="row">
            <button type="button" class="btn btn-sm" @click="exportWorkMarkdown(activeWork)">
              <AppIcon name="download" :size="12" /> 导出 .md
            </button>
            <button type="button" class="btn btn-sm" @click="chapterEditorOpen = !chapterEditorOpen">
              <AppIcon name="sparkles" :size="12" /> {{ chapterEditorOpen ? "收起续写" : "续写 / 修订章节" }}
            </button>
            <button type="button" class="btn btn-sm btn-danger" :disabled="chapterBusy" @click="submitChapter('delete')">
              删除
            </button>
          </div>
        </div>

        <blockquote
          v-if="activeWork.outline || activeWork.concept"
          style="margin: 0; padding: 10px 14px; border-left: 3px solid var(--ds-terracotta); background: var(--ds-terracotta-soft); border-radius: 0 8px 8px 0; font-size: 13px; line-height: 1.65"
        >
          <strong>构思与大纲：</strong>{{ activeWork.outline || activeWork.concept }}
        </blockquote>

        <!-- Editorial Book Pages -->
        <div v-if="workChapters(activeWork).length" class="stack" style="gap: 14px">
          <article
            v-for="(ch, idx) in workChapters(activeWork)"
            :key="ch.note_id || idx"
            class="card-subtle stack"
            style="gap: 8px; padding: 16px 20px; background: var(--ds-surface)"
          >
            <div class="row-between" style="flex-wrap: wrap; gap: 6px">
              <div class="row" style="gap: 7px">
                <strong style="font-size: 14.5px">{{ ch.title || `第 ${ch.section ?? idx + 1} 节` }}</strong>
                <span v-if="ch.stage" class="badge" :class="stageBadge(ch.stage).cls">
                  {{ stageBadge(ch.stage).label }}
                </span>
                <span v-if="ch.carrier_name" class="badge">{{ ch.carrier_name }}</span>
                <span v-if="ch.revised" class="badge badge-info">已润色</span>
              </div>
              <span class="muted mono" style="font-size: 11px">
                {{ Array.from(ch.text || "").length }} 字
                <template v-if="ch.created_at"> · {{ formatDate(ch.created_at) }}</template>
              </span>
            </div>
            <div style="white-space: pre-wrap; line-height: 1.88; font-size: 14px; letter-spacing: 0.01em">
              {{ ch.text }}
            </div>
          </article>
        </div>
        <div v-else class="empty-state">该立项尚未撰写正文段落，可点击上方「续写 / 修订章节」开始执笔。</div>

        <!-- Inline Expandable Chapter Writer -->
        <div v-if="chapterEditorOpen" class="card-subtle stack" style="gap: 10px; border-color: var(--ds-accent)">
          <span class="field-label">续写或修订章节</span>
          <div class="grid-2">
            <input v-model="chapterDraft.title" class="input" placeholder="章节标题" />
            <input v-model.number="chapterDraft.section" type="number" step="1" min="1" class="input" placeholder="节号" />
          </div>
          <textarea v-model="chapterDraft.text" class="textarea" rows="6" placeholder="输入章节正文..." :aria-invalid="!!chapterError" />
          <span class="muted" aria-live="polite">
            {{ chapterChars }} / 1000 字
            <strong v-if="chapterDraft.text && chapterError" style="color: var(--ds-danger)">{{ chapterError }}</strong>
          </span>
          <div class="row">
            <button type="button" class="btn btn-sm btn-primary" :disabled="chapterBusy" @click="submitChapter('write')">
              写入新章节
            </button>
            <button type="button" class="btn btn-sm" :disabled="chapterBusy" @click="submitChapter('revise')">
              修订当前节
            </button>
            <button type="button" class="btn btn-sm" :disabled="chapterBusy" @click="submitChapter('finish')">
              标记完结
            </button>
          </div>
        </div>
      </template>
    </BaseModal>

    <!-- Single Carrier Note Full Reader Modal -->
    <BaseModal
      :open="noteModalOpen"
      :title="activeNote?.title || '随身素描本手稿'"
      :subtitle="activeNote?.carrier || activeNote?.carrier_name || ''"
      width="740px"
      @close="noteModalOpen = false"
    >
      <div
        v-if="activeNote"
        style="white-space: pre-wrap; line-height: 1.85; font-size: 14px; padding: 6px 2px"
      >
        {{ activeNote.text }}
      </div>
      <template #footer>
        <button v-if="activeNote" type="button" class="btn" @click="exportNoteMarkdown(activeNote)">
          <AppIcon name="download" :size="13" /> 导出 .md
        </button>
        <button type="button" class="btn btn-primary" @click="noteModalOpen = false">关闭</button>
      </template>
    </BaseModal>

    <!-- Create New Work Drawer -->
    <BaseDrawer
      :open="createDrawerOpen"
      title="新建生活创作立项"
      :subtitle="`作者人设：${personaId}`"
      @close="createDrawerOpen = false"
    >
      <form class="stack" style="gap: 12px" @submit.prevent="createNewWork">
        <label class="field">
          <span class="field-label">作品标题</span>
          <input v-model="newWorkForm.title" class="input" placeholder="如：雨夜里的旧电车" required />
        </label>
        <label class="field">
          <span class="field-label">目标章节数</span>
          <input v-model.number="newWorkForm.target_parts" type="number" step="1" min="1" max="30" class="input" />
        </label>
        <label class="field">
          <span class="field-label">构思与大纲（可选）</span>
          <textarea v-model="newWorkForm.outline" class="textarea" rows="5" />
        </label>
        <div class="row" style="justify-content: flex-end">
          <button type="button" class="btn" @click="createDrawerOpen = false">取消</button>
          <button type="submit" class="btn btn-primary" :disabled="createBusy">
            {{ createBusy ? "立项中..." : "确认立项" }}
          </button>
        </div>
      </form>
    </BaseDrawer>
  </div>
</template>
