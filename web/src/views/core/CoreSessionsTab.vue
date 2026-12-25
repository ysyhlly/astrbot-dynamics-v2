<script setup lang="ts">
import { computed, onMounted, onScopeDispose, reactive, ref, watch } from "vue";
import { apiGet, apiPost } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import { useLatestRequest } from "@/composables/useLatestRequest";
import { registerDirtyGuard, unregisterDirtyGuard } from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import BaseDrawer from "@/components/BaseDrawer.vue";
import BaseModal from "@/components/BaseModal.vue";

interface ScopeInfo {
  is_private?: boolean;
  scope_key?: string;
  scope_chain?: string[];
  sources?: Record<string, string>;
  shadow_mode?: boolean;
}

interface MatrixRow extends ScopeInfo {
  bound?: boolean;
  debounce_seconds?: number;
  group_id: string;
  umo: string;
  takeover_enabled: boolean;
  presence_knob: string;
  vibe_mode: string;
  msg_per_min: number;
  turns: number;
  replies: number;
  reply_rate: number;
  cooldown_remaining_s: number;
  shadow_mode: boolean;
  has_override: boolean;
  profile_override?: SessionItem["profile_override"];
  rate_series?: number[];
  live?: boolean;
}

export interface SessionItem extends ScopeInfo {
  umo: string;
  group_id?: string;
  persona_id?: string;
  vibe_mode?: string;
  mpm?: number;
  unique_speakers?: number;
  cooldown_remaining?: number;
  turn_count?: number;
  reply_count?: number;
  active_topics?: number;
  takeover_enabled?: boolean;
  pending_debounce?: number;
  rate_series?: number[];
  profile_override?: {
    presence_knob?: string;
    debounce_seconds?: number;
    shadow_mode?: boolean;
  } | null;
  last_decision?: {
    should_reply?: boolean;
    action?: string;
    reason?: string;
    join_probability?: number;
  } | null;
}

export interface OpenSlotCircuitItem {
  slot_id?: string;
  provider_id?: string;
  last_error?: string;
}

export interface HealthSnapshot {
  healthy?: boolean;
  budget?: Record<string, unknown>;
  gateway?: Record<string, unknown>;
  sessions?: {
    total?: number;
    cooling?: number;
    active_debounce_slots?: number;
    pending_fragments?: number;
    vibe_breakdown?: Record<string, number>;
  };
  open_slot_circuits?: Array<string | OpenSlotCircuitItem>;
  warnings?: Array<{ code?: string; level?: string; message?: string }>;
}

const props = defineProps<{
  apiPrefix: string;
  sessions: SessionItem[];
  health: HealthSnapshot | null;
  shadowMode: boolean;
}>();

const emit = defineEmits<{ refresh: []; inspectGraph: [umo: string] }>();

const VIBE_LABELS: Record<string, string> = {
  fast_banter: "快速碎梗",
  serious_inquiry: "严肃探讨",
  chill_fade: "冷场衰退",
};

const busyKey = ref("");
const viewMode = ref<"matrix" | "cards">("matrix");
const matrixRows = ref<MatrixRow[]>([]);
const matrixLoading = ref(false);
const beginMatrix = useLatestRequest();
const filterText = ref("");
const statusFilter = ref("all");
const page = ref(1);
const pageSize = 12;
const showMatrix = computed(() => viewMode.value === "matrix" && matrixRows.value.length > 0);
function matchIdentity(umo: string, group?: string) {
  return [umo,group].join(" ").toLowerCase().includes(filterText.value.trim().toLowerCase());
}
function matchStatus(enabled: boolean, cooldown: number, override: boolean, shadow?: boolean) {
  switch (statusFilter.value) {
    case "managed": return enabled;
    case "paused": return !enabled;
    case "cool": return cooldown > 0;
    case "profile": return override;
    case "shadow": return !!shadow;
    default: return true;
  }
}
const filteredGroups = computed(() => matrixRows.value.filter(g => matchIdentity(g.umo,g.group_id)
  && matchStatus(g.takeover_enabled, g.cooldown_remaining_s, g.has_override, g.shadow_mode)));
const filteredCards = computed(() => props.sessions.filter(s => matchIdentity(s.umo,s.group_id)
  && matchStatus(s.takeover_enabled !== false, s.cooldown_remaining || 0, !!s.profile_override, s.shadow_mode ?? s.profile_override?.shadow_mode ?? props.shadowMode)));
const totalShown = computed(() => showMatrix.value ? filteredGroups.value.length : filteredCards.value.length);
const pages = computed(() => Math.max(1,Math.ceil(totalShown.value/pageSize)));
const offset = computed(() => (page.value-1)*pageSize);
const visibleGroups = computed(() => filteredGroups.value.slice(offset.value,offset.value+pageSize));
const visibleCards = computed(() => filteredCards.value.slice(offset.value,offset.value+pageSize));
watch([filterText, statusFilter, viewMode], () => { page.value=1; });
watch(pages, count => { page.value=Math.min(page.value,count); });
const matrixError = ref(false);
const profileDrawerOpen = ref(false);
const editingGroupId = ref("");
const savingProfile = ref(false);
const profileForm = reactive({
  presence_knob: "",
  debounce_seconds: "" as string | number,
  shadow_mode: "inherit" as "inherit" | "true" | "false",
});
type ProfileForm = typeof profileForm;
let profileBaseline = { ...profileForm };
const profileDrafts = reactive(new Map<string, { form: ProfileForm; baseline: ProfileForm }>());

// Copy Group Profile Modal
const copyModalOpen = ref(false);
const copySourceGroupId = ref("");
const copyTargets = ref<string[]>([]);
const copyBusy = ref(false);

async function loadMatrix() {
  const latest = beginMatrix();
  const prefix = props.apiPrefix;
  matrixLoading.value = true;
  matrixError.value = false;
  try {
    const res = await apiGet<{ items?: MatrixRow[] }>(`${prefix}/matrix`);
    if (!latest() || props.apiPrefix !== prefix) return;
    matrixRows.value = res?.items ?? [];
  } catch (err) {
    if (!latest() || props.apiPrefix !== prefix) return;
    matrixError.value = true;
    pushToast(`加载多群状态矩阵失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    if (latest()) matrixLoading.value = false;
  }
}

watch(
  () => props.sessions,
  () => {
    void loadMatrix();
  },
);

onMounted(() => {
  void loadMatrix();
});

const allGroupIds = computed(() =>
  Array.from(
    new Set([
      ...props.sessions.filter(s => s.group_id && !s.is_private).map(s => s.scope_key || s.umo),
      ...matrixRows.value.filter(r => !r.is_private && r.bound !== false).map(r => r.scope_key || r.umo),
    ]),
  ),
);

function vibeLabel(val?: string): string {
  return (val && VIBE_LABELS[val]) || val || "冷场衰退";
}

function openCircuitKey(item: string | OpenSlotCircuitItem, idx: number): string {
  if (typeof item === "string") return `${idx}:${item}`;
  return `${idx}:${item.slot_id || ""}:${item.provider_id || ""}`;
}

function formatOpenCircuit(item: string | OpenSlotCircuitItem): string {
  if (typeof item === "string") return item;
  const parts = [item.slot_id, item.provider_id].filter(Boolean);
  return parts.length ? parts.join(" · ") : "unknown";
}

function sparklineGeom(series?: number[]): { line: string; area: string; lastX: number; lastY: number; peak: number } {
  const arr = series && series.length ? series : [0, 0];
  const peak = Math.max(1, ...arr);
  const w = 118;
  const h = 30;
  const pad = 3;
  const stepX = arr.length > 1 ? (w - pad * 2) / (arr.length - 1) : 0;
  const pts = arr.map((v, i) => {
    const x = pad + i * stepX;
    const y = h - pad - ((Math.max(0, v) / peak) * (h - pad * 2));
    return { x: Number(x.toFixed(1)), y: Number(y.toFixed(1)) };
  });
  const line = pts.map((p) => `${p.x},${p.y}`).join(" ");
  const first = pts[0];
  const last = pts[pts.length - 1];
  const area = `M ${first.x},${h - pad} L ${pts.map((p) => `${p.x},${p.y}`).join(" L ")} L ${last.x},${h - pad} Z`;
  return { line, area, lastX: last.x, lastY: last.y, peak };
}

const pendingToggles = reactive(new Set<string>());

function onToggleChange(s: SessionItem, event: Event) {
  const input = event.target as HTMLInputElement;
  const enabled = input.checked;
  // Native checkboxes toggle before change. Keep the last confirmed state while awaiting the host.
  input.checked = s.takeover_enabled !== false;
  return toggleSession(s, enabled);
}

async function toggleSession(s: SessionItem, enabled: boolean) {
  const gid = s.scope_key || s.umo;
  if (s.is_private || !gid || pendingToggles.has(gid)) return;
  pendingToggles.add(gid);
  try {
    if (!enabled || !gid.includes(":")) {
      const ok = await confirmAction({
        title: enabled ? "开启跨实例接管" : "暂停群聊接管",
        target: gid,
        message: !gid.includes(":") ? "裸群号规则会影响所有实例的同号群，确认修改吗？" : `确认暂停群聊 ${gid} 的群间动态接管吗？暂停期间 Bot 将不再主动参与该群节奏调度。`,
        confirmLabel: enabled ? "确认开启" : "确认暂停",
        danger: true,
      });
      if (!ok) return;
    }
    const result = await apiPost<{ enabled: boolean }>(`${props.apiPrefix}/session/toggle`, { group_id: gid, enabled });
    // Invalidate every pre-write read immediately, even if the parent refresh fails.
    const row = matrixRows.value.find(item => (item.scope_key || item.umo) === gid);
    if (row && typeof result?.enabled === "boolean") row.takeover_enabled = result.enabled;
    void loadMatrix();
    if (enabled && result?.enabled === false) {
      pushToast("仍受全局开关或上级黑名单限制", "error");
    } else {
      pushToast(enabled ? `已启用群聊 ${gid}` : `已暂停接管群聊 ${gid}`, "success");
    }
    emit("refresh");
  } catch (err) {
    pushToast(`切换失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    pendingToggles.delete(gid);
  }
}

async function flushDebounce(umo: string) {
  busyKey.value = `flush:${umo}`;
  try {
    const res = await apiPost<{ flushed_slots?: number }>(`${props.apiPrefix}/session/flush`, { umo });
    pushToast(`已手动冲刷防抖队列（${res?.flushed_slots ?? 0} 个槽位）`, "success");
    emit("refresh");
  } catch (err) {
    pushToast(`冲刷失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    busyKey.value = "";
  }
}

async function setCooldown(umo: string, seconds: number) {
  busyKey.value = `cd:${umo}`;
  try {
    await apiPost(`${props.apiPrefix}/session/cooldown`, { umo, seconds });
    pushToast(seconds > 0 ? `已设置 ${Math.round(seconds / 60)} 分钟静默` : "已解除静默冷却", "success");
    emit("refresh");
  } catch (err) {
    pushToast(`设置冷却失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    busyKey.value = "";
  }
}

async function resetSession(umo: string) {
  const ok = await confirmAction({
    title: "重置会话运行时状态",
    target: umo,
    message: "此操作将清空该群当前的防抖缓冲、话题活跃度与冷却计时，不会删除持久化记忆。",
    confirmLabel: "确认重置",
    danger: true,
  });
  if (!ok) return;
  busyKey.value = `reset:${umo}`;
  try {
    await apiPost(`${props.apiPrefix}/session/reset`, { umo });
    pushToast(`已重置会话：${umo}`, "success");
    emit("refresh");
  } catch (err) {
    pushToast(`重置失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    busyKey.value = "";
  }
}

async function goLiveFromShadow() {
  const ok = await confirmAction({
    title: "关闭影子模式 · 切回正式线上发言",
    target: "全部已接管群聊",
    message: "确定关闭全局影子模式吗？切换后 Bot 将立即向已接管群聊真实发送回复消息。",
    warning: "此操作直接影响线上群聊真实发言，请确认当前存在感与群白名单设置符合预期。",
    confirmLabel: "确认正式上线",
    danger: true,
    highDanger: true,
  });
  if (!ok) return;
  busyKey.value = "shadow_go_live";
  try {
    await apiPost(`${props.apiPrefix}/shadow_go_live`, {});
    pushToast("已关闭影子模式，切换至正式线上发言", "success");
    emit("refresh");
  } catch (err) {
    pushToast(`切换失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    busyKey.value = "";
  }
}

function openGroupProfile(s: SessionItem) {
  if (s.is_private || savingProfile.value || profileDrawerOpen.value) return;
  profileDrafts.clear();
  editingGroupId.value = s.scope_key || s.umo;
  profileScopes.value = s.scope_chain || [editingGroupId.value];
  setProfileForm(s.profile_override);
  profileDrawerOpen.value = true;
}

const profileScopes = ref<string[]>([]);
async function selectProfileScope(event: Event) {
  const input = event.target as HTMLSelectElement;
  const key = input.value;
  input.value = editingGroupId.value;
  if (savingProfile.value || !profileScopes.value.includes(key) || key === editingGroupId.value) return;
  savingProfile.value = true;
  try {
    const cached = profileDrafts.get(key);
    const data = cached ? null : await apiGet<{profiles: Record<string, SessionItem["profile_override"]>}>(`${props.apiPrefix}/group_profiles`);
    if (!cached && !data?.profiles) throw Error("未收到群策略");
    if (JSON.stringify(profileForm) !== JSON.stringify(profileBaseline)) {
      profileDrafts.set(editingGroupId.value, { form: { ...profileForm }, baseline: profileBaseline });
    }
    editingGroupId.value = key;
    if (cached) {
      Object.assign(profileForm, cached.form);
      profileBaseline = cached.baseline;
      profileDrafts.delete(key);
    } else {
      setProfileForm(data?.profiles[key]);
    }
  } catch {
    pushToast("无法读取该范围的策略", "error");
  } finally {
    savingProfile.value = false;
  }
}

function setProfileForm(ov: SessionItem["profile_override"]) {
  profileForm.presence_knob = ov?.presence_knob || "";
  profileForm.debounce_seconds = ov?.debounce_seconds ?? "";
  profileForm.shadow_mode =
    ov?.shadow_mode === true ? "true" : ov?.shadow_mode === false ? "false" : "inherit";
  profileBaseline = { ...profileForm };
}

async function closeProfile(copy = false) {
  if (savingProfile.value) return;
  if (copy) {
    openCopyProfileModal(editingGroupId.value, true);
    return;
  }
  if (hasProfileChanges() && !await confirmAction({
    title: "放弃未保存的群策略？", target: [editingGroupId.value, ...profileDrafts.keys()].join("、"),
    message: "关闭后将丢弃这些草稿，取消可返回编辑器继续修改。", confirmLabel: "放弃并关闭",
  })) return;
  profileDrawerOpen.value = false;
  profileDrafts.clear();

}

async function saveGroupProfile(clear = false) {
  const gid = editingGroupId.value;
  if (!gid || savingProfile.value || !profileDrawerOpen.value) return;
  const form = { ...profileForm };
  savingProfile.value = true;
  try {
    if (clear) {
      const ok = await confirmAction({
        title: "清除单群独立覆盖",
        target: gid,
        message: "清除后所有继承该范围的会话将回到上级设置。",
        confirmLabel: "确认清除",
        danger: true,
      });
      if (!ok) return;
    } else if (profileScopes.value.indexOf(gid) > 0 || !gid.includes(":")) {
      const ok = await confirmAction({
        title: "修改共享策略",
        target: gid,
        message: "所有继承该范围的会话都会受到影响。裸群号会跨实例生效。",
        confirmLabel: "保存共享策略",
        danger: true,
      });
      if (!ok) return;
    }
    if (editingGroupId.value !== gid || !profileDrawerOpen.value) return;
    const payload: Record<string, unknown> = { group_id: gid };
    if (clear) {
      payload.clear = true;
    } else {
      const clearKeys: string[] = [];
      if (form.presence_knob) payload.presence_knob = form.presence_knob;
      else clearKeys.push("presence_knob");
      if (form.debounce_seconds !== "" && Number.isFinite(Number(form.debounce_seconds))) {
        payload.debounce_seconds = Number(form.debounce_seconds);
      } else clearKeys.push("debounce_seconds");
      if (form.shadow_mode !== "inherit") payload.shadow_mode = form.shadow_mode === "true";
      else clearKeys.push("shadow_mode");
      if (clearKeys.length === 3) payload.clear = true;
      else if (clearKeys.length) payload.clear_keys = clearKeys;
    }
    await apiPost(`${props.apiPrefix}/group_profile`, payload);
    pushToast(payload.clear ? `已清除群聊 ${gid} 的独立覆盖` : `已保存群聊 ${gid} 独立策略`, "success");
    if (clear) setProfileForm(null);
    else profileBaseline = form;
    profileDrawerOpen.value = profileDrafts.size > 0;
    emit("refresh");
  } catch (err) {
    pushToast(`保存失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    savingProfile.value = false;
  }
}

interface Effective { shadow_mode: boolean; enabled: boolean; presence_knob: string; debounce_seconds: number }
interface CopyPreview { expected: string; draft: boolean; stored_at: number | null;
  rows: { key: string; before: Effective; after: Effective; go_live: boolean }[] }
const preview = ref<CopyPreview | null>(null);
const saveSource = ref(false);
const allowLive = ref(false);
const hasLive = computed(() => preview.value?.rows.some(r => r.go_live));
const hasProfileChanges = () => profileDrawerOpen.value &&
  (profileDrafts.size > 0 || JSON.stringify(profileForm) !== JSON.stringify(profileBaseline));
const stopCopy = new AbortController();
registerDirtyGuard("core-profile", hasProfileChanges, () => "群策略 " + editingGroupId.value);
onScopeDispose(() => { stopCopy.abort(); unregisterDirtyGuard("core-profile"); });

function describeMode(row: Effective) {
  const name: Record<string, string> = {ghost:"潜水", sensible:"适中", lively:"活跃"};
  return (row.enabled ? "" : "未接管 · ") + (row.shadow_mode ? "仅观察" : "正式发言") +
    " · " + (name[row.presence_knob] ?? row.presence_knob) + " · " + row.debounce_seconds + " 秒";
}
function copyForm(form: ProfileForm) {
  return { shadow_mode: form.shadow_mode === "inherit" ? null : form.shadow_mode === "true",
    presence_knob: form.presence_knob || null,
    debounce_seconds: form.debounce_seconds === "" ? null : Number(form.debounce_seconds) };
}
function resetPreview() {
  preview.value = null;
  allowLive.value = false;
}
function openCopyProfileModal(groupId: string, editor = false) {
  if (copyBusy.value) return;
  copySourceGroupId.value = groupId;
  copyTargets.value = [];
  saveSource.value = editor;
  resetPreview();
  copyModalOpen.value = true;
}
function toggleCopyTarget(gid: string) {
  if (copyBusy.value) return;
  copyTargets.value = copyTargets.value.includes(gid)
    ? copyTargets.value.filter(g => g !== gid) : [...copyTargets.value, gid];
  resetPreview();
}
function cancelCopy() {
  if (copyBusy.value) return;
  copyModalOpen.value = false;
  resetPreview();
}
async function submitCopyProfile() {
  if (!copySourceGroupId.value || !copyTargets.value.length || copyBusy.value) return;
  const source = copySourceGroupId.value, targets = [...copyTargets.value];
  const prefix = props.apiPrefix, {signal} = stopCopy;
  const version = preview.value, save = saveSource.value;
  const payload = { source_group_id: source, target_group_ids: targets,
    ...(save ? {source_draft: copyForm(profileForm), source_baseline: copyForm(profileBaseline)} : {}) };
  const valid = () => !signal.aborted && prefix === props.apiPrefix && copyModalOpen.value &&
    source === copySourceGroupId.value && targets.every(gid => allGroupIds.value.includes(gid)) &&
    save === saveSource.value && (!save || (profileDrawerOpen.value && source === editingGroupId.value &&
      JSON.stringify(copyForm(profileForm)) === JSON.stringify(payload.source_draft)));
  copyBusy.value = true;
  try {
    if (!version) {
      const data = await apiPost<CopyPreview>(prefix + "/group_profile/copy/preview", payload);
      if (!valid()) return;
      if (!data?.expected || !Array.isArray(data.rows) || !targets.every(gid => data.rows.some(row => row.key === gid))) {
        throw Error("没有收到有效的目标预览，已停止复制。");
      }
      preview.value = data;
      return;
    }
    if (hasLive.value && !allowLive.value) return;
    const ok = await confirmAction({
      title: save ? "保存当前策略并复制" : "仅复制已保存版本",
      target: source + " → " + targets.join("、"),
      message: "将按预览替换目标覆盖。" + (save ? "本次同时保存来源，其他范围的草稿仍保留。" : "不修改未保存的草稿。"),
      warning: hasLive.value ? "包含从仅观察切换到正式发言的会话。" : undefined,
      confirmLabel: "确认复制", danger: true,
    }, signal);
    if (!ok || !valid() || version.expected !== preview.value?.expected) return;
    const result = await apiPost<{ copied_to: string[]; saved_source: boolean }>(prefix + "/group_profile/copy/apply",
      {...payload, expected: version.expected, allow_live: allowLive.value});
    if (!valid()) return;
    if (result?.saved_source !== save || JSON.stringify(result?.copied_to) !== JSON.stringify(targets)) throw Error("请刷新核对实际处理结果。");
    if (save) profileBaseline = {...profileForm};
    copyModalOpen.value = false;
    resetPreview();
    pushToast("已复制策略到 " + targets.length + " 个会话", "success");
    emit("refresh");
  } catch (err) {
    resetPreview();
    if (!signal.aborted) pushToast("策略未确认：" + (err instanceof Error ? err.message : String(err)), "error");
  } finally { copyBusy.value = false; }
}
</script>

<template>
  <div class="stack">
    <div v-if="shadowMode" class="alert alert-warn row-between">
      <div class="row">
        <AppIcon name="eye" :size="17" />
        <div>
          <strong>当前处于影子模式：</strong>核心仅记录决策日志而不实际发送回复。
        </div>
      </div>
      <button
        class="btn btn-sm btn-primary"
        :disabled="busyKey === 'shadow_go_live'"
        @click="goLiveFromShadow"
      >
        一键切回正式发言
      </button>
    </div>

    <section class="card stack room-board" aria-label="群聊管理">
        <div class="row-between">
          <div class="row"><h2 class="card-title">群聊管理</h2><span class="ds-meta">{{ totalShown }} 个结果</span></div>
          <div class="ds-pillset" aria-label="布局">
            <button :aria-pressed="viewMode === 'matrix'" @click="viewMode='matrix'"><AppIcon name="grid" :size="14"/>群列表</button>
            <button :aria-pressed="viewMode === 'cards'" @click="viewMode='cards'"><AppIcon name="message" :size="14"/>会话卡片</button>
          </div>
        </div>
        <div class="ds-formrow">
          <label class="ds-lookup"><AppIcon name="search" :size="16"/><input v-model="filterText" type="search" aria-label="搜索群聊" placeholder="搜索群号或会话标识"/></label>
          <select v-model="statusFilter" class="input" aria-label="群聊状态">
            <option value="all">全部状态</option><option value="managed">已接管</option><option value="paused">已暂停</option>
            <option value="cool">冷却中</option><option value="shadow">影子模式</option><option value="profile">独立策略</option>
          </select>
          <button v-if="filterText || statusFilter !== 'all'" class="btn btn-sm btn-ghost" @click="filterText='';statusFilter='all'">清除筛选</button>
          <span class="ds-meta push-end" v-if="showMatrix">已接管 {{ matrixRows.filter(m=>m.takeover_enabled).length }} / {{ matrixRows.length }} 个群</span>
        </div>
        <p v-if="matrixError && viewMode==='matrix'" class="alert alert-warn">群列表读取失败，暂时展示可用会话。<button class="btn btn-sm" @click="loadMatrix">重试</button></p>
        <div v-if="!totalShown" class="ds-empty">
          <template v-if="matrixLoading">正在读取群聊…</template>
          <template v-else-if="filterText || statusFilter !== 'all'">没有符合条件的群聊或会话。</template>
          <template v-else>暂时没有可查看的会话。</template>
        </div>
        <div v-else-if="showMatrix" class="matrix-table-wrap">
          <table class="matrix-table" aria-label="群聊状态">
            <thead>
              <tr>
                <th>群聊</th>
                <th>接管</th>
                <th>参与策略</th>
                <th>活跃度 · 条/分</th>
                <th>回复 / 回合</th>
                <th>状态</th>
                <th style="text-align: right">管理</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="m in visibleGroups" :key="m.umo || m.group_id">
                <td>
                  <div class="row" style="gap: 6px">
                    <span class="pulse-dot" :class="{ 'is-warn': !m.live }" style="width: 6px; height: 6px" />
                    <strong class="mono">{{ m.group_id || m.umo }}</strong>
                    <span v-if="m.has_override" class="badge badge-terracotta" style="font-size: 10px">独立策略</span>
                  </div>
                  <div class="ds-meta room-source" :title="m.umo">{{ m.umo }} · {{ m.live ? "活跃" : m.bound === false ? "仅配置" : "已存档" }}</div>
                  <div v-if="m.sources" class="ds-meta">接管 {{ m.sources.takeover }}</div>
                </td>
                <td>
                  <span v-if="m.is_private" class="muted">私聊配置</span>
                  <label v-else class="switch-control" title="启停接管">
                    <input
                      type="checkbox"
                      :aria-label="'接管群 ' + m.umo"
                      :checked="m.takeover_enabled"
                      :disabled="pendingToggles.has(m.scope_key || m.umo)"
                      @change="onToggleChange(m, $event)"
                    />
                    <span class="switch-track"><span class="switch-thumb" /></span>
                  </label>
                </td>
                <td>
                  <div class="row" style="gap: 5px; flex-wrap: wrap">
                    <span class="badge badge-accent">{{
                      m.presence_knob === "ghost"
                        ? "安静"
                        : m.presence_knob === "lively"
                          ? "健谈"
                          : "懂事"
                    }}</span>
                    <span class="badge badge-info">{{ vibeLabel(m.vibe_mode) }}</span>
                  </div>
                  <div v-if="m.sources" class="ds-meta">
                    分寸 {{ m.sources.presence_knob }} · 观察{{ m.shadow_mode ? "开" : "关" }} {{ m.sources.shadow_mode }}
                    · 防抖 {{ m.debounce_seconds }}s {{ m.sources.debounce_seconds }}
                  </div>
                </td>
                <td>
                  <div class="row" style="gap: 8px">
                    <svg v-if="m.rate_series?.length" class="sparkline-svg" style="width: 82px; height: 24px" viewBox="0 0 118 30">
                      <path :d="sparklineGeom(m.rate_series).area" fill="var(--ds-accent)" opacity="0.16" />
                      <polyline
                        :points="sparklineGeom(m.rate_series).line"
                        fill="none"
                        stroke="var(--ds-accent)"
                        stroke-width="2"
                        stroke-linecap="round"
                      />
                    </svg>
                    <span class="mono" style="font-size: 12px">{{ (m.msg_per_min ?? 0).toFixed(1) }}</span>
                  </div>
                </td>
                <td class="mono">
                  <div>{{ m.replies }} / {{ m.turns }}</div>
                  <div class="muted" style="font-size: 11px">{{ Math.round((m.reply_rate ?? 0) * 100) }}%</div>
                </td>
                <td>
                  <span v-if="!m.takeover_enabled" class="badge">已暂停</span>
                  <span v-else-if="m.cooldown_remaining_s > 0" class="badge badge-danger">冷却 {{ m.cooldown_remaining_s }}s</span>
                  <span v-else-if="m.shadow_mode" class="badge badge-warn">影子</span>
                  <span v-else class="badge badge-accent">正常</span>
                </td>
                <td style="text-align: right; white-space: nowrap">
                  <div class="row" style="justify-content: flex-end; gap: 5px">
                    <button v-if="m.live" class="btn btn-sm" @click="emit('inspectGraph', m.umo)">图谱</button>
                    <button v-if="m.bound !== false" class="btn btn-sm" :disabled="!!busyKey"
                      @click="setCooldown(m.umo, m.cooldown_remaining_s > 0 ? 0 : 300)">
                      {{ m.cooldown_remaining_s > 0 ? "解除静默" : "静默 5m" }}
                    </button>
                    <button
                      class="btn btn-sm"
                      v-if="!m.is_private" @click="openGroupProfile(m)"
                    >
                      策略
                    </button>
                    <button
                      v-if="m.has_override && allGroupIds.length > 1"
                      class="btn btn-sm"
                      title="复制策略到他群"
                      @click="openCopyProfileModal(m.scope_key || m.umo)"
                    >
                      <AppIcon name="copy" :size="12" />
                    </button>
                    <button v-if="m.bound !== false" class="btn btn-sm btn-ghost room-reset" :disabled="!!busyKey" @click="resetSession(m.umo)">重置</button>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>

        <div v-else class="grid-2 session-cards">
          <article v-for="s in visibleCards" :key="s.umo" class="card-subtle stack" style="gap: 10px">
            <div class="row-between" style="align-items: flex-start; gap: 10px">
              <div style="min-width: 0; flex: 1">
                <div class="row" style="flex-wrap: wrap">
                  <strong class="mono" style="word-break: break-all">{{ s.umo }}</strong>
                  <span v-if="s.profile_override" class="badge badge-terracotta">独立策略</span>
                </div>
                <div v-if="s.sources" class="ds-meta">
                  接管 {{ s.sources.takeover }} · 分寸 {{ s.sources.presence_knob }} · 观察{{ s.shadow_mode ? "开" : "关" }} {{ s.sources.shadow_mode }} · 防抖 {{ s.sources.debounce_seconds }}
                </div>
                <div class="row" style="margin-top: 5px; gap: 6px; flex-wrap: wrap">
                  <span class="badge badge-info">{{ vibeLabel(s.vibe_mode) }}</span>
                  <span v-if="s.mpm != null" class="badge">{{ s.mpm.toFixed(1) }} 条/分</span>
                  <span class="badge mono">回合 {{ s.turn_count ?? 0 }} / 回复 {{ s.reply_count ?? 0 }}</span>
                  <span v-if="s.pending_debounce" class="badge badge-warn">待聚合 {{ s.pending_debounce }}</span>
                  <span v-if="(s.cooldown_remaining ?? 0) > 0" class="badge badge-danger">
                    冷却 {{ s.cooldown_remaining }}s
                  </span>
                </div>
              </div>

              <!-- SVG Activity Sparkline (12 slots) -->
              <div class="row" style="gap: 10px; flex-shrink: 0">
                <div
                  v-if="s.rate_series?.length"
                  :title="`近 ${s.rate_series.length} 时段消息曲线（峰值 ${sparklineGeom(s.rate_series).peak} 条）`"
                  style="display: flex; flex-direction: column; align-items: flex-end; gap: 2px"
                >
                  <svg class="sparkline-svg" viewBox="0 0 118 30" aria-hidden="true">
                    <path :d="sparklineGeom(s.rate_series).area" fill="var(--ds-accent)" opacity="0.16" />
                    <polyline
                      :points="sparklineGeom(s.rate_series).line"
                      fill="none"
                      stroke="var(--ds-accent)"
                      stroke-width="2"
                      stroke-linecap="round"
                      stroke-linejoin="round"
                    />
                    <circle
                      :cx="sparklineGeom(s.rate_series).lastX"
                      :cy="sparklineGeom(s.rate_series).lastY"
                      r="2.6"
                      fill="var(--ds-terracotta)"
                    />
                  </svg>
                  <span class="muted mono" style="font-size: 10px">活跃趋势</span>
                </div>

                <label v-if="s.group_id && !s.is_private" class="switch-control" title="启停该群接管">
                  <input
                    type="checkbox"
                    :aria-label="'接管群 ' + s.umo"
                    :checked="s.takeover_enabled !== false"
                    :disabled="pendingToggles.has(s.scope_key || s.umo)"
                    @change="onToggleChange(s, $event)"
                  />
                  <span class="switch-track"><span class="switch-thumb" /></span>
                </label>
              </div>
            </div>

            <div class="row-between" style="padding-top: 8px; border-top: 1px solid var(--ds-border); flex-wrap: wrap; gap: 8px">
              <div class="row">
                <template v-if="s.last_decision">
                  <span class="badge" :class="s.last_decision.should_reply ? 'badge-accent' : ''">
                    {{ s.last_decision.should_reply ? "参与回复" : "保持旁听" }}
                  </span>
                  <span class="muted" style="font-size: 11.5px">{{ s.last_decision.reason }}</span>
                </template>
                <span v-else class="muted" style="font-size: 11.5px">暂无决策</span>
              </div>

              <div class="row" style="flex-wrap: wrap">
                <button class="btn btn-sm" @click="emit('inspectGraph', s.umo)">
                  <AppIcon name="activity" :size="12" /> 图谱
                </button>
                <button v-if="s.group_id && !s.is_private" class="btn btn-sm" @click="openGroupProfile(s)">
                  <AppIcon name="sliders" :size="12" /> 策略
                </button>
                <button
                  v-if="s.group_id && s.profile_override && allGroupIds.length > 1"
                  class="btn btn-sm"
                  title="将该群策略复制到其他群"
                  @click="openCopyProfileModal(s.scope_key || s.umo)"
                >
                  <AppIcon name="copy" :size="12" /> 复制策略
                </button>
                <button class="btn btn-sm" :disabled="busyKey === `flush:${s.umo}`" @click="flushDebounce(s.umo)">
                  冲刷
                </button>
                <button
                  v-if="(s.cooldown_remaining ?? 0) > 0"
                  class="btn btn-sm"
                  :disabled="busyKey === `cd:${s.umo}`"
                  @click="setCooldown(s.umo, 0)"
                >
                  解禁
                </button>
                <button
                  v-else
                  class="btn btn-sm"
                  :disabled="busyKey === `cd:${s.umo}`"
                  @click="setCooldown(s.umo, 300)"
                >
                  静默 5m
                </button>
                <button
                  class="btn btn-sm btn-danger"
                  :disabled="busyKey === `reset:${s.umo}`"
                  @click="resetSession(s.umo)"
                >
                  重置
                </button>
              </div>
            </div>
          </article>
        </div>
        <div class="ds-pager" v-if="pages>1">
          <span>第 {{ page }} / {{ pages }} 页</span>
          <button class="btn btn-sm" :disabled="page===1" @click="page--">上一页</button>
          <button class="btn btn-sm" :disabled="page===pages" @click="page++">下一页</button>
        </div>
    </section>

    <!-- Runtime Health & Budget Breakdown -->
    <section v-if="health" class="card stack">
      <div class="card-header" style="margin-bottom: 0">
        <div>
          <h3 class="card-title">运行健康与预算</h3>
          <p class="card-desc">实时监测并发预算、防抖队列、熔断槽位与配置健康警告。</p>
        </div>
        <span class="badge" :class="health.healthy !== false ? 'badge-accent' : 'badge-danger'">
          <span class="dot" /> {{ health.healthy !== false ? "运行健康" : "存在告警" }}
        </span>
      </div>

      <div class="grid-3">
        <div class="card-subtle">
          <div class="stat-label">会话统计</div>
          <div class="row" style="margin-top: 6px">
            <span class="badge">总计 {{ health.sessions?.total ?? 0 }}</span>
            <span class="badge badge-warn">冷却中 {{ health.sessions?.cooling ?? 0 }}</span>
            <span class="badge badge-info">待聚合片段 {{ health.sessions?.pending_fragments ?? 0 }}</span>
          </div>
        </div>
        <div class="card-subtle">
          <div class="stat-label">氛围分布</div>
          <div class="row" style="margin-top: 6px">
            <span
              v-for="(cnt, mode) in health.sessions?.vibe_breakdown || {}"
              :key="mode"
              class="badge badge-accent"
            >
              {{ vibeLabel(String(mode)) }}: {{ cnt }}
            </span>
            <span v-if="!Object.keys(health.sessions?.vibe_breakdown || {}).length" class="muted">暂无分布</span>
          </div>
        </div>
        <div class="card-subtle">
          <div class="stat-label">槽位熔断状态</div>
          <div class="row" style="margin-top: 6px">
            <span
              v-for="(s, idx) in health.open_slot_circuits || []"
              :key="openCircuitKey(s, idx)"
              class="badge badge-danger mono"
              :title="typeof s === 'object' && s?.last_error ? s.last_error : undefined"
            >
              {{ formatOpenCircuit(s) }}
            </span>
            <span v-if="!(health.open_slot_circuits || []).length" class="badge badge-accent">全部槽位正常</span>
          </div>
        </div>
      </div>

      <div v-if="health.warnings?.length" class="stack" style="gap: 6px">
        <div v-for="(w, idx) in health.warnings" :key="idx" class="alert alert-warn">
          <AppIcon name="alert" :size="15" />
          <span>{{ w.message || w.code }}</span>
        </div>
      </div>
    </section>

    <!-- Per-Group Profile Override Drawer -->
    <BaseDrawer
      :open="profileDrawerOpen"
      title="调度策略覆盖"
      :subtitle="`目标群聊：${editingGroupId}`"
      @close="closeProfile()"
    >
      <div class="stack">
        <label class="field">
          <span class="field-label">编辑范围（从具体到通用）</span>
          <select class="select" :value="editingGroupId" :disabled="savingProfile" @change="selectProfileScope">
            <option v-for="key in profileScopes" :key="key" :value="key">{{ key }}{{ key.includes(":") ? "" : " · 所有实例" }}</option>
          </select>
        </label>
        <label class="field">
          <span class="field-label">存在感档位覆盖</span>
          <select v-model="profileForm.presence_knob" :disabled="savingProfile" class="select">
            <option value="">继承上级</option>
            <option value="ghost">安静（ghost）</option>
            <option value="sensible">懂事（sensible）</option>
            <option value="lively">健谈（lively）</option>
          </select>
        </label>

        <label class="field">
          <span class="field-label">碎发防抖窗口覆盖（秒，留空继承上级）</span>
          <input
            v-model="profileForm.debounce_seconds"
            :disabled="savingProfile"
            type="number"
            step="any"
            min="0.2"
            max="15"
            class="input"
            placeholder="例如 2.5"
          />
        </label>

        <label class="field">
          <span class="field-label">影子模式覆盖</span>
          <select v-model="profileForm.shadow_mode" :disabled="savingProfile" class="select">
            <option value="inherit">继承上级</option>
            <option value="true">强制影子模式（仅决策不发）</option>
            <option value="false">强制正式发言</option>
          </select>
        </label>
        <div v-if="profileDrafts.size" class="alert alert-warn">
          仅保存当前范围。另有未保存的草稿，请切回对应范围保存（{{ [...profileDrafts.keys()].join("、") }}）。
        </div>
      </div>

      <template #footer>
        <button class="btn btn-danger" :disabled="savingProfile" @click="saveGroupProfile(true)">
          清除覆盖
        </button>
        <button
          v-if="allGroupIds.length > 1"
          class="btn"
          :disabled="savingProfile"
          @click="closeProfile(true)"
        >
          <AppIcon name="copy" :size="13" /> 复制到他群
        </button>
        <button class="btn" :disabled="savingProfile" @click="closeProfile()">取消</button>
        <button class="btn btn-primary" :disabled="savingProfile" @click="saveGroupProfile(false)">
          {{ savingProfile ? "保存中..." : "保存覆盖" }}
        </button>
      </template>
    </BaseDrawer>

    <!-- Copy Group Profile Modal -->
    <BaseModal
      :open="copyModalOpen"
      title="跨群复制独立策略"
      :subtitle="`源群聊：${copySourceGroupId}`"
      @close="cancelCopy"
    >
      <div v-if="profileDrawerOpen" class="stack" style="gap:6px">
        <label><input type="radio" v-model="saveSource" :value="true" :disabled="copyBusy" @change="resetPreview" /> 保存当前草稿并复制</label>
        <label><input type="radio" v-model="saveSource" :value="false" :disabled="copyBusy" @change="resetPreview" /> 仅复制已保存版本，保留草稿</label>
      </div>
      <p class="card-desc">选择目标会话后预览。确认前不会保存或覆盖任何群策略。</p>
      <div class="stack" style="gap: 8px">
        <label
          v-for="gid in allGroupIds.filter((g) => g !== copySourceGroupId)"
          :key="gid"
          class="switch-row"
        >
          <span class="mono" style="font-weight: 600">{{ gid }}</span>
          <input
            type="checkbox"
            :checked="copyTargets.includes(gid)" :disabled="copyBusy"
            style="width: 17px; height: 17px; accent-color: var(--ds-accent)"
            @change="toggleCopyTarget(gid)"
          />
        </label>
      </div>
      <div v-if="preview" class="stack" style="gap:8px; margin-top:12px">
        <span>{{ preview.draft ? "按当前草稿" : "按已保存版本" }} · {{ preview.stored_at ? new Date(preview.stored_at * 1000).toLocaleString() : "新策略" }}</span>
        <div v-for="r in preview.rows" :key="r.key" class="card-subtle" style="overflow-wrap:anywhere">
          <strong>{{ r.key }} {{ r.key === copySourceGroupId ? "（来源）" : "" }}</strong>
          <div>当前 · {{ describeMode(r.before) }}</div>
          <div :class="{ 'alert alert-warn': r.go_live }">复制后 · {{ describeMode(r.after) }}</div>
        </div>
        <label v-if="hasLive" class="alert alert-warn"><input v-model="allowLive" type="checkbox" :disabled="copyBusy" />
          我已核对并允许标出的群从仅观察切换至正式发言</label>
      </div>
      <template #footer>
        <button class="btn" :disabled="copyBusy" @click="cancelCopy">取消</button>
        <button class="btn btn-primary" :disabled="copyBusy || !copyTargets.length || (hasLive && !allowLive)" @click="submitCopyProfile">
          {{ copyBusy ? "处理中…" : preview ? (saveSource ? "保存并复制" : "复制已保存版本") : "预览实际变化" }}
        </button>
      </template>
    </BaseModal>
  </div>
</template>
