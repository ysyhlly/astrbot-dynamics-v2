<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from "vue";
import { apiGet, apiPost } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import { logAudit } from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import BaseDrawer from "@/components/BaseDrawer.vue";
import BaseModal from "@/components/BaseModal.vue";

interface MatrixRow {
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

export interface SessionItem {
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
const profileDrawerOpen = ref(false);
const editingGroupId = ref("");
const savingProfile = ref(false);
const profileForm = reactive({
  presence_knob: "",
  debounce_seconds: "" as string | number,
  shadow_mode: "inherit" as "inherit" | "true" | "false",
});

// Copy Group Profile Modal
const copyModalOpen = ref(false);
const copySourceGroupId = ref("");
const copyTargets = ref<string[]>([]);
const copyBusy = ref(false);

async function loadMatrix() {
  matrixLoading.value = true;
  try {
    const res = await apiGet<{ items?: MatrixRow[] }>(`${props.apiPrefix}/matrix`);
    matrixRows.value = res?.items ?? [];
  } catch (err) {
    pushToast(`加载多群状态矩阵失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    matrixLoading.value = false;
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
      ...props.sessions.map((s) => s.group_id).filter((g): g is string => Boolean(g)),
      ...matrixRows.value.map((r) => r.group_id).filter(Boolean),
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

async function toggleSession(s: SessionItem, enabled: boolean) {
  const gid = s.group_id || s.umo;
  if (!enabled) {
    const ok = await confirmAction({
      title: "暂停群聊接管",
      target: gid,
      message: `确认暂停群聊 ${gid} 的群间动态接管吗？暂停期间 Bot 将不再主动参与该群节奏调度。`,
      confirmLabel: "确认暂停",
      danger: true,
    });
    if (!ok) {
      emit("refresh");
      return;
    }
  }
  busyKey.value = `toggle:${s.umo}`;
  try {
    await apiPost(`${props.apiPrefix}/session/toggle`, { group_id: gid, enabled });
    pushToast(enabled ? `已启用群聊 ${gid}` : `已暂停接管群聊 ${gid}`, "success");
    emit("refresh");
  } catch (err) {
    pushToast(`切换失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    busyKey.value = "";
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
  editingGroupId.value = s.group_id || s.umo;
  const ov = s.profile_override;
  profileForm.presence_knob = ov?.presence_knob || "";
  profileForm.debounce_seconds = ov?.debounce_seconds ?? "";
  profileForm.shadow_mode =
    ov?.shadow_mode === true ? "true" : ov?.shadow_mode === false ? "false" : "inherit";
  profileDrawerOpen.value = true;
}

async function saveGroupProfile(clear = false) {
  if (!editingGroupId.value) return;
  if (clear) {
    const ok = await confirmAction({
      title: "清除单群独立覆盖",
      target: editingGroupId.value,
      message: "清除后该群将重新继承全局核心调度配置。",
      confirmLabel: "确认清除",
      danger: true,
    });
    if (!ok) return;
  }
  savingProfile.value = true;
  try {
    if (clear) {
      await apiPost(`${props.apiPrefix}/group_profile`, {
        group_id: editingGroupId.value,
        clear: true,
      });
      pushToast(`已清除群聊 ${editingGroupId.value} 的独立覆盖`, "success");
    } else {
      const payload: Record<string, unknown> = { group_id: editingGroupId.value };
      const clearKeys: string[] = [];
      if (profileForm.presence_knob) {
        payload.presence_knob = profileForm.presence_knob;
      } else {
        clearKeys.push("presence_knob");
      }
      if (profileForm.debounce_seconds !== "" && Number.isFinite(Number(profileForm.debounce_seconds))) {
        payload.debounce_seconds = Number(profileForm.debounce_seconds);
      } else {
        clearKeys.push("debounce_seconds");
      }
      if (profileForm.shadow_mode !== "inherit") {
        payload.shadow_mode = profileForm.shadow_mode === "true";
      } else {
        clearKeys.push("shadow_mode");
      }
      if (clearKeys.length === 3) {
        payload.clear = true;
      } else if (clearKeys.length > 0) {
        payload.clear_keys = clearKeys;
      }
      await apiPost(`${props.apiPrefix}/group_profile`, payload);
      pushToast(
        clearKeys.length === 3
          ? `已清除群聊 ${editingGroupId.value} 的独立覆盖`
          : `已保存群聊 ${editingGroupId.value} 独立策略`,
        "success",
      );
    }
    profileDrawerOpen.value = false;
    emit("refresh");
  } catch (err) {
    pushToast(`保存失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    savingProfile.value = false;
  }
}

function openCopyProfileModal(groupId: string) {
  copySourceGroupId.value = groupId;
  copyTargets.value = [];
  copyModalOpen.value = true;
}

function toggleCopyTarget(gid: string) {
  if (copyTargets.value.includes(gid)) {
    copyTargets.value = copyTargets.value.filter((g) => g !== gid);
  } else {
    copyTargets.value = [...copyTargets.value, gid];
  }
}

async function submitCopyProfile() {
  if (!copySourceGroupId.value || !copyTargets.value.length) return;
  const ok = await confirmAction({
    title: "复制单群策略到其他群聊",
    target: `${copySourceGroupId.value} → ${copyTargets.value.length} 个目标群`,
    message: `确定将群 ${copySourceGroupId.value} 的独立覆盖策略复制到 ${copyTargets.value.join(", ")} 吗？目标群原有覆盖将被替换。`,
    confirmLabel: "确认复制",
    danger: false,
  });
  if (!ok) return;
  copyBusy.value = true;
  try {
    await apiPost(`${props.apiPrefix}/group_profile/copy`, {
      source_group_id: copySourceGroupId.value,
      target_group_ids: copyTargets.value,
    });
    void logAudit("core", "copy_group_profile", {
      source: copySourceGroupId.value,
      targets: copyTargets.value,
    });
    pushToast(`已成功复制策略到 ${copyTargets.value.length} 个群聊`, "success");
    copyModalOpen.value = false;
    emit("refresh");
  } catch (err) {
    pushToast(`复制策略失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    copyBusy.value = false;
  }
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

    <div class="grid-2" style="align-items: start">
      <!-- Live Group Sessions -->
      <section class="card stack grid-span-2">
        <div class="card-header" style="margin-bottom: 0">
          <div>
            <div class="eyebrow">MULTI-GROUP STATUS MATRIX</div>
            <h3 class="card-title">多群状态矩阵与实时会话控制</h3>
            <p class="card-desc">全局一览全部活跃与已配置群聊的接管状态、速率曲线、回复率、冷却与独立策略覆盖。</p>
          </div>
          <div class="row">
            <div class="subtabs" style="padding: 3px">
              <button class="subtab" style="padding: 4px 10px; font-size: 12px" :class="{ active: viewMode === 'matrix' }" @click="viewMode = 'matrix'">
                多群矩阵（{{ matrixRows.length || sessions.length }}）
              </button>
              <button class="subtab" style="padding: 4px 10px; font-size: 12px" :class="{ active: viewMode === 'cards' }" @click="viewMode = 'cards'">
                会话卡片（{{ sessions.length }}）
              </button>
            </div>
          </div>
        </div>

        <!-- Multi-Group Status Matrix Table -->
        <div v-if="viewMode === 'matrix' && matrixRows.length" class="matrix-table-wrap">
          <table class="matrix-table">
            <thead>
              <tr>
                <th>群聊 / UMO</th>
                <th>接管</th>
                <th>存在感 / 氛围</th>
                <th>活跃曲线 (MPM)</th>
                <th>回合 / 回复率</th>
                <th>状态</th>
                <th style="text-align: right">快捷操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="m in matrixRows" :key="m.umo || m.group_id">
                <td>
                  <div class="row" style="gap: 6px">
                    <span class="pulse-dot" :class="{ 'is-warn': !m.live }" style="width: 6px; height: 6px" />
                    <strong class="mono">{{ m.group_id || m.umo }}</strong>
                    <span v-if="m.has_override" class="badge badge-terracotta" style="font-size: 10px">独立策略</span>
                  </div>
                  <div class="mono muted" style="font-size: 10.5px">{{ m.umo }}</div>
                </td>
                <td>
                  <label class="switch-control" title="启停接管">
                    <input
                      type="checkbox"
                      :checked="m.takeover_enabled"
                      :disabled="busyKey === `toggle:${m.umo}`"
                      @change="toggleSession({ umo: m.umo, group_id: m.group_id }, ($event.target as HTMLInputElement).checked)"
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
                  <span v-if="m.cooldown_remaining_s > 0" class="badge badge-danger">冷却 {{ m.cooldown_remaining_s }}s</span>
                  <span v-else-if="m.shadow_mode" class="badge badge-warn">影子</span>
                  <span v-else class="badge badge-accent">正常</span>
                </td>
                <td style="text-align: right; white-space: nowrap">
                  <div class="row" style="justify-content: flex-end; gap: 5px">
                    <button class="btn btn-sm" @click="emit('inspectGraph', m.umo)">图谱</button>
                    <button
                      class="btn btn-sm"
                      @click="openGroupProfile({ umo: m.umo, group_id: m.group_id, profile_override: m.profile_override })"
                    >
                      策略
                    </button>
                    <button
                      v-if="m.has_override && allGroupIds.length > 1"
                      class="btn btn-sm"
                      title="复制策略到他群"
                      @click="openCopyProfileModal(m.group_id)"
                    >
                      <AppIcon name="copy" :size="12" />
                    </button>
                    <button class="btn btn-sm btn-danger" @click="resetSession(m.umo)">重置</button>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>

        <div v-else-if="sessions.length" class="grid-2">
          <article v-for="s in sessions" :key="s.umo" class="card-subtle stack" style="gap: 10px">
            <div class="row-between" style="align-items: flex-start; gap: 10px">
              <div style="min-width: 0; flex: 1">
                <div class="row" style="flex-wrap: wrap">
                  <strong class="mono" style="word-break: break-all">{{ s.umo }}</strong>
                  <span v-if="s.profile_override" class="badge badge-terracotta">独立策略</span>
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

                <label v-if="s.group_id" class="switch-control" title="启停该群接管">
                  <input
                    type="checkbox"
                    :checked="s.takeover_enabled !== false"
                    :disabled="busyKey === `toggle:${s.umo}`"
                    @change="toggleSession(s, ($event.target as HTMLInputElement).checked)"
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
                <button class="btn btn-sm" @click="openGroupProfile(s)">
                  <AppIcon name="sliders" :size="12" /> 策略
                </button>
                <button
                  v-if="s.group_id && s.profile_override && allGroupIds.length > 1"
                  class="btn btn-sm"
                  title="将该群策略复制到其他群"
                  @click="openCopyProfileModal(s.group_id)"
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
        <div v-else class="empty-state">
          <AppIcon name="message" :size="24" />
          <span>暂未记录到活跃群聊会话。</span>
        </div>
      </section>
    </div>

    <!-- Runtime Health & Budget Breakdown -->
    <section v-if="health" class="card stack">
      <div class="card-header" style="margin-bottom: 0">
        <div>
          <h3 class="card-title">运行健康与预算诊断</h3>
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
      title="单群独立策略覆盖"
      :subtitle="`目标群聊：${editingGroupId}`"
      @close="profileDrawerOpen = false"
    >
      <div class="stack">
        <label class="field">
          <span class="field-label">存在感档位覆盖</span>
          <select v-model="profileForm.presence_knob" class="select">
            <option value="">跟随全局默认</option>
            <option value="ghost">安静（ghost）</option>
            <option value="sensible">懂事（sensible）</option>
            <option value="lively">健谈（lively）</option>
          </select>
        </label>

        <label class="field">
          <span class="field-label">碎发防抖窗口覆盖（秒，留空继承全局）</span>
          <input
            v-model="profileForm.debounce_seconds"
            type="number"
            step="any"
            min="0.1"
            max="15"
            class="input"
            placeholder="例如 2.5"
          />
        </label>

        <label class="field">
          <span class="field-label">影子模式覆盖</span>
          <select v-model="profileForm.shadow_mode" class="select">
            <option value="inherit">跟随全局默认</option>
            <option value="true">强制影子模式（仅决策不发）</option>
            <option value="false">强制正式发言</option>
          </select>
        </label>
      </div>

      <template #footer>
        <button class="btn btn-danger" :disabled="savingProfile" @click="saveGroupProfile(true)">
          清除覆盖
        </button>
        <button
          v-if="allGroupIds.length > 1"
          class="btn"
          :disabled="savingProfile"
          @click="
            profileDrawerOpen = false;
            openCopyProfileModal(editingGroupId);
          "
        >
          <AppIcon name="copy" :size="13" /> 复制到他群
        </button>
        <button class="btn" @click="profileDrawerOpen = false">取消</button>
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
      @close="copyModalOpen = false"
    >
      <p class="card-desc" style="margin: 0">选择要接收此独立策略的目标群聊（可多选）：</p>
      <div class="stack" style="gap: 8px">
        <label
          v-for="gid in allGroupIds.filter((g) => g !== copySourceGroupId)"
          :key="gid"
          class="switch-row"
        >
          <span class="mono" style="font-weight: 600">{{ gid }}</span>
          <input
            type="checkbox"
            :checked="copyTargets.includes(gid)"
            style="width: 17px; height: 17px; accent-color: var(--ds-accent)"
            @change="toggleCopyTarget(gid)"
          />
        </label>
      </div>
      <template #footer>
        <button class="btn" @click="copyModalOpen = false">取消</button>
        <button class="btn btn-primary" :disabled="copyBusy || !copyTargets.length" @click="submitCopyProfile">
          {{ copyBusy ? "复制中..." : `复制到已选 ${copyTargets.length} 个群` }}
        </button>
      </template>
    </BaseModal>
  </div>
</template>
