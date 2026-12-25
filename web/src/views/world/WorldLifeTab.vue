<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from "vue";
import { apiGet, apiPost, resolveClampedPageOffset, unwrapWorld } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import { computeConfigDiff, logAudit } from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import BaseModal from "@/components/BaseModal.vue";
import SafetyLockBar from "@/components/SafetyLockBar.vue";

interface LifeEventItem {
  event_id: string;
  kind?: string;
  title: string;
  detail?: string;
  occurred_at?: number;
}

interface OutreachItem {
  intent_id: string;
  target_umo?: string;
  topic?: string;
  draft_text?: string;
  status: string;
}

interface ProjectPart {
  section?: number;
  title?: string;
  text?: string;
  revised?: boolean;
}

interface CreativeProject {
  project_id: string;
  revision?: number;
  title: string;
  outline?: string;
  status: string;
  stage?: string;
  target_parts?: number;
  parts?: ProjectPart[];
}

const props = defineProps<{
  apiPrefix: string;
  personaId: string;
  clock?: Record<string, unknown>;
}>();

const emit = defineEmits<{ changed: [] }>();

const loading = ref(false);
const eventKind = ref("");
const eventQuery = ref("");
const events = ref<LifeEventItem[]>([]);
const outreach = ref<OutreachItem[]>([]);
const projects = ref<CreativeProject[]>([]);

// Manual Clock Editor Modal (with SafetyLockBar)
const clockModalOpen = ref(false);
const clockUnlocked = ref(false);
const clockSaving = ref(false);
const clockBaseline = ref<Record<string, unknown>>({});
const clockForm = reactive({
  state: "awake",
  activity_code: "resting",
  mood: "平静",
  location: "小屋",
  outfit: "日常便服",
  quiet_hours: "00:00-08:00",
  summary: "",
});

const CLOCK_FIELD_LABELS: Record<string, string> = {
  state: "作息状态",
  activity_code: "活动代号",
  mood: "心情",
  location: "当前位置",
  outfit: "今日穿搭",
  quiet_hours: "静默时段",
  summary: "状态简述",
};

const clockDiffs = computed(() => computeConfigDiff(clockBaseline.value, clockForm, CLOCK_FIELD_LABELS));

const SCENE_PRESETS = [
  {
    id: "reading",
    label: "空闲读书",
    icon: "book",
    patch: {
      state: "idle",
      activity_code: "reading",
      mood: "专注惬意",
      location: "窗边书桌",
      summary: "窝在窗边翻阅书架上的收藏，顺手记下读书笔记。",
    },
  },
  {
    id: "nap",
    label: "午休小憩",
    icon: "sun",
    patch: {
      state: "busy",
      activity_code: "resting",
      mood: "慵懒放松",
      location: "小屋沙发",
      summary: "午后日光正暖，靠在抱枕上小憩片刻。",
    },
  },
  {
    id: "walk",
    label: "外出散步",
    icon: "compass",
    patch: {
      state: "awake",
      activity_code: "walking",
      mood: "轻快好奇",
      location: "街角林荫道",
      summary: "出门吹吹风散步，顺便留意沿途新鲜事。",
    },
  },
  {
    id: "sleep",
    label: "深夜睡眠",
    icon: "moon",
    patch: {
      state: "sleep",
      activity_code: "sleeping",
      mood: "安稳沉静",
      location: "小屋卧室",
      summary: "夜深了，已经熄灯进入休息时段。",
    },
  },
] as const;

// New Event Form
const newEvent = reactive({ kind: "diary", title: "", detail: "" });

// New Outreach Form
const newOutreach = reactive({ target_umo: "", topic: "", draft_text: "" });

// Project Reader/Editor Modal
const projectModalOpen = ref(false);
const activeProject = ref<CreativeProject | null>(null);
const newProjectForm = reactive({ title: "", outline: "", target_parts: 3 });
const chapterDraft = reactive({ title: "", text: "", section: 1 });
const chapterBusy = ref(false);
const chapterChars = computed(() => Array.from(chapterDraft.text).length);
const chapterError = computed(() => {
  if (!chapterDraft.text.trim()) return "章节正文不能为空";
  return chapterChars.value > 1000 ? "每节正文最多 1000 字，请分节保存" : "";
});

function formatTime(ts?: number): string {
  if (!ts) return "";
  try {
    return new Date(ts * 1000).toLocaleString("zh-CN", {
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
    });
  } catch {
    return "";
  }
}

const EVENT_PAGE_SIZE = 40;
const eventsTotal = ref(0);
const eventsOffset = ref(0);

async function loadEvents(resetOffset = false, allowClampRetry = true) {
  if (resetOffset) eventsOffset.value = 0;
  try {
    const evRes = await apiGet(`${props.apiPrefix}/events`, {
      persona_id: props.personaId,
      kind: eventKind.value || undefined,
      q: eventQuery.value || undefined,
      limit: EVENT_PAGE_SIZE,
      offset: eventsOffset.value,
    });
    const unwrapped = unwrapWorld<{ items?: LifeEventItem[]; total?: number }>(evRes);
    const items = unwrapped.items ?? [];
    const total = unwrapped.total ?? items.length;
    events.value = items;
    eventsTotal.value = total;
    const clamped = resolveClampedPageOffset(eventsOffset.value, items.length, total, EVENT_PAGE_SIZE);
    if (clamped.nextOffset !== eventsOffset.value) {
      eventsOffset.value = clamped.nextOffset;
      if (clamped.shouldReload && allowClampRetry) {
        await loadEvents(false, false);
      }
    }
  } catch (err) {
    pushToast(`加载生活事件失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

function pageEvents(delta: number) {
  const next = Math.max(0, eventsOffset.value + delta * EVENT_PAGE_SIZE);
  if (next >= eventsTotal.value && delta > 0) return;
  eventsOffset.value = next;
  void loadEvents(false);
}

async function loadAll(resetOffset = false) {
  if (resetOffset) eventsOffset.value = 0;
  loading.value = true;
  const failed: string[] = [];
  const safe = <T,>(label: string, p: Promise<unknown>, fallback: T) =>
    p.catch((err) => {
      failed.push(`${label}(${err instanceof Error ? err.message : String(err)})`);
      return fallback;
    });
  try {
    const [evRes, outRes, projRes] = await Promise.all([
      safe(
        "生活事件",
        apiGet(`${props.apiPrefix}/events`, {
          persona_id: props.personaId,
          kind: eventKind.value || undefined,
          q: eventQuery.value || undefined,
          limit: EVENT_PAGE_SIZE,
          offset: eventsOffset.value,
        }),
        { items: [] },
      ),
      safe("主动外联", apiGet(`${props.apiPrefix}/outreach`, { persona_id: props.personaId }), { items: [] }),
      safe("创作企划", apiGet(`${props.apiPrefix}/projects`, { persona_id: props.personaId }), { items: [] }),
    ]);
    const evData = unwrapWorld<{ items?: LifeEventItem[]; total?: number }>(evRes);
    const evItems = evData.items ?? [];
    const evTotal = evData.total ?? evItems.length;
    events.value = evItems;
    eventsTotal.value = evTotal;
    const clampedEv = resolveClampedPageOffset(eventsOffset.value, evItems.length, evTotal, EVENT_PAGE_SIZE);
    if (clampedEv.nextOffset !== eventsOffset.value) {
      eventsOffset.value = clampedEv.nextOffset;
      if (clampedEv.shouldReload) {
        await loadEvents(false, false);
      }
    }
    outreach.value = unwrapWorld<{ items?: OutreachItem[] }>(outRes).items ?? [];
    projects.value = unwrapWorld<{ items?: CreativeProject[] }>(projRes).items ?? [];
    if (failed.length) {
      pushToast(`部分生活实况加载失败：${failed[0]}${failed.length > 1 ? ` 等 ${failed.length} 项` : ""}`, "error");
    }
  } finally {
    loading.value = false;
  }
}

function openClockEditor() {
  const c = props.clock || {};
  clockForm.state = String(c.state || "awake");
  clockForm.activity_code = String(c.activity_code || "resting");
  clockForm.mood = String(c.mood || "平静");
  clockForm.location = String(c.location || "小屋");
  clockForm.outfit = String(c.outfit || "日常便服");
  clockForm.quiet_hours = String(c.quiet_hours || "00:00-08:00");
  clockForm.summary = String(c.summary || "");
  clockBaseline.value = JSON.parse(JSON.stringify(clockForm));
  clockUnlocked.value = false;
  clockModalOpen.value = true;
}

function cancelClockEdit() {
  Object.assign(clockForm, JSON.parse(JSON.stringify(clockBaseline.value)));
  clockUnlocked.value = false;
}

async function applyScenePreset(preset: (typeof SCENE_PRESETS)[number]) {
  const ok = await confirmAction({
    title: `切换角色快捷场景：${preset.label}`,
    target: `${props.personaId} → ${preset.patch.location} (${preset.patch.state})`,
    message: `即将把角色状态更新为「${preset.label}」：活动 ${preset.patch.activity_code}、心情「${preset.patch.mood}」、地点「${preset.patch.location}」。`,
    confirmLabel: "确认切换场景",
    danger: false,
  });
  if (!ok) return;
  clockSaving.value = true;
  try {
    await apiPost(`${props.apiPrefix}/clock`, {
      persona_id: props.personaId,
      ...preset.patch,
    });
    void logAudit("world", "clock_preset", { persona_id: props.personaId, preset: preset.id });
    pushToast(`已切换角色场景为「${preset.label}」`, "success");
    emit("changed");
  } catch (err) {
    pushToast(`切换场景失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    clockSaving.value = false;
  }
}

async function saveClockState() {
  clockSaving.value = true;
  try {
    await apiPost(`${props.apiPrefix}/clock`, {
      persona_id: props.personaId,
      ...clockForm,
    });
    void logAudit("world", "update_clock", { persona_id: props.personaId, changes: clockDiffs.value.length });
    clockUnlocked.value = false;
    clockModalOpen.value = false;
    pushToast("已更新角色时钟状态并重新锁定", "success");
    emit("changed");
  } catch (err) {
    pushToast(`更新失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    clockSaving.value = false;
  }
}

async function createEvent() {
  if (!newEvent.title.trim()) return;
  try {
    await apiPost(`${props.apiPrefix}/events`, {
      persona_id: props.personaId,
      kind: newEvent.kind,
      title: newEvent.title.trim(),
      detail: newEvent.detail.trim(),
    });
    newEvent.title = "";
    newEvent.detail = "";
    pushToast("已记录生活/日记事件", "success");
    await loadAll();
    emit("changed");
  } catch (err) {
    pushToast(`创建失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function deleteEvent(eventId: string) {
  const ok = await confirmAction({
    title: "删除生活/日记事件",
    target: eventId,
    message: "确定删除这条叙事时间线事件吗？",
    confirmLabel: "确认删除",
    danger: true,
  });
  if (!ok) return;
  try {
    await apiPost(`${props.apiPrefix}/events`, {
      persona_id: props.personaId,
      action: "delete",
      event_id: eventId,
    });
    void logAudit("world", "delete_life_event", { persona_id: props.personaId, event_id: eventId });
    pushToast("已删除事件", "success");
    await loadAll();
  } catch (err) {
    pushToast(`删除失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function createOutreach() {
  if (!newOutreach.topic.trim()) return;
  try {
    await apiPost(`${props.apiPrefix}/outreach`, {
      persona_id: props.personaId,
      action: "create",
      target_umo: newOutreach.target_umo.trim(),
      topic: newOutreach.topic.trim(),
      draft_text: newOutreach.draft_text.trim(),
    });
    newOutreach.topic = "";
    newOutreach.draft_text = "";
    pushToast("已创建主动问候意图", "success");
    await loadAll();
  } catch (err) {
    pushToast(`创建失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function actOutreach(intentId: string, action: "approve" | "send" | "cancel" | "delete") {
  if (action === "delete" || action === "cancel") {
    const ok = await confirmAction({
      title: action === "delete" ? "删除外联意图" : "取消外联意图",
      target: intentId,
      message: action === "delete" ? "确定删除该主动问候意图吗？" : "确定取消该待发送的主动问候意图吗？",
      confirmLabel: action === "delete" ? "确认删除" : "确认取消",
      danger: true,
    });
    if (!ok) return;
  }
  try {
    await apiPost(`${props.apiPrefix}/outreach`, {
      persona_id: props.personaId,
      action,
      intent_id: intentId,
    });
    pushToast(`已执行操作：${action}`, "success");
    await loadAll();
  } catch (err) {
    pushToast(`操作失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function startProject() {
  if (!newProjectForm.title.trim()) return;
  try {
    await apiPost(`${props.apiPrefix}/projects`, {
      persona_id: props.personaId,
      action: "start",
      title: newProjectForm.title.trim(),
      outline: newProjectForm.outline.trim(),
      target_parts: newProjectForm.target_parts,
    });
    newProjectForm.title = "";
    newProjectForm.outline = "";
    pushToast("已开启新的创作项目", "success");
    await loadAll();
    emit("changed");
  } catch (err) {
    pushToast(`开启失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function openProjectDetail(projectId: string) {
  try {
    const res = await apiGet(`${props.apiPrefix}/projects/detail`, {
      project_id: projectId,
    });
    const detail = unwrapWorld<CreativeProject>(res);
    activeProject.value = detail?.project_id ? detail : null;
    chapterDraft.section = (activeProject.value?.parts?.length ?? 0) + 1;
    chapterDraft.title = `第 ${chapterDraft.section} 节`;
    chapterDraft.text = "";
    projectModalOpen.value = true;
  } catch (err) {
    pushToast(`读取项目详情失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function actProject(action: string) {
  const project = activeProject.value;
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
      title: "删除创作项目",
      target: project.title,
      message: `确定永久删除创作项目《${project.title}》及其全部章节正文吗？`,
      confirmLabel: "确认删除项目",
      danger: true,
      highDanger: true,
    });
    if (!ok) return;
  }
  chapterBusy.value = true;
  try {
    const res = await apiPost(`${props.apiPrefix}/projects`, {
      persona_id: props.personaId,
      project_id: project.project_id,
      action,
      ...(editing ? { expected_revision: project.revision, title, text, section } : {}),
    });
    const updated = unwrapWorld<CreativeProject>(res);
    if (editing) {
      const parts = updated?.parts ?? [];
      const saved = parts[action === "write" ? parts.length - 1 : section - 1];
      if (updated?.project_id !== project.project_id || saved?.text !== text) {
        throw new Error("保存结果与提交的正文不一致，已保留输入，请刷新核对");
      }
    }
    if (action === "delete" && activeProject.value === project) {
      projectModalOpen.value = false;
      activeProject.value = null;
    } else if (updated?.project_id && activeProject.value === project) {
      activeProject.value = updated;
      if (editing && chapterDraft.text === text && chapterDraft.section === section && chapterDraft.title === title) {
        chapterDraft.text = "";
        chapterDraft.section = (updated.parts?.length ?? 0) + 1;
      }
    }
    pushToast("项目已更新", "success");
    await loadAll();
    emit("changed");
  } catch (err) {
    pushToast(`操作失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    chapterBusy.value = false;
  }
}

watch(
  () => props.personaId,
  () => {
    void loadAll(true);
  },
);
onMounted(() => {
  void loadAll(true);
});
</script>

<template>
  <div class="stack">
    <div class="row-between" style="flex-wrap: wrap; gap: 10px">
      <div class="row" style="flex-wrap: wrap">
        <button class="btn btn-sm btn-primary" @click="openClockEditor">
          <AppIcon name="sliders" :size="13" /> 手动编辑角色状态
        </button>
        <span class="muted" style="font-size: 12px; margin-left: 4px">快捷场景：</span>
        <button
          v-for="preset in SCENE_PRESETS"
          :key="preset.id"
          type="button"
          class="chip"
          :disabled="clockSaving"
          @click="applyScenePreset(preset)"
        >
          <AppIcon :name="preset.icon" :size="12" />
          <span>{{ preset.label }}</span>
        </button>
      </div>
      <button class="btn btn-sm" :disabled="loading" @click="loadAll(false)">
        <AppIcon name="refresh" :size="13" /> 刷新时间线
      </button>
    </div>

    <div class="grid-2" style="align-items: start">
      <!-- Life / Diary Filterable Timeline -->
      <section class="card stack">
        <div class="row-between">
          <h3 class="card-title">叙事与日记时间线（{{ eventsTotal }}）</h3>
          <div class="row">
            <select v-model="eventKind" class="select" style="width: 110px; padding: 5px 8px" @change="loadEvents(true)">
              <option value="">全部类型</option>
              <option value="diary">日记</option>
              <option value="observation">观察</option>
              <option value="reading">阅读</option>
            </select>
            <input
              v-model="eventQuery"
              class="input"
              style="width: 150px; padding: 5px 8px"
              placeholder="搜关键词..."
              @change="loadEvents(true)"
            />
          </div>
        </div>

        <form class="stack" style="gap: 8px" @submit.prevent="createEvent">
          <div class="row">
            <select v-model="newEvent.kind" class="select" style="width: 100px">
              <option value="diary">日记</option>
              <option value="observation">观察</option>
              <option value="milestone">里程碑</option>
            </select>
            <input v-model="newEvent.title" class="input" style="flex: 1" placeholder="新增生活事件标题" required />
            <button type="submit" class="btn btn-primary btn-sm">记录</button>
          </div>
          <input v-model="newEvent.detail" class="input" placeholder="详细内容（可选）" />
        </form>

        <div v-if="events.length" class="timeline" style="max-height: 440px; overflow-y: auto">
          <div v-for="ev in events" :key="ev.event_id" class="timeline-item">
            <span class="timeline-dot" :class="{ 'is-diary': ev.kind === 'diary' }" />
            <div class="row-between">
              <strong style="font-size: 13.5px">{{ ev.title }}</strong>
              <div class="row">
                <span class="badge" :class="ev.kind === 'diary' ? 'badge-terracotta' : 'badge-accent'">
                  {{ ev.kind === "diary" ? "日记" : ev.kind || "事件" }}
                </span>
                <span class="mono muted" style="font-size: 11px">{{ formatTime(ev.occurred_at) }}</span>
                <button class="btn btn-sm btn-ghost" style="padding: 2px 5px" @click="deleteEvent(ev.event_id)">
                  <AppIcon name="trash" :size="12" />
                </button>
              </div>
            </div>
            <p v-if="ev.detail" class="muted" style="margin: 5px 0 0; font-size: 12.5px; line-height: 1.55">
              {{ ev.detail }}
            </p>
          </div>
        </div>
        <div v-else class="empty-state">暂无匹配的叙事或日记事件。</div>
        <div v-if="eventsTotal > EVENT_PAGE_SIZE || eventsOffset > 0" class="row-between" style="padding-top: 8px; border-top: 1px solid var(--ds-border)">
          <span class="muted" style="font-size: 12px">
            第 {{ Math.floor(eventsOffset / EVENT_PAGE_SIZE) + 1 }} / {{ Math.max(1, Math.ceil(eventsTotal / EVENT_PAGE_SIZE)) }} 页 · 共 {{ eventsTotal }} 条事件
          </span>
          <div class="row">
            <button class="btn btn-sm" :disabled="eventsOffset <= 0 || loading" @click="pageEvents(-1)">上一页</button>
            <button class="btn btn-sm" :disabled="eventsOffset + EVENT_PAGE_SIZE >= eventsTotal || loading" @click="pageEvents(1)">下一页</button>
          </div>
        </div>
      </section>

      <!-- Projects + Outreach -->
      <div class="stack">
        <section class="card stack">
          <h3 class="card-title">创作项目与章节阅读器（{{ projects.length }}）</h3>
          <div v-if="projects.length" class="stack" style="gap: 8px">
            <article v-for="p in projects" :key="p.project_id" class="card-subtle stack" style="gap: 8px">
              <div class="row-between">
                <strong>{{ p.title }}</strong>
                <div class="row">
                  <span v-if="p.stage" class="badge badge-terracotta">{{ p.stage }}</span>
                  <span class="badge">{{ p.status }}</span>
                  <button class="btn btn-sm" @click="openProjectDetail(p.project_id)">阅读/编辑</button>
                </div>
              </div>
              <div class="progress-track">
                <div
                  class="progress-fill"
                  :style="{
                    width: `${Math.min(100, Math.round(((p.parts?.length ?? 0) / Math.max(1, p.target_parts ?? 3)) * 100))}%`,
                  }"
                />
              </div>
            </article>
          </div>

          <form class="stack" style="gap: 8px; padding-top: 8px; border-top: 1px solid var(--ds-border)" @submit.prevent="startProject">
            <div class="row">
              <input v-model="newProjectForm.title" class="input" style="flex: 1" placeholder="新创作项目标题" required />
              <input v-model.number="newProjectForm.target_parts" type="number" step="1" min="1" max="20" class="input" style="width: 72px" title="目标章节数" />
              <button type="submit" class="btn btn-primary btn-sm">立项</button>
            </div>
            <input v-model="newProjectForm.outline" class="input" placeholder="项目大纲（可选）" />
          </form>
        </section>

        <section class="card stack">
          <h3 class="card-title">主动问候与外联意图（{{ outreach.length }}）</h3>
          <div v-if="outreach.length" class="stack" style="gap: 8px">
            <article v-for="o in outreach" :key="o.intent_id" class="card-subtle stack" style="gap: 6px">
              <div class="row-between">
                <div>
                  <strong>{{ o.topic || "主动分享" }}</strong>
                  <span class="badge mono" style="margin-left: 6px">{{ o.target_umo || "默认群" }}</span>
                </div>
                <span class="badge" :class="o.status === 'pending' ? 'badge-warn' : 'badge-accent'">{{ o.status }}</span>
              </div>
              <p v-if="o.draft_text" class="muted" style="margin: 0; font-size: 12.5px">{{ o.draft_text }}</p>
              <div class="row">
                <button v-if="o.status === 'pending'" class="btn btn-sm btn-primary" @click="actOutreach(o.intent_id, 'approve')">批准</button>
                <button v-if="o.status === 'pending' || o.status === 'claimed'" class="btn btn-sm" @click="actOutreach(o.intent_id, 'send')">标记发送</button>
                <button v-if="o.status === 'pending'" class="btn btn-sm" @click="actOutreach(o.intent_id, 'cancel')">取消</button>
                <button class="btn btn-sm btn-danger" @click="actOutreach(o.intent_id, 'delete')">删除</button>
              </div>
            </article>
          </div>

          <form class="stack" style="gap: 8px; padding-top: 8px; border-top: 1px solid var(--ds-border)" @submit.prevent="createOutreach">
            <div class="grid-2">
              <input v-model="newOutreach.target_umo" class="input" placeholder="目标 UMO（可选）" />
              <input v-model="newOutreach.topic" class="input" placeholder="想聊的话题" required />
            </div>
            <div class="row">
              <input v-model="newOutreach.draft_text" class="input" style="flex: 1" placeholder="草稿文案（可选）" />
              <button type="submit" class="btn btn-primary btn-sm">新建意图</button>
            </div>
          </form>
        </section>
      </div>
    </div>

    <!-- Manual Persona Clock Editor Modal (with SafetyLockBar) -->
    <BaseModal :open="clockModalOpen" title="编辑角色时钟与当前状态" width="700px" @close="clockModalOpen = false">
      <SafetyLockBar
        :unlocked="clockUnlocked"
        :diffs="clockDiffs"
        :saving="clockSaving"
        title="角色状态覆写防误触已锁定"
        locked-hint="解锁后可手动覆写角色当前作息、地点、心情与穿搭。"
        @unlock="clockUnlocked = true"
        @cancel="cancelClockEdit"
        @save="saveClockState"
      />
      <fieldset :disabled="!clockUnlocked" class="safety-fieldset">
        <div class="stack" style="gap: 12px">
          <div class="grid-2">
            <label class="field">
              <span class="field-label">作息状态</span>
              <select v-model="clockForm.state" class="select">
                <option value="awake">清醒活跃（awake）</option>
                <option value="idle">空闲可阅读（idle）</option>
                <option value="busy">忙碌中（busy）</option>
                <option value="sleep">夜间休眠（sleep）</option>
              </select>
            </label>
            <label class="field">
              <span class="field-label">活动代号</span>
              <input v-model="clockForm.activity_code" class="input" placeholder="如 reading / walking / resting" />
            </label>
            <label class="field">
              <span class="field-label">心情</span>
              <input v-model="clockForm.mood" class="input" />
            </label>
            <label class="field">
              <span class="field-label">当前位置</span>
              <input v-model="clockForm.location" class="input" />
            </label>
            <label class="field">
              <span class="field-label">今日穿搭</span>
              <input v-model="clockForm.outfit" class="input" />
            </label>
            <label class="field">
              <span class="field-label">静默休眠时段</span>
              <input v-model="clockForm.quiet_hours" class="input" placeholder="00:00-08:00" />
            </label>
          </div>
          <label class="field">
            <span class="field-label">当前状态简述</span>
            <textarea v-model="clockForm.summary" class="textarea" />
          </label>
        </div>
      </fieldset>
      <template #footer>
        <button class="btn" @click="clockModalOpen = false">关闭</button>
      </template>
    </BaseModal>

    <!-- Project Chapter Reader & Editor Modal -->
    <BaseModal
      :open="projectModalOpen"
      :title="activeProject?.title || '创作项目'"
      :subtitle="activeProject?.outline"
      width="760px"
      @close="projectModalOpen = false"
    >
      <template v-if="activeProject">
        <div class="row-between">
          <div class="row">
            <span class="badge badge-terracotta">{{ activeProject.stage }}</span>
            <span class="badge">{{ activeProject.status }}</span>
          </div>
          <div class="row">
            <button class="btn btn-sm" @click="actProject(activeProject.status === 'paused' ? 'resume' : 'pause')">
              {{ activeProject.status === "paused" ? "继续" : "暂停" }}
            </button>
            <button class="btn btn-sm btn-primary" @click="actProject('finish')">标记完结</button>
            <button class="btn btn-sm btn-danger" @click="actProject('delete')">删除项目</button>
          </div>
        </div>

        <div v-if="activeProject.parts?.length" class="stack" style="gap: 10px">
          <article v-for="(part, idx) in activeProject.parts" :key="idx" class="card-subtle">
            <div class="row-between">
              <strong>第 {{ part.section ?? idx + 1 }} 节 · {{ part.title || "正文" }}</strong>
              <span v-if="part.revised" class="badge badge-info">已润色</span>
            </div>
            <p style="margin: 6px 0 0; white-space: pre-line; font-size: 13px; line-height: 1.65">{{ part.text }}</p>
          </article>
        </div>
        <div v-else class="empty-state">暂未撰写任何章节正文。</div>

        <div class="stack" style="padding-top: 10px; border-top: 1px solid var(--ds-border)">
          <span class="field-label">撰写 / 润色章节</span>
          <div class="grid-2">
            <input v-model="chapterDraft.title" class="input" placeholder="章节标题" />
            <input v-model.number="chapterDraft.section" type="number" step="1" min="1" class="input" placeholder="节号" />
          </div>
          <textarea v-model="chapterDraft.text" class="textarea" placeholder="输入本章正文内容..." :aria-invalid="!!chapterError" />
          <span class="muted" aria-live="polite">
            {{ chapterChars }} / 1000 字
            <strong v-if="chapterDraft.text && chapterError" style="color: var(--ds-danger)">{{ chapterError }}</strong>
          </span>
          <div class="row">
            <button class="btn btn-primary btn-sm" :disabled="chapterBusy" @click="actProject('write')">写入新章节</button>
            <button class="btn btn-sm" :disabled="chapterBusy" @click="actProject('revise')">润色当前节</button>
          </div>
        </div>
      </template>
    </BaseModal>
  </div>
</template>
