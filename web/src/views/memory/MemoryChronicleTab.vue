<script setup lang="ts">
import { computed, onMounted, onScopeDispose, reactive, ref, watch } from "vue";
import { apiGet, apiPost } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import { downloadTextFile, logAudit } from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import BaseModal from "@/components/BaseModal.vue";

export interface ChronicleEvent {
  id: number;
  umo: string;
  kind: string;
  title: string;
  detail: string;
  importance: number;
  positive: boolean;
  risk: boolean;
  corroborated: boolean;
  status: string;
  event_at?: number;
  created_at?: number;
}

export interface ChronicleVolume {
  id: number;
  umo: string;
  volume_no?: number;
  title: string;
  style?: string;
  content?: string;
  event_ids?: number[];
  created_at?: number;
}

export interface BiographyRow {
  id?: number;
  umo?: string;
  member_id: string;
  member_name?: string;
  tier?: string;
  points?: number;
  event_count?: number;
  privacy_revision?: number;
  updated_at?: number;
  style?: string;
  content?: string;
  hidden?: boolean;
}

export interface CultureEntry {
  id: number;
  umo: string;
  name: string;
  kind: string;
  meaning: string;
  usage?: string;
  aliases?: string[];
  subjects?: string[];
  independent_count?: number;
  risk?: boolean;
  status: string;
}

export interface PrivacyHideRow {
  umo: string;
  target_type: "member" | "event" | "culture";
  target_id: string;
  actor?: string;
  note?: string;
  created_at?: number;
}

const props = defineProps<{
  apiPrefix: string;
  umo: string;
  availableUmos: string[];
}>();

const emit = defineEmits<{ changed: [] }>();

const EVENT_KIND_LABELS: Record<string, string> = {
  activity: "群活动",
  achievement: "里程碑成就",
  help: "互助协力",
  project: "共创项目",
  culture: "文化名场面",
  turning_point: "转折节点",
  dispute: "争议风波",
  discipline: "秩序管理",
};

const CULTURE_KIND_LABELS: Record<string, string> = {
  slang: "群黑话",
  meme: "经典群梗",
  nickname: "爱称外号",
  scene: "名场面",
};

const STYLE_LABELS: Record<string, string> = {
  official: "正史列传",
  gossip: "八卦闲聊",
  classical: "古雅文言",
};

const TARGET_TYPE_LABELS: Record<string, string> = {
  member: "成员",
  event: "群史事件",
  culture: "群文化词条",
};

const innerSection = ref<"volumes" | "events" | "biographies" | "culture" | "privacy">("volumes");

// Data lists
const volumes = ref<ChronicleVolume[]>([]);
const events = ref<ChronicleEvent[]>([]);
const biographies = ref<BiographyRow[]>([]);
const culture = ref<CultureEntry[]>([]);
const privacyItems = ref<PrivacyHideRow[]>([]);
const privacyRevision = ref(0);

// Filters
const eventStatusFilter = ref("admitted");
const cultureStatusFilter = ref("approved");
const cultureKindFilter = ref("");

// Volume compile & edit modals
const compileVolOpen = ref(false);
const compileVolBusy = ref(false);
const compileVolForm = reactive({ umo: "", title: "", style: "official", sinceDate: "" });

const volEditorOpen = ref(false);
const volEditorBusy = ref(false);
const volEditForm = reactive({ id: 0, title: "", style: "official", content: "" });

// Event create/edit modal
const eventModalOpen = ref(false);
const eventSaving = ref(false);
const editingEventId = ref<number | null>(null);
const eventForm = reactive({
  umo: "",
  kind: "activity",
  title: "",
  detail: "",
  importance: 2,
  positive: true,
  risk: false,
  corroborated: true,
  status: "admitted",
});

// Biography compile & edit modals
const bioCompileOpen = ref(false);
const bioCompileBusy = ref(false);
const bioCompileForm = reactive({ umo: "", member_id: "", member_name: "", style: "official", force: true });

const bioEditorOpen = ref(false);
const bioEditorBusy = ref(false);
const bioOriginal = ref<BiographyRow | null>(null);
const bioEditForm = reactive({ member_name: "", tier: "小记", style: "official", content: "" });
const bioStyleConflict = computed(() => {
  const source = bioOriginal.value;
  if (!source || (source.style || "official") === bioEditForm.style) return false;
  return biographies.value.some((row) => row.umo === source.umo && row.member_id === source.member_id
    && row.id !== source.id && (row.style || "official") === bioEditForm.style);
});

// Culture create/edit modal
const cultureModalOpen = ref(false);
const cultureSaving = ref(false);
const editingCultureId = ref<number | null>(null);
const cultureForm = reactive({
  umo: "",
  name: "",
  kind: "slang",
  meaning: "",
  usage: "",
  aliasesText: "",
  subjectsText: "",
  risk: false,
  status: "approved",
});

// Only the top-level selector can choose the privacy scope.
const privacyForm = reactive({
  target_type: "member" as "member" | "event" | "culture",
  target_id: "",
  note: "",
});
const privacyBusy = ref(false);
const privacyReady = ref(false);
const privacyGroup = computed(() => {
  const [instance, kind, ...room] = props.umo.split(":");
  return instance?.trim() && /^(groupmessage|group_message|guildmessage|group)$/i.test(kind)
    && room.join(":").trim() && props.availableUmos.includes(props.umo) ? props.umo : "";
});
const canWritePrivacy = computed(() => !!privacyGroup.value && privacyReady.value && !privacyBusy.value);
let scopeController = new AbortController();
onScopeDispose(() => scopeController.abort(), true);
const requests = { volumes: 0, events: 0, biographies: 0, culture: 0, privacy: 0 };
function beginRead(list: keyof typeof requests) {
  const signal = scopeController.signal;
  const id = ++requests[list];
  return () => !signal.aborted && requests[list] === id;
}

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

async function loadVolumes() {
  const current = beginRead("volumes");
  try {
    const res = await apiGet<{ items?: ChronicleVolume[] }>(`${props.apiPrefix}/chronicle/volumes`, {
      umo: props.umo || "",
      limit: 30,
    });
    if (!current()) return;
    volumes.value = (res?.items ?? []).filter(row => !props.umo || row.umo === props.umo);
  } catch (err) {
    if (!current()) return;
    pushToast(`加载卷宗失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function loadEvents() {
  const current = beginRead("events");
  try {
    const res = await apiGet<{ items?: ChronicleEvent[] }>(`${props.apiPrefix}/chronicle/events`, {
      umo: props.umo || "",
      status: eventStatusFilter.value || "all",
      limit: 100,
    });
    if (!current()) return;
    events.value = (res?.items ?? []).filter(row => !props.umo || row.umo === props.umo);
  } catch (err) {
    if (!current()) return;
    pushToast(`加载群史事件失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function loadBiographies() {
  const current = beginRead("biographies");
  try {
    const res = await apiGet<{ items?: BiographyRow[] }>(`${props.apiPrefix}/chronicle/biographies`, {
      umo: props.umo || "",
    });
    if (!current()) return;
    biographies.value = (res?.items ?? []).filter(row => !props.umo || row.umo === props.umo);
  } catch (err) {
    if (!current()) return;
    pushToast(`加载成员传记失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function loadCulture() {
  const current = beginRead("culture");
  try {
    const res = await apiGet<{ items?: CultureEntry[] }>(`${props.apiPrefix}/chronicle/culture`, {
      umo: props.umo || "",
      status: cultureStatusFilter.value || "all",
      kind: cultureKindFilter.value || undefined,
      limit: 100,
    });
    if (!current()) return;
    culture.value = (res?.items ?? []).filter(row => !props.umo || row.umo === props.umo);
  } catch (err) {
    if (!current()) return;
    pushToast(`加载群文化词典失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function loadPrivacy() {
  const current = beginRead("privacy");
  privacyReady.value = false;
  try {
    const res = await apiGet<{ umo?: string; privacy_revision: number; items?: PrivacyHideRow[] }>(
      `${props.apiPrefix}/chronicle/privacy`, { umo: props.umo }
    );
    if (!current()) return;
    if ((res?.umo != null && res.umo !== props.umo) ||
        !Number.isSafeInteger(res?.privacy_revision) || res.privacy_revision < 0) {
      throw Error("会话或隐私版本不匹配，请刷新");
    }
    privacyRevision.value = res.privacy_revision;
    privacyItems.value = (res.items ?? []).filter(row => !props.umo || row.umo === props.umo);
    privacyReady.value = true;
  } catch (err) {
    if (!current()) return;
    privacyItems.value = [];
    pushToast(`加载隐私名单失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function refreshAll() {
  await Promise.all([loadVolumes(), loadEvents(), loadBiographies(), loadCulture(), loadPrivacy()]);
}

// --- Volume actions ---
function openCompileVolume() {
  compileVolForm.umo = defaultUmo();
  compileVolForm.title = "";
  compileVolForm.style = "official";
  compileVolForm.sinceDate = "";
  compileVolOpen.value = true;
}

async function submitCompileVolume() {
  if (!compileVolForm.umo.trim()) {
    pushToast("请指定要编纂的会话 UMO", "error");
    return;
  }
  compileVolBusy.value = true;
  try {
    const since = compileVolForm.sinceDate
      ? Math.floor(new Date(compileVolForm.sinceDate).getTime() / 1000)
      : 0;
    await apiPost(`${props.apiPrefix}/chronicle/volumes/compile`, {
      umo: compileVolForm.umo.trim(),
      title: compileVolForm.title.trim() || undefined,
      style: compileVolForm.style,
      since: Number.isFinite(since) && since > 0 ? since : undefined,
    });
    pushToast("已编纂新的群聊纪事卷宗", "success");
    compileVolOpen.value = false;
    await loadVolumes();
    emit("changed");
  } catch (err) {
    pushToast(`编纂卷宗失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    compileVolBusy.value = false;
  }
}

function openVolumeEditor(v: ChronicleVolume) {
  volEditForm.id = v.id;
  volEditForm.title = v.title;
  volEditForm.style = v.style || "official";
  volEditForm.content = v.content || "";
  volEditorOpen.value = true;
}

async function saveVolumeEdit() {
  volEditorBusy.value = true;
  try {
    await apiPost(`${props.apiPrefix}/chronicle/volumes/update`, {
      volume_id: volEditForm.id,
      title: volEditForm.title.trim(),
      style: volEditForm.style,
      content: volEditForm.content,
    });
    pushToast(`已保存卷宗 #${volEditForm.id}`, "success");
    volEditorOpen.value = false;
    await loadVolumes();
  } catch (err) {
    pushToast(`保存卷宗失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    volEditorBusy.value = false;
  }
}

async function deleteVolume(v: ChronicleVolume) {
  const ok = await confirmAction({
    title: "删除群聊纪事卷宗",
    target: `《${v.title}》(#${v.id})`,
    message: `确定删除卷宗《${v.title}》吗？删除后无法恢复（原始事件仍保留）。`,
    confirmLabel: "确认删除",
    danger: true,
  });
  if (!ok) return;
  try {
    await apiPost(`${props.apiPrefix}/chronicle/volumes/delete`, { volume_id: v.id });
    void logAudit("memory", "delete_volume", { volume_id: v.id, title: v.title });
    pushToast(`已删除卷宗 #${v.id}`, "success");
    await loadVolumes();
    emit("changed");
  } catch (err) {
    pushToast(`删除卷宗失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function exportChronicleMarkdown(
  kind: "volume" | "biography",
  umo: string,
  id: string | number,
  style?: string,
) {
  try {
    const res = await apiGet<{ filename?: string; markdown?: string }>(
      `${props.apiPrefix}/chronicle/export`,
      {
        umo: umo || defaultUmo(),
        kind,
        id: String(id),
        style: style || undefined,
      },
    );
    const filename = res?.filename || `${kind}-${id}.md`;
    const markdown = res?.markdown || "";
    if (!markdown) {
      pushToast("暂无可导出的 Markdown 正文", "error");
      return;
    }
    downloadTextFile(filename, markdown, "text/markdown;charset=utf-8");
    pushToast(`已导出 Markdown：${filename}`, "success");
  } catch (err) {
    pushToast(`导出 Markdown 失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

// --- Event actions ---
function openCreateEvent() {
  editingEventId.value = null;
  eventForm.umo = defaultUmo();
  eventForm.kind = "activity";
  eventForm.title = "";
  eventForm.detail = "";
  eventForm.importance = 2;
  eventForm.positive = true;
  eventForm.risk = false;
  eventForm.corroborated = true;
  eventForm.status = "admitted";
  eventModalOpen.value = true;
}

function openEditEvent(e: ChronicleEvent) {
  editingEventId.value = e.id;
  eventForm.umo = e.umo;
  eventForm.kind = e.kind || "activity";
  eventForm.title = e.title;
  eventForm.detail = e.detail;
  eventForm.importance = e.importance ?? 1;
  eventForm.positive = !!e.positive;
  eventForm.risk = !!e.risk;
  eventForm.corroborated = !!e.corroborated;
  eventForm.status = e.status || "admitted";
  eventModalOpen.value = true;
}

async function saveEvent() {
  if (!eventForm.title.trim() || !eventForm.detail.trim()) {
    pushToast("请填写事件标题与详情", "error");
    return;
  }
  eventSaving.value = true;
  try {
    if (editingEventId.value == null) {
      if (!eventForm.umo.trim()) {
        pushToast("请填写会话 UMO", "error");
        return;
      }
      await apiPost(`${props.apiPrefix}/chronicle/events/create`, {
        umo: eventForm.umo.trim(),
        kind: eventForm.kind,
        title: eventForm.title.trim(),
        detail: eventForm.detail.trim(),
        importance: Number(eventForm.importance),
        positive: eventForm.positive,
        risk: eventForm.risk,
        corroborated: eventForm.corroborated,
        status: eventForm.status,
      });
      pushToast("已登记新的群史事件", "success");
    } else {
      await apiPost(`${props.apiPrefix}/chronicle/events/update`, {
        event_id: editingEventId.value,
        kind: eventForm.kind,
        title: eventForm.title.trim(),
        detail: eventForm.detail.trim(),
        importance: Number(eventForm.importance),
        positive: eventForm.positive,
        risk: eventForm.risk,
        corroborated: eventForm.corroborated,
        status: eventForm.status,
      });
      pushToast(`已更新群史事件 #${editingEventId.value}`, "success");
    }
    eventModalOpen.value = false;
    await loadEvents();
    emit("changed");
  } catch (err) {
    pushToast(`保存事件失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    eventSaving.value = false;
  }
}

async function setEventStatus(e: ChronicleEvent, status: string) {
  try {
    await apiPost(`${props.apiPrefix}/chronicle/events/update`, { event_id: e.id, status });
    pushToast(`事件 #${e.id} 已切换为 ${status}`, "success");
    await loadEvents();
    emit("changed");
  } catch (err) {
    pushToast(`更新状态失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function deleteEvent(e: ChronicleEvent) {
  const ok = await confirmAction({
    title: "永久删除群史事件",
    target: `《${e.title}》(#${e.id})`,
    message: `确定永久删除群史事件《${e.title}》吗？`,
    confirmLabel: "确认删除",
    danger: true,
  });
  if (!ok) return;
  try {
    await apiPost(`${props.apiPrefix}/chronicle/events/delete`, { event_id: e.id });
    void logAudit("memory", "delete_chronicle_event", { event_id: e.id, title: e.title });
    pushToast(`已删除事件 #${e.id}`, "success");
    await loadEvents();
    emit("changed");
  } catch (err) {
    pushToast(`删除事件失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

// --- Biography actions ---
function openCompileBio() {
  bioCompileForm.umo = defaultUmo();
  bioCompileForm.member_id = "";
  bioCompileForm.member_name = "";
  bioCompileForm.style = "official";
  bioCompileForm.force = true;
  bioCompileOpen.value = true;
}

async function submitCompileBio() {
  if (!bioCompileForm.umo.trim() || !bioCompileForm.member_id.trim()) {
    pushToast("请填写会话 UMO 和成员 ID", "error");
    return;
  }
  bioCompileBusy.value = true;
  try {
    await apiPost(`${props.apiPrefix}/chronicle/biographies/compile`, {
      umo: bioCompileForm.umo.trim(),
      member_id: bioCompileForm.member_id.trim(),
      member_name: bioCompileForm.member_name.trim() || undefined,
      style: bioCompileForm.style,
      force: bioCompileForm.force,
    });
    pushToast("已编纂成员人物传记", "success");
    bioCompileOpen.value = false;
    await loadBiographies();
    emit("changed");
  } catch (err) {
    pushToast(`编纂传记失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    bioCompileBusy.value = false;
  }
}

function openBioEditor(b: BiographyRow) {
  bioOriginal.value = { ...b };
  bioEditForm.member_name = b.member_name || b.member_id;
  bioEditForm.tier = b.tier || "小记";
  bioEditForm.style = b.style || "official";
  bioEditForm.content = b.content || "";
  bioEditorOpen.value = true;
}

async function saveBioEdit() {
  const original = bioOriginal.value;
  if (!original?.id || !original.umo || original.hidden) {
    pushToast("原传记标识缺失或不可见，请刷新列表。", "error");
    return;
  }
  if (bioStyleConflict.value) {
    pushToast("目标文风已有独立传记，请打开该版本单独编辑。", "error");
    return;
  }
  if (!bioEditForm.content.trim()) {
    pushToast("传记正文不能为空", "error");
    return;
  }
  bioEditorBusy.value = true;
  try {
    await apiPost(`${props.apiPrefix}/chronicle/biographies/update`, {
      biography_id: original.id,
      original_style: original.style || "official",
      updated_at: original.updated_at,
      privacy_revision: original.privacy_revision,
      umo: original.umo,
      member_id: original.member_id,
      member_name: bioEditForm.member_name,
      tier: bioEditForm.tier,
      style: bioEditForm.style,
      content: bioEditForm.content.trim(),
    });
    pushToast("已保存成员传记正文", "success");
    bioEditorOpen.value = false;
    await loadBiographies();
  } catch (err) {
    pushToast(`保存传记失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    bioEditorBusy.value = false;
  }
}

// --- Culture actions ---
function openCreateCulture() {
  editingCultureId.value = null;
  cultureForm.umo = defaultUmo();
  cultureForm.name = "";
  cultureForm.kind = "slang";
  cultureForm.meaning = "";
  cultureForm.usage = "";
  cultureForm.aliasesText = "";
  cultureForm.subjectsText = "";
  cultureForm.risk = false;
  cultureForm.status = "approved";
  cultureModalOpen.value = true;
}

function openEditCulture(c: CultureEntry) {
  editingCultureId.value = c.id;
  cultureForm.umo = c.umo;
  cultureForm.name = c.name;
  cultureForm.kind = c.kind || "slang";
  cultureForm.meaning = c.meaning;
  cultureForm.usage = c.usage || "";
  cultureForm.aliasesText = (c.aliases ?? []).join(", ");
  cultureForm.subjectsText = (c.subjects ?? []).join(", ");
  cultureForm.risk = !!c.risk;
  cultureForm.status = c.status || "approved";
  cultureModalOpen.value = true;
}

async function saveCulture() {
  if (!cultureForm.name.trim() || !cultureForm.meaning.trim()) {
    pushToast("请填写词条名称与释义", "error");
    return;
  }
  const aliases = cultureForm.aliasesText
    .split(/[,，]+/)
    .map((s) => s.trim())
    .filter(Boolean);
  const subjects = cultureForm.subjectsText
    .split(/[,，]+/)
    .map((s) => s.trim())
    .filter(Boolean);
  cultureSaving.value = true;
  try {
    if (editingCultureId.value == null) {
      if (!cultureForm.umo.trim()) {
        pushToast("请填写会话 UMO", "error");
        return;
      }
      await apiPost(`${props.apiPrefix}/chronicle/culture/create`, {
        umo: cultureForm.umo.trim(),
        name: cultureForm.name.trim(),
        kind: cultureForm.kind,
        meaning: cultureForm.meaning.trim(),
        usage: cultureForm.usage.trim(),
        aliases,
        subjects,
        risk: cultureForm.risk,
        status: cultureForm.status,
      });
      pushToast("已新增群文化词条", "success");
    } else {
      await apiPost(`${props.apiPrefix}/chronicle/culture/update`, {
        culture_id: editingCultureId.value,
        name: cultureForm.name.trim(),
        kind: cultureForm.kind,
        meaning: cultureForm.meaning.trim(),
        usage: cultureForm.usage.trim(),
        aliases,
        subjects,
        risk: cultureForm.risk,
        status: cultureForm.status,
      });
      pushToast(`已更新词条 #${editingCultureId.value}`, "success");
    }
    cultureModalOpen.value = false;
    await loadCulture();
    emit("changed");
  } catch (err) {
    pushToast(`保存词条失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    cultureSaving.value = false;
  }
}

async function setCultureStatus(c: CultureEntry, status: string) {
  try {
    await apiPost(`${props.apiPrefix}/chronicle/culture/update`, { culture_id: c.id, status });
    pushToast(`词条《${c.name}》已更新为 ${status}`, "success");
    await loadCulture();
    emit("changed");
  } catch (err) {
    pushToast(`操作失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function deleteCulture(c: CultureEntry) {
  const ok = await confirmAction({
    title: "删除群文化词条",
    target: `《${c.name}》(#${c.id})`,
    message: `确定删除词条《${c.name}》吗？`,
    confirmLabel: "确认删除",
    danger: true,
  });
  if (!ok) return;
  try {
    await apiPost(`${props.apiPrefix}/chronicle/culture/delete`, { culture_id: c.id });
    void logAudit("memory", "delete_culture", { culture_id: c.id, name: c.name });
    pushToast(`已删除词条《${c.name}》`, "success");
    await loadCulture();
    emit("changed");
  } catch (err) {
    pushToast(`删除词条失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

// --- Privacy Shield actions ---
async function setPrivacyHidden(
  umo: string,
  targetType: "member" | "event" | "culture",
  targetId: string,
  hidden: boolean,
  note = ""
) {
  if (!canWritePrivacy.value || !umo || umo !== privacyGroup.value || !targetId.trim()) {
    pushToast("请在顶部选定目标所在的群，等待隐私名单加载完成", "error");
    return false;
  }
  const signal = scopeController.signal;
  const revision = privacyRevision.value;
  const [instance, , ...group] = umo.split(":");
  const label = TARGET_TYPE_LABELS[targetType];
  privacyBusy.value = true;
  try {
    const ok = await confirmAction({
      title: hidden ? "加入群史隐私盾隐藏名单" : "从隐私盾恢复显示",
      target: `${umo} · ${label}编号 ${targetId} · 备注 ${note || "无"}`,
      message: `实例 ${instance} · 群 ${group.join(":")}\n` + (hidden
        ? "隐藏会立即生效，同时清理该群旧版传记和卷宗。"
        : "解除后将按当前权限恢复展示与召回，已清理的传记和卷宗需重新编纂。"),
      confirmLabel: hidden ? "确认隐藏" : "确认恢复",
      danger: hidden,
    }, signal);
    if (!ok || signal.aborted || privacyGroup.value !== umo || !privacyReady.value ||
        revision !== privacyRevision.value) return false;
    const result = await apiPost<{ umo: string; target_type: string; target_id: string; hidden: boolean }>(
      `${props.apiPrefix}/chronicle/privacy`, {
        umo, expected_umo: privacyGroup.value, expected_revision: revision,
        target_type: targetType, target_id: targetId, hidden, actor: "admin", note,
      }
    );
    if (result?.umo !== umo || result.target_type !== targetType || result.target_id !== targetId ||
        result.hidden !== hidden) throw Error("未收到目标的确认结果，请刷新核对");
    void logAudit("memory", hidden ? "privacy_hide" : "privacy_unhide", {
      umo, target_type: targetType, target_id: targetId,
    });
    if (signal.aborted) return false;
    pushToast(hidden ? "已加入隐私盾隐藏名单" : "已从隐私盾恢复显示", "success");
    volumes.value = [];
    biographies.value = [];
    events.value = [];
    culture.value = [];
    await Promise.all([loadPrivacy(), loadVolumes(), loadBiographies(), loadEvents(), loadCulture()]);
    if (signal.aborted) return false;
    emit("changed");
    return true;
  } catch (err) {
    if (!signal.aborted) {
      pushToast(`隐私设置失败：${err instanceof Error ? err.message : String(err)}`, "error");
      void loadPrivacy();
    }
    return false;
  } finally {
    if (!signal.aborted) privacyBusy.value = false;
  }
}

async function submitManualPrivacy() {
  const { target_type, target_id, note } = privacyForm;
  if (!target_id.trim()) {
    pushToast("请填写目标 ID", "error");
    return;
  }
  const signal = scopeController.signal;
  const saved = await setPrivacyHidden(privacyGroup.value, target_type, target_id.trim(), true, note.trim());
  if (saved && !signal.aborted && privacyForm.target_type === target_type &&
      privacyForm.target_id === target_id && privacyForm.note === note) {
    privacyForm.target_id = "";
    privacyForm.note = "";
  }
}

watch(
  [() => props.umo, () => props.apiPrefix],
  () => {
    scopeController.abort();
    scopeController = new AbortController();
    privacyBusy.value = false;
    privacyRevision.value = 0;
    privacyItems.value = [];
    Object.assign(privacyForm, { target_type: "member", target_id: "", note: "" });
    volumes.value = [];
    biographies.value = [];
    events.value = [];
    culture.value = [];
    bioEditorOpen.value = false;
    bioOriginal.value = null;
    void refreshAll();
  },
  { flush: "sync" }
);

onMounted(() => {
  void refreshAll();
});

const bioMemberFilter = ref("");
const bioMemberFilterName = ref("");

const filteredBiographies = computed(() => {
  const q = bioMemberFilter.value.trim().toLowerCase();
  if (!q) return biographies.value;
  return biographies.value.filter(
    (b) =>
      String(b.member_id || "").toLowerCase().includes(q) ||
      String(b.member_name || "").toLowerCase().includes(q),
  );
});

async function openBiographiesFor(memberId?: string, memberName?: string) {
  innerSection.value = "biographies";
  if (memberId) {
    bioMemberFilter.value = memberId;
    bioMemberFilterName.value = memberName || memberId;
    if (!biographies.value.length) {
      await loadBiographies();
    }
    const matched = biographies.value.some(
      (b) =>
        String(b.member_id || "").toLowerCase() === memberId.toLowerCase() ||
        String(b.member_name || "").toLowerCase() === String(memberName || "").toLowerCase(),
    );
    pushToast(
      matched
        ? `已筛选人物列传：${memberName || memberId}`
        : `已切换至人物列传并按「${memberName || memberId}」筛选（当前暂无对应传记）`,
      "info",
    );
  } else {
    bioMemberFilter.value = "";
    bioMemberFilterName.value = "";
  }
}

defineExpose({ refresh: refreshAll, openBiographiesFor });
</script>

<template>
  <div class="stack">
    <div class="row-between">
      <div class="chip-bar">
        <button class="chip" :class="{ active: innerSection === 'volumes' }" @click="innerSection = 'volumes'">
          <AppIcon name="book" :size="13" />
          <span>纪事卷宗（{{ volumes.length }}）</span>
        </button>
        <button class="chip" :class="{ active: innerSection === 'events' }" @click="innerSection = 'events'">
          <AppIcon name="flame" :size="13" />
          <span>群史事件（{{ events.length }}）</span>
        </button>
        <button class="chip" :class="{ active: innerSection === 'biographies' }" @click="innerSection = 'biographies'">
          <AppIcon name="users" :size="13" />
          <span>成员传记（{{ biographies.length }}）</span>
        </button>
        <button class="chip" :class="{ active: innerSection === 'culture' }" @click="innerSection = 'culture'">
          <AppIcon name="star" :size="13" />
          <span>群文化与梗（{{ culture.length }}）</span>
        </button>
        <button class="chip" :class="{ active: innerSection === 'privacy' }" @click="innerSection = 'privacy'">
          <AppIcon name="shield" :size="13" />
          <span>隐私盾（{{ privacyItems.length }}）</span>
        </button>
      </div>
      <div class="row">
        <button v-if="innerSection === 'volumes'" class="btn btn-sm btn-primary" @click="openCompileVolume">
          <AppIcon name="book" :size="13" /> 编纂新卷
        </button>
        <button v-if="innerSection === 'events'" class="btn btn-sm btn-primary" @click="openCreateEvent">
          <AppIcon name="sparkles" :size="13" /> 登记事件
        </button>
        <button v-if="innerSection === 'biographies'" class="btn btn-sm btn-primary" @click="openCompileBio">
          <AppIcon name="sparkles" :size="13" /> 编纂传记
        </button>
        <button v-if="innerSection === 'culture'" class="btn btn-sm btn-primary" @click="openCreateCulture">
          <AppIcon name="sparkles" :size="13" /> 新增词条
        </button>
      </div>
    </div>

    <!-- 1. Volumes -->
    <section v-if="innerSection === 'volumes'" class="card stack">
      <div v-if="volumes.length" class="grid-2">
        <article v-for="v in volumes" :key="v.id" class="card-subtle stack" style="gap: 8px">
          <div class="row-between">
            <strong style="font-size: 14.5px">{{ v.title }}</strong>
            <span class="badge badge-terracotta">第 {{ v.volume_no ?? v.id }} 卷</span>
          </div>
          <p class="muted" style="margin: 0; font-size: 13px; line-height: 1.65; white-space: pre-line">
            {{
              !v.content
                ? "暂无正文"
                : v.content.length <= 240
                  ? v.content
                  : `${v.content.slice(0, 240)}...`
            }}
          </p>
          <div class="row-between">
            <span class="mono muted" style="font-size: 11px">
              {{ STYLE_LABELS[v.style || "official"] || v.style }} · 收录 {{ v.event_ids?.length ?? 0 }} 条事件 · {{ v.umo }}
            </span>
            <div class="row">
              <button class="btn btn-sm" @click="exportChronicleMarkdown('volume', v.umo, v.id)">
                <AppIcon name="download" :size="12" /> 导出 .md
              </button>
              <button class="btn btn-sm" @click="openVolumeEditor(v)">阅读 / 编辑</button>
              <button class="btn btn-sm btn-danger" title="删除卷宗" @click="deleteVolume(v)">
                <AppIcon name="trash" :size="12" />
              </button>
            </div>
          </div>
        </article>
      </div>
      <div v-else class="empty-state">
        <AppIcon name="book" :size="24" />
        <span>暂无已编纂的群聊纪事卷宗，点击右上角即可按指定文风编纂新卷。</span>
      </div>
    </section>

    <!-- 2. Events -->
    <section v-else-if="innerSection === 'events'" class="card stack">
      <div class="card-header" style="margin-bottom: 0">
        <div>
          <h3 class="card-title">群史记事件簿</h3>
          <p class="card-desc">维护群聊大事件、里程碑与共创记录；高风险或争议事件可人工驳回或隐私屏蔽。</p>
        </div>
        <select v-model="eventStatusFilter" class="select" style="width: 135px" @change="loadEvents">
          <option value="admitted">已收录</option>
          <option value="pending">待审核</option>
          <option value="rejected">已驳回</option>
          <option value="archived">已归档</option>
          <option value="all">全部状态</option>
        </select>
      </div>

      <div v-if="events.length" class="stack" style="gap: 10px">
        <article v-for="e in events" :key="e.id" class="card-subtle stack" style="gap: 8px">
          <div class="row-between">
            <div class="row" style="flex-wrap: wrap">
              <span class="badge mono">#{{ e.id }}</span>
              <span class="badge badge-info">{{ EVENT_KIND_LABELS[e.kind] || e.kind }}</span>
              <span class="badge badge-terracotta">重要度 {{ "★".repeat(Math.max(1, Math.min(3, e.importance || 1))) }}</span>
              <span v-if="e.risk" class="badge badge-danger">风控标记</span>
              <span v-if="e.corroborated" class="badge badge-accent">多人佐证</span>
              <span class="badge mono muted">{{ e.umo }}</span>
            </div>
            <div class="row">
              <button v-if="e.status !== 'admitted'" class="btn btn-sm btn-primary" @click="setEventStatus(e, 'admitted')">
                收录
              </button>
              <button v-if="e.status === 'admitted'" class="btn btn-sm" @click="setEventStatus(e, 'archived')">
                归档
              </button>
              <button class="btn btn-sm" @click="openEditEvent(e)">编辑</button>
              <button class="btn btn-sm" title="加入隐私盾隐藏" :disabled="!canWritePrivacy || e.umo !== umo" @click="setPrivacyHidden(e.umo, 'event', String(e.id), true, e.title)">
                <AppIcon name="eye-off" :size="12" />
              </button>
              <button class="btn btn-sm btn-danger" title="永久删除" @click="deleteEvent(e)">
                <AppIcon name="trash" :size="12" />
              </button>
            </div>
          </div>
          <div style="font-weight: 650">{{ e.title }}</div>
          <p class="muted" style="margin: 0; font-size: 13px; line-height: 1.6; white-space: pre-wrap">{{ e.detail }}</p>
        </article>
      </div>
      <div v-else class="empty-state">
        <AppIcon name="flame" :size="24" />
        <span>当前筛选状态下暂无群史事件。</span>
      </div>
    </section>

    <!-- 3. Member Biographies -->
    <section v-else-if="innerSection === 'biographies'" class="card stack">
      <div class="card-header" style="margin-bottom: 0; flex-wrap: wrap; gap: 10px">
        <div>
          <h3 class="card-title">成员人物传记</h3>
          <p class="card-desc">根据群史事件活跃度与跨度自动分级为「小记 / 小传 / 列传」，支持自定义润色与一键隐私屏蔽。</p>
        </div>
        <div class="row" style="gap: 8px; flex-wrap: wrap">
          <input
            v-model="bioMemberFilter"
            type="text"
            class="input"
            style="width: 180px; padding: 5px 10px; font-size: 12.5px"
            placeholder="按成员名或 ID 筛选..."
            @input="bioMemberFilterName = ''"
          />
          <button
            v-if="bioMemberFilter"
            type="button"
            class="btn btn-sm"
            @click="
              bioMemberFilter = '';
              bioMemberFilterName = '';
            "
          >
            清除筛选
          </button>
          <span class="badge badge-accent">小记 / 小传 / 列传</span>
        </div>
      </div>

      <div v-if="filteredBiographies.length" class="grid-2">
        <article
          v-for="b in filteredBiographies"
          :key="`${b.umo}:${b.member_id}:${b.style}`"
          class="card-subtle stack"
          :style="
            bioMemberFilter && String(b.member_id) === bioMemberFilter
              ? 'gap: 8px; border-color: var(--ds-accent); background: var(--ds-accent-soft)'
              : 'gap: 8px'
          "
        >
          <div class="row-between" style="align-items: flex-start">
            <div class="row">
              <span class="avatar-sm">{{ monogram(b.member_name || b.member_id) }}</span>
              <div>
                <div class="row" style="gap: 6px">
                  <strong>{{ b.member_name || b.member_id }}</strong>
                  <span v-if="b.tier" class="badge badge-info">{{ b.tier }}</span>
                  <span v-if="b.style" class="badge">{{ STYLE_LABELS[b.style] || b.style }}</span>
                  <span v-if="b.hidden" class="badge badge-warn">已隐藏</span>
                </div>
                <div class="mono muted" style="font-size: 11px">
                  ID: {{ b.member_id }} · 事件 {{ b.event_count ?? 0 }} · 积分 {{ b.points ?? 0 }}
                </div>
              </div>
            </div>
            <div class="row">
              <button class="btn btn-sm" @click="exportChronicleMarkdown('biography', b.umo || '', b.id ?? b.member_id, b.style)">
                <AppIcon name="download" :size="12" /> 导出 .md
              </button>
              <button class="btn btn-sm" @click="openBioEditor(b)">阅读 / 编辑</button>
              <button
                class="btn btn-sm"
                :disabled="!canWritePrivacy || b.umo !== umo"
                @click="setPrivacyHidden(b.umo || '', 'member', b.member_id, !b.hidden, b.member_name || b.member_id)"
              >
                <AppIcon :name="b.hidden ? 'eye' : 'eye-off'" :size="12" />
                <span>{{ b.hidden ? "恢复" : "隐藏" }}</span>
              </button>
            </div>
          </div>
          <p class="muted" style="margin: 0; font-size: 12.5px; line-height: 1.6; white-space: pre-line">
            {{
              b.hidden
                ? "已按隐私盾设置隐藏，召回与对外展示均已屏蔽。"
                : (b.content || "").length > 220
                  ? `${(b.content || "").slice(0, 220)}...`
                  : b.content || "暂无正文"
            }}
          </p>
        </article>
      </div>
      <div v-else class="empty-state">
        <AppIcon name="users" :size="24" />
        <span>暂无已缓存的成员人物传记，点击右上角即可为指定群友编纂传记。</span>
      </div>
    </section>

    <!-- 4. Culture / Meme Dictionary -->
    <section v-else-if="innerSection === 'culture'" class="card stack">
      <div class="card-header" style="margin-bottom: 0">
        <div>
          <h3 class="card-title">群文化与梗词典</h3>
          <p class="card-desc">沉淀群内专属黑话、外号、经典梗与名场面，支持别名索引与独立复现次数统计。</p>
        </div>
        <div class="row">
          <select v-model="cultureKindFilter" class="select" style="width: 125px" @change="loadCulture">
            <option value="">全部分类</option>
            <option v-for="(label, key) in CULTURE_KIND_LABELS" :key="key" :value="key">{{ label }}</option>
          </select>
          <select v-model="cultureStatusFilter" class="select" style="width: 125px" @change="loadCulture">
            <option value="approved">已收录</option>
            <option value="pending">待审核</option>
            <option value="rejected">已驳回</option>
            <option value="all">全部状态</option>
          </select>
        </div>
      </div>

      <div v-if="culture.length" class="grid-2">
        <article v-for="c in culture" :key="c.id" class="card-subtle stack" style="gap: 8px">
          <div class="row-between">
            <div class="row" style="flex-wrap: wrap">
              <strong style="font-size: 14px">{{ c.name }}</strong>
              <span class="badge badge-terracotta">{{ CULTURE_KIND_LABELS[c.kind] || c.kind }}</span>
              <span v-if="c.risk" class="badge badge-danger">风控</span>
              <span class="badge mono">提及 ×{{ c.independent_count ?? 0 }}</span>
            </div>
            <div class="row">
              <button v-if="c.status !== 'approved'" class="btn btn-sm btn-primary" @click="setCultureStatus(c, 'approved')">
                通过
              </button>
              <button v-if="c.status === 'pending'" class="btn btn-sm btn-danger" @click="setCultureStatus(c, 'rejected')">
                驳回
              </button>
              <button class="btn btn-sm" @click="openEditCulture(c)">编辑</button>
              <button class="btn btn-sm" title="加入隐私盾" :disabled="!canWritePrivacy || c.umo !== umo" @click="setPrivacyHidden(c.umo, 'culture', String(c.id), true, c.name)">
                <AppIcon name="eye-off" :size="12" />
              </button>
              <button class="btn btn-sm btn-danger" title="删除词条" @click="deleteCulture(c)">
                <AppIcon name="trash" :size="12" />
              </button>
            </div>
          </div>
          <p class="muted" style="margin: 0; font-size: 13px; line-height: 1.55">{{ c.meaning }}</p>
          <div v-if="c.usage" style="font-size: 12px; color: var(--ds-muted)">用法示例：{{ c.usage }}</div>
          <div v-if="c.aliases?.length || c.subjects?.length" class="row" style="flex-wrap: wrap">
            <span v-for="a in c.aliases || []" :key="a" class="badge">别名：{{ a }}</span>
            <span v-for="s in c.subjects || []" :key="s" class="badge badge-info">{{ s }}</span>
          </div>
        </article>
      </div>
      <div v-else class="empty-state">
        <AppIcon name="star" :size="24" />
        <span>当前条件下暂无群文化词条。</span>
      </div>
    </section>

    <!-- 5. Privacy Shield -->
    <section v-else class="card stack">
      <div class="card-header" style="margin-bottom: 0">
        <div>
          <h3 class="card-title">群史隐私盾管理</h3>
          <p class="card-desc">即时隐藏指定成员、事件或文化词条并递增隐私版本号，被屏蔽对象不会再出现在传记、卷宗与召回结果中。</p>
        </div>
        <span v-if="privacyReady && privacyGroup" class="badge badge-info mono">隐私版本 rev.{{ privacyRevision }}</span>
      </div>

      <p v-if="!privacyGroup" class="muted">当前范围只读。请在顶部选择具体实例和群，再添加或解除隐藏。</p>
      <p v-else-if="!privacyReady" class="muted">隐私名单尚未就绪。如加载失败，请刷新后重试。</p>
      <form class="row" style="flex-wrap: wrap" @submit.prevent="submitManualPrivacy">
        <strong class="mono" style="overflow-wrap: anywhere">{{ privacyGroup || "未选择具体群" }}</strong>
        <select v-model="privacyForm.target_type" :disabled="!canWritePrivacy" class="select" style="width: 125px">
          <option value="member">成员 (member)</option>
          <option value="event">事件 (event)</option>
          <option value="culture">词条 (culture)</option>
        </select>
        <input v-model="privacyForm.target_id" :disabled="!canWritePrivacy" type="text" class="input mono" style="width: 150px" placeholder="目标 ID" />
        <input v-model="privacyForm.note" :disabled="!canWritePrivacy" type="text" class="input" style="flex: 1; min-width: 160px" placeholder="隐藏原因备注（可选）" />
        <button type="submit" class="btn btn-primary" :disabled="!canWritePrivacy || !privacyForm.target_id.trim()">
          <AppIcon name="eye-off" :size="13" /> 添加隐藏
        </button>
      </form>

      <div v-if="privacyItems.length" class="stack" style="gap: 8px">
        <article v-for="(p, idx) in privacyItems" :key="idx" class="card-subtle row-between">
          <div class="row" style="flex-wrap: wrap">
            <span class="badge badge-warn">{{ TARGET_TYPE_LABELS[p.target_type] || p.target_type }}</span>
            <strong class="mono">{{ p.target_id }}</strong>
            <span class="badge mono muted">{{ p.umo }}</span>
            <span v-if="p.note" class="muted" style="font-size: 12.5px">{{ p.note }}</span>
            <span v-if="p.created_at" class="muted" style="font-size: 11.5px">{{ formatTs(p.created_at) }}</span>
          </div>
          <button class="btn btn-sm" :disabled="!canWritePrivacy || p.umo !== umo" @click="setPrivacyHidden(p.umo, p.target_type, p.target_id, false, p.note)">
            <AppIcon name="eye" :size="12" /> 解除隐藏
          </button>
        </article>
      </div>
      <div v-else-if="privacyReady" class="empty-state">
        <AppIcon name="shield" :size="24" />
        <span>当前没有处于隐私隐藏状态的对象。</span>
      </div>
    </section>

    <datalist id="chronicle-umo-list">
      <option v-for="u in availableUmos" :key="u" :value="u" />
    </datalist>

    <!-- Compile Volume Modal -->
    <BaseModal :open="compileVolOpen" title="编纂新群聊纪事卷宗" @close="compileVolOpen = false">
      <div class="stack" style="gap: 12px">
        <div class="field">
          <label class="field-label">所属会话 (UMO)</label>
          <input v-model="compileVolForm.umo" list="chronicle-umo-list" type="text" class="input mono" />
        </div>
        <div class="field">
          <label class="field-label">卷宗标题（留空自动生成）</label>
          <input v-model="compileVolForm.title" type="text" class="input" placeholder="如：二零二六冬月群史实录" />
        </div>
        <div class="grid-2">
          <div class="field">
            <label class="field-label">编纂文风</label>
            <select v-model="compileVolForm.style" class="select">
              <option v-for="(label, key) in STYLE_LABELS" :key="key" :value="key">{{ label }}</option>
            </select>
          </div>
          <div class="field">
            <label class="field-label">起始日期（可选）</label>
            <input v-model="compileVolForm.sinceDate" type="date" class="input" />
          </div>
        </div>
      </div>
      <template #footer>
        <button class="btn" @click="compileVolOpen = false">取消</button>
        <button class="btn btn-primary" :disabled="compileVolBusy" @click="submitCompileVolume">
          {{ compileVolBusy ? "编纂中..." : "开始编纂" }}
        </button>
      </template>
    </BaseModal>

    <!-- Volume Reader/Editor Modal -->
    <BaseModal :open="volEditorOpen" :title="`卷宗阅读与编辑 #${volEditForm.id}`" width="760px" @close="volEditorOpen = false">
      <div class="stack" style="gap: 12px">
        <div class="grid-2">
          <div class="field">
            <label class="field-label">卷宗标题</label>
            <input v-model="volEditForm.title" type="text" class="input" />
          </div>
          <div class="field">
            <label class="field-label">文风标签</label>
            <select v-model="volEditForm.style" class="select">
              <option v-for="(label, key) in STYLE_LABELS" :key="key" :value="key">{{ label }}</option>
            </select>
          </div>
        </div>
        <div class="field">
          <label class="field-label">卷宗正文</label>
          <textarea v-model="volEditForm.content" class="textarea" rows="14" style="line-height: 1.7" />
        </div>
      </div>
      <template #footer>
        <button class="btn" @click="volEditorOpen = false">关闭</button>
        <button class="btn btn-primary" :disabled="volEditorBusy" @click="saveVolumeEdit">
          {{ volEditorBusy ? "保存中..." : "保存卷宗" }}
        </button>
      </template>
    </BaseModal>

    <!-- Event Create / Edit Modal -->
    <BaseModal
      :open="eventModalOpen"
      :title="editingEventId == null ? '手动登记群史事件' : `编辑群史事件 #${editingEventId}`"
      @close="eventModalOpen = false"
    >
      <div class="stack" style="gap: 12px">
        <div v-if="editingEventId == null" class="field">
          <label class="field-label">所属会话 (UMO)</label>
          <input v-model="eventForm.umo" list="chronicle-umo-list" type="text" class="input mono" />
        </div>
        <div class="grid-2">
          <div class="field">
            <label class="field-label">事件类型</label>
            <select v-model="eventForm.kind" class="select">
              <option v-for="(label, key) in EVENT_KIND_LABELS" :key="key" :value="key">{{ label }}</option>
            </select>
          </div>
          <div class="field">
            <label class="field-label">重要度 (1 ~ 3)</label>
            <input v-model.number="eventForm.importance" type="number" step="1" min="1" max="3" class="input" />
          </div>
        </div>
        <div class="field">
          <label class="field-label">事件标题</label>
          <input v-model="eventForm.title" type="text" class="input" maxlength="80" />
        </div>
        <div class="field">
          <label class="field-label">事件详情</label>
          <textarea v-model="eventForm.detail" class="textarea" rows="4" />
        </div>
        <div class="row" style="gap: 16px; flex-wrap: wrap">
          <select v-model="eventForm.status" class="select" style="width: 130px">
            <option value="admitted">已收录</option>
            <option value="pending">待审核</option>
            <option value="rejected">已驳回</option>
            <option value="archived">已归档</option>
          </select>
          <label class="row" style="font-size: 13px; cursor: pointer">
            <input v-model="eventForm.positive" type="checkbox" /> 积极正向
          </label>
          <label class="row" style="font-size: 13px; cursor: pointer">
            <input v-model="eventForm.corroborated" type="checkbox" /> 多人佐证
          </label>
          <label class="row" style="font-size: 13px; cursor: pointer">
            <input v-model="eventForm.risk" type="checkbox" /> 风控敏感
          </label>
        </div>
      </div>
      <template #footer>
        <button class="btn" @click="eventModalOpen = false">取消</button>
        <button class="btn btn-primary" :disabled="eventSaving" @click="saveEvent">
          {{ eventSaving ? "保存中..." : "保存事件" }}
        </button>
      </template>
    </BaseModal>

    <!-- Compile Biography Modal -->
    <BaseModal :open="bioCompileOpen" title="编纂成员人物传记" @close="bioCompileOpen = false">
      <div class="stack" style="gap: 12px">
        <div class="field">
          <label class="field-label">所属会话 (UMO)</label>
          <input v-model="bioCompileForm.umo" list="chronicle-umo-list" type="text" class="input mono" />
        </div>
        <div class="grid-2">
          <div class="field">
            <label class="field-label">成员 ID</label>
            <input v-model="bioCompileForm.member_id" type="text" class="input mono" placeholder="如 QQ/平台用户 ID" />
          </div>
          <div class="field">
            <label class="field-label">成员称呼（可选）</label>
            <input v-model="bioCompileForm.member_name" type="text" class="input" />
          </div>
        </div>
        <div class="grid-2">
          <div class="field">
            <label class="field-label">传记文风</label>
            <select v-model="bioCompileForm.style" class="select">
              <option v-for="(label, key) in STYLE_LABELS" :key="key" :value="key">{{ label }}</option>
            </select>
          </div>
          <label class="row" style="align-self: end; height: 36px; font-size: 13px; cursor: pointer">
            <input v-model="bioCompileForm.force" type="checkbox" /> 强制重新编纂覆盖缓存
          </label>
        </div>
      </div>
      <template #footer>
        <button class="btn" @click="bioCompileOpen = false">取消</button>
        <button class="btn btn-primary" :disabled="bioCompileBusy" @click="submitCompileBio">
          {{ bioCompileBusy ? "编纂中..." : "生成传记" }}
        </button>
      </template>
    </BaseModal>

    <!-- Biography Editor Modal -->
    <BaseModal :open="bioEditorOpen" :title="`编辑传记：${bioEditForm.member_name}`" width="720px" @close="bioEditorOpen = false">
      <div class="stack" style="gap: 12px">
        <div class="grid-3">
          <div class="field">
            <label class="field-label">成员称呼</label>
            <input v-model="bioEditForm.member_name" type="text" class="input" />
          </div>
          <div class="field">
            <label class="field-label">传记等级</label>
            <select v-model="bioEditForm.tier" class="select">
              <option value="小记">小记</option>
              <option value="小传">小传</option>
              <option value="列传">列传</option>
            </select>
          </div>
          <div class="field">
            <label class="field-label">文风</label>
            <select v-model="bioEditForm.style" class="select">
              <option v-for="(label, key) in STYLE_LABELS" :key="key" :value="key">{{ label }}</option>
            </select>
          </div>
        </div>
        <div class="field">
          <p v-if="bioStyleConflict" class="badge badge-danger" role="alert">
            目标文风已有独立传记。请切回原文风，或打开目标版本单独编辑。
          </p>
          <label class="field-label">传记正文</label>
          <textarea v-model="bioEditForm.content" class="textarea" rows="12" style="line-height: 1.7" />
        </div>
      </div>
      <template #footer>
        <button class="btn" @click="bioEditorOpen = false">关闭</button>
        <button class="btn btn-primary" :disabled="bioEditorBusy || bioStyleConflict" @click="saveBioEdit">
          {{ bioEditorBusy ? "保存中..." : "保存传记" }}
        </button>
      </template>
    </BaseModal>

    <!-- Culture Create / Edit Modal -->
    <BaseModal
      :open="cultureModalOpen"
      :title="editingCultureId == null ? '新增群文化词条' : `编辑词条 #${editingCultureId}`"
      @close="cultureModalOpen = false"
    >
      <div class="stack" style="gap: 12px">
        <div v-if="editingCultureId == null" class="field">
          <label class="field-label">所属会话 (UMO)</label>
          <input v-model="cultureForm.umo" list="chronicle-umo-list" type="text" class="input mono" />
        </div>
        <div class="grid-2">
          <div class="field">
            <label class="field-label">词条 / 梗名称</label>
            <input v-model="cultureForm.name" type="text" class="input" />
          </div>
          <div class="field">
            <label class="field-label">分类</label>
            <select v-model="cultureForm.kind" class="select">
              <option v-for="(label, key) in CULTURE_KIND_LABELS" :key="key" :value="key">{{ label }}</option>
            </select>
          </div>
        </div>
        <div class="field">
          <label class="field-label">词条释义</label>
          <textarea v-model="cultureForm.meaning" class="textarea" rows="3" />
        </div>
        <div class="field">
          <label class="field-label">常见用法示例（可选）</label>
          <input v-model="cultureForm.usage" type="text" class="input" />
        </div>
        <div class="grid-2">
          <div class="field">
            <label class="field-label">别名（逗号分隔）</label>
            <input v-model="cultureForm.aliasesText" type="text" class="input" />
          </div>
          <div class="field">
            <label class="field-label">关联人物 / 主题（逗号分隔）</label>
            <input v-model="cultureForm.subjectsText" type="text" class="input" />
          </div>
        </div>
        <div class="row" style="gap: 16px">
          <select v-model="cultureForm.status" class="select" style="width: 130px">
            <option value="approved">已收录</option>
            <option value="pending">待审核</option>
            <option value="rejected">已驳回</option>
          </select>
          <label class="row" style="font-size: 13px; cursor: pointer">
            <input v-model="cultureForm.risk" type="checkbox" /> 风控敏感词条
          </label>
        </div>
      </div>
      <template #footer>
        <button class="btn" @click="cultureModalOpen = false">取消</button>
        <button class="btn btn-primary" :disabled="cultureSaving" @click="saveCulture">
          {{ cultureSaving ? "保存中..." : "保存词条" }}
        </button>
      </template>
    </BaseModal>
  </div>
</template>
