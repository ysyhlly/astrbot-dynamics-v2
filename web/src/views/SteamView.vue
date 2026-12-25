<script setup lang="ts">
import { navigate } from "@/composables/consoleNavigation";
import { computed, onMounted, reactive, ref, watch } from "vue";
import { apiGet, apiPost, resolveClampedPageOffset } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import { useLatestRequest } from "@/composables/useLatestRequest";
import { confirmDiscardDirty, copyText as copyToClipboard, logAudit } from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import BaseDrawer from "@/components/BaseDrawer.vue";
import SchemaConfigEditor from "@/components/SchemaConfigEditor.vue";

interface SteamActivePlayer {
  steam_id: string;
  player_name?: string;
  qq_id?: string;
  avatar_url?: string;
  game_id?: string;
  game_name?: string;
  cover_url?: string;
  started_at?: number;
  duration_sec?: number;
  duration_text?: string;
  groups?: string[];
}

interface SteamGroupItem {
  group_id: string;
  notify_session?: string;
  monitor_enabled?: boolean;
  achievement_enabled?: boolean;
  rank_push_enabled?: boolean;
  rank_push_global?: boolean;
  updated_at?: number;
  player_count?: number;
  playing_count?: number;
}

interface SteamOverview {
  enabled?: boolean;
  polling?: boolean;
  last_poll_at?: number;
  last_success_at?: number;
  retry_at?: number;
  unknown_count?: number;
  last_error?: string;
  api_key_set?: boolean;
  total_bindings?: number;
  online_count?: number;
  playing_count?: number;
  active_players?: SteamActivePlayer[];
  groups?: SteamGroupItem[];
}

interface SteamBindingItem {
  steam_id: string;
  qq_id?: string;
  nickname?: string;
  last_persona_name?: string;
  last_avatar_url?: string;
  display_name?: string;
  updated_at?: number;
  groups?: string[];
  online_state?: number;
  last_confirmed_at?: number;
  status_known?: boolean;
  online_label?: string;
  is_online?: boolean;
  is_playing?: boolean;
  current_game_id?: string;
  current_game_name?: string;
  playing_duration_text?: string;
}

interface SteamSessionItem {
  id: number | string;
  steam_id: string;
  player_name?: string;
  avatar_url?: string;
  game_id?: string;
  game_name?: string;
  started_at?: number;
  ended_at?: number;
  duration_sec?: number;
  duration_min?: number;
  duration_text?: string;
  source?: string;
}

interface SteamLeaderboardRow {
  steam_id: string;
  player_name?: string;
  avatar_url?: string;
  total_seconds?: number;
  total_minutes?: number;
  duration_text?: string;
  top_game_id?: string;
  top_game_name?: string;
}

interface SteamTopGameRow {
  game_id?: string;
  game_name?: string;
  total_seconds?: number;
  total_minutes?: number;
  duration_text?: string;
  player_count?: number;
}

interface SteamAchievementItem {
  id: number | string;
  steam_id: string;
  player_name?: string;
  game_id?: string;
  game_name?: string;
  apiname?: string;
  display_name?: string;
  description?: string;
  icon_url?: string;
  global_percent?: number;
  unlocked_at?: number;
  time_source?: "steam" | "observed" | "legacy";
}

const props = defineProps<{ apiPrefix: string }>();

const PERIOD_OPTIONS = [
  { id: "today", label: "今日" },
  { id: "yesterday", label: "昨日" },
  { id: "week", label: "本周" },
  { id: "month", label: "本月" },
  { id: "30d", label: "近 30 天" },
  { id: "all", label: "全部" },
] as const;

type SteamSubtab = "bindings" | "sessions" | "achievements" | "config";
const subtab = ref<SteamSubtab>("bindings");

async function selectSubtab(next: SteamSubtab) {
  if (next === subtab.value) return;
  if (typeof navigate === "function" ? await navigate({tab:"steam", sub:next}) : await confirmDiscardDirty("切换子标签页")) subtab.value = next;
}
const loading = ref(false);
const pollingBusy = ref(false);
const groupFilter = ref("");

const overview = ref<SteamOverview>({});
const bindings = ref<SteamBindingItem[]>([]);
const bindingsTotal = ref(0);
const bindingSearch = ref("");
const failedAvatars = reactive<Record<string, boolean>>({});
const failedCovers = reactive<Record<string, boolean>>({});

// Sessions & Leaderboard
const SESSION_LIMIT = 30;
const sessionPeriod = ref<string>("week");
const sessionOffset = ref(0);
const sessions = ref<SteamSessionItem[]>([]);
const sessionsTotal = ref(0);
const periodLabel = ref("本周");
const dateLabel = ref("");
const leaderboard = ref<SteamLeaderboardRow[]>([]);
const topGames = ref<SteamTopGameRow[]>([]);
const beginSessions = useLatestRequest();
const beginAchievements = useLatestRequest();

// Achievements
const achievements = ref<SteamAchievementItem[]>([]);
const achievementsTotal = ref(0);
let bindingRequest = 0;

// Bind Drawer
const bindDrawerOpen = ref(false);
const bindSaving = ref(false);
const bindForm = reactive({
  steam_input: "",
  group_id: "",
  qq_id: "",
  nickname: "",
});

const groups = computed(() => overview.value.groups ?? []);
const quickGroups = computed(() => groups.value.slice(0, 5));

const activePlayers = computed(() => {
  const list = overview.value.active_players ?? [];
  if (!groupFilter.value) return list;
  return list.filter((p) => (p.groups ?? []).includes(groupFilter.value));
});

const filteredBindings = computed(() => {
  const q = bindingSearch.value.trim().toLowerCase();
  if (!q) return bindings.value;
  return bindings.value.filter((b) => {
    const hay = `${b.display_name || ""} ${b.nickname || ""} ${b.last_persona_name || ""} ${b.steam_id} ${b.qq_id || ""} ${b.current_game_name || ""}`.toLowerCase();
    return hay.includes(q);
  });
});

const activeGroupObj = computed(() =>
  groupFilter.value ? groups.value.find((g) => g.group_id === groupFilter.value) ?? null : null
);

const maxLeaderboardSec = computed(() =>
  Math.max(1, ...leaderboard.value.map((r) => Number(r.total_seconds || 0)))
);

const maxTopGameSec = computed(() =>
  Math.max(1, ...topGames.value.map((g) => Number(g.total_seconds || 0)))
);

function monogram(name?: string): string {
  const chars = Array.from((name || "").trim());
  if (!chars.length) return "?";
  const c = chars[0];
  return /[a-z]/.test(c) ? c.toUpperCase() : c;
}

function formatTs(ts?: number): string {
  if (!ts) return "—";
  try {
    return new Date(ts * (ts > 1e12 ? 1 : 1000)).toLocaleString("zh-CN", {
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
    });
  } catch {
    return "—";
  }
}

function pctBar(val?: number, max = 1): number {
  const n = Number(val || 0);
  if (n <= 0 || max <= 0) return 4;
  return Math.max(6, Math.min(100, Math.round((n / max) * 100)));
}

async function copyText(text: string, label: string) {
  const ok = await copyToClipboard(text);
  if (ok) {
    pushToast(`已复制${label}：${text}`, "success");
  } else {
    pushToast("复制失败：浏览器限制剪贴板访问，请手动选中复制", "error");
  }
}

async function loadOverview() {
  try {
    const res = await apiGet<SteamOverview>(`${props.apiPrefix}/overview`);
    overview.value = res ?? {};
  } catch (err) {
    pushToast(`加载 Steam 总览失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function loadBindings() {
  const request = ++bindingRequest;
  try {
    const res = await apiGet<{ items?: SteamBindingItem[]; total?: number }>(`${props.apiPrefix}/bindings`, {
      group_id: groupFilter.value || undefined,
    });
    if (request !== bindingRequest) return;
    bindings.value = res?.items ?? [];
    bindingsTotal.value = res?.total ?? bindings.value.length;
  } catch (err) {
    if (request === bindingRequest) pushToast(`加载 Steam 绑定失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function loadSessions(resetOffset = false, allowClampRetry = true) {
  const latest = beginSessions();
  const prefix = props.apiPrefix;
  const group = groupFilter.value;
  const period = sessionPeriod.value;
  if (resetOffset) {
    sessionOffset.value = 0;
    sessions.value = [];
    sessionsTotal.value = 0;
    leaderboard.value = [];
    topGames.value = [];
    periodLabel.value = PERIOD_OPTIONS.find(opt => opt.id === period)?.label ?? period;
    dateLabel.value = "";
  }
  const offset = sessionOffset.value;
  const current = () => latest() && prefix === props.apiPrefix && group === groupFilter.value
    && period === sessionPeriod.value && offset === sessionOffset.value;
  try {
    const res = await apiGet<{
      items?: SteamSessionItem[];
      total?: number;
      period?: string;
      period_label?: string;
      date_label?: string;
      leaderboard?: SteamLeaderboardRow[];
      top_games?: SteamTopGameRow[];
    }>(`${prefix}/sessions`, {
      group_id: group || undefined,
      period,
      limit: SESSION_LIMIT,
      offset,
    });
    if (!current()) return;
    if (res?.period && res.period !== period) throw Error("返回的统计周期与请求不符");
    const items = res?.items ?? [];
    const total = res?.total ?? items.length;
    sessions.value = items;
    sessionsTotal.value = total;
    periodLabel.value = res?.period_label || period;
    dateLabel.value = res?.date_label || "";
    leaderboard.value = res?.leaderboard ?? [];
    topGames.value = res?.top_games ?? [];
    const clamped = resolveClampedPageOffset(offset, items.length, total, SESSION_LIMIT);
    if (clamped.nextOffset !== offset) {
      sessionOffset.value = clamped.nextOffset;
      if (clamped.shouldReload && allowClampRetry) {
        await loadSessions(false, false);
      }
    }
  } catch (err) {
    if (!current()) return;
    pushToast(`加载游玩记录失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function loadAchievements() {
  const latest = beginAchievements();
  const group = groupFilter.value;
  try {
    const res = await apiGet<{ items?: SteamAchievementItem[]; total?: number }>(
      `${props.apiPrefix}/achievements`,
      {
        group_id: group || undefined,
        limit: 40,
      },
    );
    if (!latest() || group !== groupFilter.value) return;
    achievements.value = res?.items ?? [];
    achievementsTotal.value = res?.total ?? achievements.value.length;
  } catch (err) {
    if (!latest() || group !== groupFilter.value) return;
    pushToast(`加载成就动态失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

function reloadGroupRecords() {
  // Membership is part of every record filter. Invalidate before awaiting the
  // refresh so a failed request cannot leave the previous group's rows visible.
  bindings.value = [];
  bindingsTotal.value = 0;
  sessions.value = [];
  sessionsTotal.value = 0;
  leaderboard.value = [];
  topGames.value = [];
  achievements.value = [];
  achievementsTotal.value = 0;
  return Promise.all([loadBindings(), loadSessions(true), loadAchievements()]);
}

async function refreshAll() {
  loading.value = true;
  try {
    await Promise.all([loadOverview(), loadBindings(), loadSessions(), loadAchievements()]);
  } finally {
    loading.value = false;
  }
}

async function pollNow() {
  pollingBusy.value = true;
  try {
    const res = await apiPost<{
      polled?: number;
      online_count?: number;
      playing_count?: number;
      failed_count?: number;
      achievements_unlocked?: number;
      error?: string;
      overview?: SteamOverview;
    }>(`${props.apiPrefix}/poll`, { notify: false });
    if (res?.overview) overview.value = res.overview;
    if (res?.error) {
      pushToast(`轮询失败：${res.error}`, "error");
    } else if ((res?.failed_count ?? 0) > 0 && (res?.polled ?? 0) === 0) {
      pushToast(`轮询失败：共 ${res.failed_count} 位玩家查询异常`, "error");
    } else {
      pushToast(
        `已轮询 ${res?.polled ?? 0} 位玩家：在线 ${res?.online_count ?? 0} · 游玩中 ${res?.playing_count ?? 0}` +
          (res?.achievements_unlocked ? ` · 新成就 ${res.achievements_unlocked}` : "") +
          (res?.failed_count ? ` · 失败 ${res.failed_count}` : ""),
        "success",
      );
    }
    await Promise.all([loadBindings(), loadSessions(), loadAchievements()]);
  } catch (err) {
    pushToast(`手动轮询失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    pollingBusy.value = false;
  }
}

function openAddBindingDrawer() {
  bindForm.steam_input = "";
  bindForm.group_id = groupFilter.value || groups.value[0]?.group_id || "";
  bindForm.qq_id = "";
  bindForm.nickname = "";
  bindDrawerOpen.value = true;
}

async function submitBinding() {
  if (!bindForm.steam_input.trim()) {
    pushToast("请填写 SteamID64、自定义 URL 或 Steam 主页链接", "error");
    return;
  }
  bindSaving.value = true;
  try {
    await apiPost(`${props.apiPrefix}/bindings`, {
      action: "upsert",
      steam_input: bindForm.steam_input.trim(),
      group_id: bindForm.group_id.trim() || undefined,
      qq_id: bindForm.qq_id.trim() || undefined,
      nickname: bindForm.nickname.trim() || undefined,
    });
    void logAudit("steam", "upsert_binding", {
      steam_input: bindForm.steam_input.trim(),
      group_id: bindForm.group_id.trim() || "global",
    });
    pushToast("已保存 Steam 账号绑定", "success");
    bindDrawerOpen.value = false;
    await Promise.all([loadOverview(), reloadGroupRecords()]);
  } catch (err) {
    pushToast(`绑定失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    bindSaving.value = false;
  }
}

async function deleteBinding(item: SteamBindingItem) {
  const group = groupFilter.value;
  const scopeLabel = group ? `群 ${group}` : "全局所有群";
  const ok = await confirmAction({
    title: "解除 Steam 账号绑定",
    target: `${item.display_name || item.steam_id} (${item.steam_id})`,
    message: `确定从「${scopeLabel}」解除该 Steam 账号的监控绑定吗？历史游玩记录不会被清空。`,
    confirmLabel: "确认解绑",
    danger: true,
  });
  if (!ok) return;
  try {
    await apiPost(`${props.apiPrefix}/bindings`, {
      action: "delete",
      steam_id: item.steam_id,
      group_id: group || undefined,
    });
    void logAudit("steam", "delete_binding", {
      steam_id: item.steam_id,
      group_id: group || "all",
    });
    pushToast(`已解绑 ${item.display_name || item.steam_id}`, "success");
    await Promise.all([loadOverview(), reloadGroupRecords()]);
  } catch (err) {
    pushToast(`解绑失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

const groupToggleBusy = ref("");

async function toggleGroupFlag(
  grp: SteamGroupItem,
  field: "monitor_enabled" | "achievement_enabled" | "rank_push_enabled",
) {
  const lockKey = `${grp.group_id}:${field}`;
  if (groupToggleBusy.value) return;
  groupToggleBusy.value = lockKey;
  const nextVal = !grp[field];
  try {
    await apiPost(`${props.apiPrefix}/bindings`, {
      action: "toggle_group",
      group_id: grp.group_id,
      [field]: nextVal,
    });
    void logAudit("steam", "toggle_group_flag", { group_id: grp.group_id, field, value: nextVal });
    pushToast(`已更新群 ${grp.group_id} 监控开关`, "success");
    await loadOverview();
  } catch (err) {
    pushToast(`切换群开关失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    groupToggleBusy.value = "";
  }
}

function selectGroup(next: string) {
  groupFilter.value = next;
}

function selectPeriod(p: string) {
  sessionPeriod.value = p;
  void loadSessions(true);
}

function pageSessions(delta: number) {
  const next = Math.max(0, sessionOffset.value + delta * SESSION_LIMIT);
  if (next >= sessionsTotal.value && delta > 0) return;
  sessionOffset.value = next;
  void loadSessions();
}

watch(groupFilter, () => {
  void reloadGroupRecords();
});

onMounted(() => {
  void refreshAll();
});
</script>

<template>
  <div class="stack">
    <!-- Header -->
    <div class="row-between" style="flex-wrap: wrap; gap: 10px">
      <div>
        <h2 class="section-heading">Steam 状态监控 · 游玩实况与时长档案</h2>
        <p class="card-desc">
          实时追踪群友 Steam 在线与游戏开玩状态、统计各时段游玩时长榜与成就解锁，并在群聊中自然感知队友动向。
        </p>
      </div>
      <div class="row">
        <button class="btn btn-primary" :disabled="pollingBusy" @click="pollNow">
          <AppIcon name="zap" :size="14" />
          <span>{{ pollingBusy ? "轮询中..." : "立即轮询" }}</span>
        </button>
        <button class="btn" :disabled="loading" @click="refreshAll">
          <AppIcon name="refresh" :size="14" />
          <span>刷新</span>
        </button>
      </div>
    </div>

    <!-- Warning Banners -->
    <div v-if="overview.api_key_set === false" class="alert alert-warn row-between">
      <div class="row">
        <AppIcon name="alert" :size="16" style="flex: none" />
        <span>尚未配置 <strong>Steam Web API Key</strong>，后台轮询暂无法拉取线上状态。</span>
      </div>
      <button class="btn btn-sm" @click="selectSubtab('config')">前往配置</button>
    </div>
    <div v-else-if="overview.last_error" class="alert alert-danger row">
      <AppIcon name="alert" :size="16" style="flex: none" />
      <span>最近轮询异常：{{ overview.last_error }}</span>
    </div>

    <!-- Unified 4-Col Hairline KPI Strip -->
    <div class="kpi-strip">
      <div class="kpi-cell">
        <div class="kpi-cell-label">
          <span>当前游玩</span>
          <AppIcon name="gamepad" :size="14" />
        </div>
        <div class="kpi-cell-value">{{ overview.playing_count ?? 0 }}</div>
        <div class="kpi-cell-sub">正在 Steam 游戏中</div>
      </div>

      <div class="kpi-cell">
        <div class="kpi-cell-label">
          <span>在线人数</span>
          <AppIcon name="users" :size="14" />
        </div>
        <div class="kpi-cell-value">{{ overview.online_count ?? 0 }}</div>
        <div class="kpi-cell-sub">在线 / 忙碌 / 离开状态</div>
      </div>

      <div class="kpi-cell">
        <div class="kpi-cell-label">
          <span>已绑定账号</span>
          <AppIcon name="shield" :size="14" />
        </div>
        <div class="kpi-cell-value">{{ overview.total_bindings ?? 0 }}</div>
        <div class="kpi-cell-sub">覆盖 {{ groups.length }} 个监控群聊</div>
      </div>

      <div class="kpi-cell">
        <div class="kpi-cell-label">
          <span>轮询状态</span>
          <AppIcon name="activity" :size="14" />
        </div>
        <div class="kpi-cell-value" style="font-size: 18px">
          {{ overview.enabled === false ? "已暂停" : overview.retry_at ? "等待重试" : overview.polling ? "轮询中" : "运行中" }}
        </div>
        <div class="kpi-cell-sub">
          最后尝试 {{ formatTs(overview.last_poll_at) }}<br />
          最近有数据 {{ formatTs(overview.last_success_at) }}
          <template v-if="overview.retry_at"><br />预计重试 {{ formatTs(overview.retry_at) }}</template>
        </div>
      </div>
    </div>

    <!-- Live Playing Showcase -->
    <section class="card stack" style="gap: 12px">
      <div class="row-between" style="flex-wrap: wrap; gap: 8px">
        <div class="row" style="gap: 8px">
          <span class="pulse-dot" :class="{ 'is-warn': !activePlayers.length }" />
          <h3 class="card-title">正在游玩实况（{{ activePlayers.length }}）</h3>
        </div>
        <span class="muted" style="font-size: 12px">仅展示已确认状态 · {{ overview.unknown_count ?? 0 }} 人未知</span>
      </div>

      <div v-if="activePlayers.length" class="grid-3">
        <article
          v-for="p in activePlayers"
          :key="p.steam_id"
          class="steam-playing-card card-subtle stack"
          style="gap: 10px"
        >
          <div v-if="p.cover_url && !failedCovers[p.steam_id]" class="steam-cover-wrap">
            <img
              :src="p.cover_url"
              :alt="p.game_name || 'Steam Game'"
              class="steam-cover-img"
              loading="lazy"
              @error="failedCovers[p.steam_id] = true"
            />
          </div>
          <div class="row" style="gap: 10px; align-items: center">
            <img
              v-if="p.avatar_url && !failedAvatars[`ap:${p.steam_id}`]"
              :src="p.avatar_url"
              :alt="p.player_name || p.steam_id"
              class="steam-avatar-img"
              @error="failedAvatars[`ap:${p.steam_id}`] = true"
            />
            <span v-else class="avatar-sm">{{ monogram(p.player_name || p.steam_id) }}</span>
            <div style="min-width: 0; flex: 1">
              <div class="row-between" style="gap: 6px">
                <strong style="overflow: hidden; text-overflow: ellipsis; white-space: nowrap">
                  {{ p.player_name || p.steam_id }}
                </strong>
                <span class="badge badge-accent" style="flex-shrink: 0">游玩中</span>
              </div>
              <div class="mono muted" style="font-size: 11px">
                {{ p.qq_id ? `QQ ${p.qq_id}` : p.steam_id }}
              </div>
            </div>
          </div>

          <div class="steam-game-banner">
            <AppIcon name="gamepad" :size="14" style="color: var(--ds-accent); flex: none" />
            <strong style="font-size: 13px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap">
              {{ p.game_name || `App ${p.game_id || "?"}` }}
            </strong>
          </div>

          <div class="row-between" style="flex-wrap: wrap; gap: 6px">
            <span class="badge badge-terracotta mono">已玩 {{ p.duration_text || "刚刚开始" }}</span>
            <div class="row" style="gap: 4px; flex-wrap: wrap">
              <span v-for="g in (p.groups || []).slice(0, 2)" :key="g" class="badge mono" style="font-size: 10.5px">
                {{ g }}
              </span>
            </div>
          </div>
        </article>
      </div>
      <div v-else class="muted" style="font-size: 13px; padding: 6px 2px">
        暂无已确认的游玩状态。点击右上角「立即轮询」可重新查询。
      </div>
    </section>

    <!-- Group Scope Switcher -->
    <div v-if="groups.length" class="card" style="padding: 12px 16px">
      <div class="row-between" style="flex-wrap: wrap; gap: 8px">
        <div class="chip-bar">
          <span class="muted" style="font-size: 12px; font-weight: 600; margin-right: 4px">群聊范围：</span>
          <button class="chip" :class="{ active: groupFilter === '' }" @click="selectGroup('')">
            全部群聊（{{ groups.length }}）
          </button>
          <button
            v-for="g in quickGroups"
            :key="g.group_id"
            class="chip mono"
            :class="{ active: groupFilter === g.group_id }"
            @click="selectGroup(g.group_id)"
          >
            <span>{{ g.group_id }}</span>
            <span class="muted" style="font-size: 11px">{{ g.player_count ?? 0 }}人</span>
          </button>
        </div>
        <select
          v-if="groups.length > 5"
          v-model="groupFilter"
          class="select mono"
          style="width: 210px"
        >
          <option value="">切换其他群聊...</option>
          <option v-for="g in groups" :key="g.group_id" :value="g.group_id">
            {{ g.group_id }} ({{ g.player_count ?? 0 }}人)
          </option>
        </select>
      </div>
    </div>

    <!-- Sub-tabs -->
    <div class="subtabs">
      <button class="subtab" :class="{ active: subtab === 'bindings' }" @click="selectSubtab('bindings')">
        <AppIcon name="users" :size="14" />
        <span>绑定管理</span>
        <span class="subtab-count">{{ bindingsTotal }}</span>
      </button>
      <button class="subtab" :class="{ active: subtab === 'sessions' }" @click="selectSubtab('sessions')">
        <AppIcon name="clock" :size="14" />
        <span>游玩记录与时长榜</span>
        <span v-if="sessionsTotal" class="subtab-count">{{ sessionsTotal }}</span>
      </button>
      <button class="subtab" :class="{ active: subtab === 'achievements' }" @click="selectSubtab('achievements')">
        <AppIcon name="star" :size="14" />
        <span>成就动态</span>
        <span v-if="achievementsTotal" class="subtab-count">{{ achievementsTotal }}</span>
      </button>
      <button class="subtab" :class="{ active: subtab === 'config' }" @click="selectSubtab('config')">
        <AppIcon name="sliders" :size="14" />
        <span>监控参数设置</span>
      </button>
    </div>

    <!-- 1. Bindings & Group Toggles -->
    <section v-if="subtab === 'bindings'" class="card stack">
      <div class="card-header" style="margin-bottom: 0; flex-wrap: wrap; gap: 10px">
        <div>
          <h3 class="card-title">Steam 账号绑定名录（{{ filteredBindings.length }}）</h3>
          <p class="card-desc">管理群成员与 SteamID64 的绑定映射，支持按群独立控制开玩与成就播报开关。</p>
        </div>
        <div class="row" style="flex-wrap: wrap">
          <input
            v-model="bindingSearch"
            type="text"
            class="input"
            style="width: 220px"
            placeholder="搜索玩家昵称、QQ 或 SteamID..."
          />
          <button class="btn btn-sm btn-primary" @click="openAddBindingDrawer">
            <AppIcon name="sparkles" :size="13" />
            <span>新增绑定</span>
          </button>
        </div>
      </div>

      <!-- Active Group Quick Policy Bar -->
      <div v-if="activeGroupObj" class="card-subtle row-between" style="flex-wrap: wrap; gap: 10px; padding: 10px 14px">
        <div class="row" style="gap: 8px">
          <span class="field-label">群 {{ activeGroupObj.group_id }} 播报开关</span>
          <span class="badge mono">{{ activeGroupObj.player_count ?? 0 }} 位绑定</span>
        </div>
        <div class="row" style="flex-wrap: wrap; gap: 6px">
          <button
            type="button"
            class="chip"
            :class="{ active: activeGroupObj.monitor_enabled !== false }"
            :disabled="Boolean(groupToggleBusy)"
            @click="toggleGroupFlag(activeGroupObj, 'monitor_enabled')"
          >
            游玩播报：{{ activeGroupObj.monitor_enabled !== false ? "开" : "关" }}
          </button>
          <button
            type="button"
            class="chip"
            :class="{ active: activeGroupObj.achievement_enabled !== false }"
            :disabled="Boolean(groupToggleBusy)"
            @click="toggleGroupFlag(activeGroupObj, 'achievement_enabled')"
          >
            成就播报：{{ activeGroupObj.achievement_enabled !== false ? "开" : "关" }}
          </button>
          <button
            type="button"
            class="chip"
            :class="{ active: Boolean(activeGroupObj.rank_push_enabled) }"
            :disabled="Boolean(groupToggleBusy)"
            @click="toggleGroupFlag(activeGroupObj, 'rank_push_enabled')"
          >
            定时榜单推送：{{ activeGroupObj.rank_push_enabled ? "开" : "关" }}
          </button>
        </div>
      </div>

      <div v-if="filteredBindings.length" class="grid-2">
        <article
          v-for="b in filteredBindings"
          :key="b.steam_id"
          class="card-subtle stack"
          style="gap: 9px"
        >
          <div class="row-between" style="align-items: flex-start; gap: 8px">
            <div class="row" style="gap: 10px; min-width: 0">
              <img
                v-if="b.last_avatar_url && !failedAvatars[`b:${b.steam_id}`]"
                :src="b.last_avatar_url"
                :alt="b.display_name || b.steam_id"
                class="steam-avatar-img"
                @error="failedAvatars[`b:${b.steam_id}`] = true"
              />
              <span v-else class="avatar-sm">{{ monogram(b.display_name || b.last_persona_name || b.steam_id) }}</span>
              <div style="min-width: 0">
                <div class="row" style="gap: 6px; flex-wrap: wrap">
                  <strong>{{ b.display_name || b.nickname || b.last_persona_name || b.steam_id }}</strong>
                  <span
                    class="badge"
                    :class="b.is_playing ? 'badge-accent' : b.is_online ? 'badge-info' : 'muted'"
                  >
                    {{ b.is_playing ? "游玩中" : b.online_label || (b.is_online ? "在线" : "未知") }}
                  </span>
                  <span v-if="!b.status_known && b.last_confirmed_at" class="muted">最后确认于 {{ formatTs(b.last_confirmed_at) }}</span>
                </div>
                <div class="row" style="gap: 6px; margin-top: 2px; flex-wrap: wrap">
                  <button
                    type="button"
                    class="mono muted steam-copy-btn"
                    title="点击复制 SteamID64"
                    @click="copyText(b.steam_id, 'SteamID64')"
                  >
                    {{ b.steam_id }}
                  </button>
                  <span v-if="b.qq_id" class="mono muted" style="font-size: 11px">· QQ {{ b.qq_id }}</span>
                </div>
              </div>
            </div>
            <button
              type="button"
              class="btn btn-sm btn-ghost"
              style="color: var(--ds-danger)"
              title="解除绑定"
              @click="deleteBinding(b)"
            >
              <AppIcon name="trash" :size="13" />
            </button>
          </div>

          <div v-if="b.is_playing && b.current_game_name" class="steam-game-banner">
            <AppIcon name="gamepad" :size="13" style="color: var(--ds-accent); flex: none" />
            <span style="font-size: 12.5px; font-weight: 600">{{ b.current_game_name }}</span>
            <span v-if="b.playing_duration_text" class="badge badge-terracotta mono" style="margin-left: auto">
              {{ b.playing_duration_text }}
            </span>
          </div>

          <div class="row-between" style="flex-wrap: wrap; gap: 6px">
            <div class="row" style="gap: 4px; flex-wrap: wrap">
              <span v-for="g in b.groups || []" :key="g" class="badge mono" style="font-size: 10.5px">
                群 {{ g }}
              </span>
              <span v-if="!(b.groups || []).length" class="muted" style="font-size: 11px">全局绑定</span>
            </div>
            <span class="muted mono" style="font-size: 11px">更新 {{ formatTs(b.updated_at) }}</span>
          </div>
        </article>
      </div>
      <div v-else class="empty-state">
        <AppIcon name="gamepad" :size="24" />
        <span>{{ loading ? "正在加载绑定列表..." : "当前筛选条件下暂无 Steam 绑定账号。" }}</span>
      </div>
    </section>

    <!-- 2. Sessions & Playtime Leaderboard -->
    <section v-else-if="subtab === 'sessions'" class="stack">
      <!-- Period Pills -->
      <div class="card" style="padding: 12px 16px">
        <div class="row-between" style="flex-wrap: wrap; gap: 8px">
          <div class="chip-bar">
            <span class="muted" style="font-size: 12px; font-weight: 600; margin-right: 4px">统计周期：</span>
            <button
              v-for="p in PERIOD_OPTIONS"
              :key="p.id"
              class="chip"
              :class="{ active: sessionPeriod === p.id }"
              @click="selectPeriod(p.id)"
            >
              {{ p.label }}
            </button>
          </div>
          <span v-if="dateLabel" class="badge mono">{{ periodLabel }} · {{ dateLabel }}</span>
        </div>
      </div>

      <!-- Leaderboards (Players + Top Games) -->
      <div class="grid-2" style="align-items: start">
        <section class="card stack">
          <div class="row-between">
            <h3 class="card-title">玩家时长榜（{{ periodLabel }}）</h3>
            <span class="badge badge-accent">Top {{ leaderboard.length }}</span>
          </div>
          <div v-if="leaderboard.length" class="stack" style="gap: 10px">
            <div v-for="(row, idx) in leaderboard.slice(0, 10)" :key="row.steam_id" class="stack" style="gap: 4px">
              <div class="row-between" style="font-size: 12.5px; gap: 8px">
                <div class="row" style="gap: 7px; min-width: 0">
                  <span class="badge mono" :class="idx < 3 ? 'badge-accent' : ''">#{{ idx + 1 }}</span>
                  <strong style="overflow: hidden; text-overflow: ellipsis; white-space: nowrap">
                    {{ row.player_name || row.steam_id }}
                  </strong>
                  <span v-if="row.top_game_name" class="muted" style="font-size: 11.5px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap">
                    常玩：{{ row.top_game_name }}
                  </span>
                </div>
                <strong class="mono" style="flex-shrink: 0">{{ row.duration_text || `${row.total_minutes ?? 0}分` }}</strong>
              </div>
              <div class="progress-track" style="height: 7px">
                <div
                  class="progress-fill"
                  :style="{ width: `${pctBar(row.total_seconds, maxLeaderboardSec)}%` }"
                />
              </div>
            </div>
          </div>
          <div v-else class="empty-state">本周期暂无玩家时长数据。</div>
        </section>

        <section class="card stack">
          <div class="row-between">
            <h3 class="card-title">热门游戏时长榜（{{ periodLabel }}）</h3>
            <span class="badge badge-terracotta">Top {{ topGames.length }}</span>
          </div>
          <div v-if="topGames.length" class="stack" style="gap: 10px">
            <div v-for="(g, idx) in topGames.slice(0, 10)" :key="g.game_id || g.game_name || idx" class="stack" style="gap: 4px">
              <div class="row-between" style="font-size: 12.5px; gap: 8px">
                <div class="row" style="gap: 7px; min-width: 0">
                  <span class="badge mono" :class="idx < 3 ? 'badge-terracotta' : ''">#{{ idx + 1 }}</span>
                  <strong style="overflow: hidden; text-overflow: ellipsis; white-space: nowrap">
                    {{ g.game_name || g.game_id }}
                  </strong>
                  <span v-if="g.player_count" class="badge" style="font-size: 10.5px">{{ g.player_count }} 人</span>
                </div>
                <strong class="mono" style="flex-shrink: 0">{{ g.duration_text || `${g.total_minutes ?? 0}分` }}</strong>
              </div>
              <div class="progress-track" style="height: 7px">
                <div
                  class="progress-fill is-terracotta"
                  :style="{ width: `${pctBar(g.total_seconds, maxTopGameSec)}%` }"
                />
              </div>
            </div>
          </div>
          <div v-else class="empty-state">本周期暂无热门游戏统计。</div>
        </section>
      </div>

      <!-- Recent Sessions Timeline -->
      <section class="card stack">
        <div class="row-between">
          <div>
            <h3 class="card-title">近期游玩记录</h3>
            <p class="card-desc">共记录 {{ sessionsTotal }} 场 Steam 游戏会话。</p>
          </div>
        </div>

        <div v-if="sessions.length" class="stack" style="gap: 8px">
          <article
            v-for="s in sessions"
            :key="s.id"
            class="card-subtle row-between"
            style="flex-wrap: wrap; gap: 8px; padding: 10px 14px"
          >
            <div class="row" style="gap: 9px; min-width: 200px">
              <img
                v-if="s.avatar_url && !failedAvatars[`s:${s.id}`]"
                :src="s.avatar_url"
                alt=""
                class="steam-avatar-xs"
                @error="failedAvatars[`s:${s.id}`] = true"
              />
              <span v-else class="avatar-sm" style="width: 28px; height: 28px; font-size: 12px">
                {{ monogram(s.player_name || s.steam_id) }}
              </span>
              <div>
                <div class="row" style="gap: 6px; flex-wrap: wrap">
                  <strong>{{ s.player_name || s.steam_id }}</strong>
                  <span class="muted">游玩</span>
                  <span class="badge badge-info">{{ s.game_name || s.game_id }}</span>
                </div>
                <div class="muted mono" style="font-size: 11px; margin-top: 2px">
                  {{ formatTs(s.started_at) }} → {{ formatTs(s.ended_at) }}
                </div>
              </div>
            </div>
            <div class="row" style="gap: 6px">
              <span class="badge badge-accent mono">{{ s.duration_text || `${s.duration_min ?? 0} 分钟` }}</span>
              <span v-if="s.source" class="badge muted" style="font-size: 10.5px">{{ s.source }}</span>
            </div>
          </article>
        </div>
        <div v-else class="empty-state">本周期暂无已结束的游玩会话记录。</div>

        <div
          v-if="sessionsTotal > SESSION_LIMIT || sessionOffset > 0"
          class="row-between"
          style="padding-top: 8px; border-top: 1px solid var(--ds-border)"
        >
          <span class="muted" style="font-size: 12px">
            第 {{ Math.floor(sessionOffset / SESSION_LIMIT) + 1 }} /
            {{ Math.max(1, Math.ceil(sessionsTotal / SESSION_LIMIT)) }} 页 · 共 {{ sessionsTotal }} 条
          </span>
          <div class="row">
            <button class="btn btn-sm" :disabled="sessionOffset <= 0 || loading" @click="pageSessions(-1)">
              上一页
            </button>
            <button
              class="btn btn-sm"
              :disabled="sessionOffset + SESSION_LIMIT >= sessionsTotal || loading"
              @click="pageSessions(1)"
            >
              下一页
            </button>
          </div>
        </div>
      </section>
    </section>

    <!-- 3. Achievements Feed -->
    <section v-else-if="subtab === 'achievements'" class="card stack">
      <div class="card-header" style="margin-bottom: 0">
        <div>
          <h3 class="card-title">近期解锁成就动态（{{ achievementsTotal }}）</h3>
          <p class="card-desc">追踪群友在 Steam 游戏中达成的最新与稀有成就。</p>
        </div>
      </div>

      <div v-if="achievements.length" class="grid-2">
        <article
          v-for="a in achievements"
          :key="a.id"
          class="card-subtle row"
          style="gap: 12px; align-items: flex-start"
        >
          <img
            v-if="a.icon_url && !failedAvatars[`ach:${a.id}`]"
            :src="a.icon_url"
            :alt="a.display_name || 'Achievement'"
            class="steam-ach-icon"
            @error="failedAvatars[`ach:${a.id}`] = true"
          />
          <span v-else class="steam-ach-fallback">
            <AppIcon name="star" :size="18" />
          </span>
          <div class="stack" style="gap: 4px; min-width: 0; flex: 1">
            <div class="row-between" style="gap: 6px; flex-wrap: wrap">
              <strong style="font-size: 13.5px">{{ a.display_name || a.apiname }}</strong>
              <span
                v-if="a.global_percent != null"
                class="badge mono"
                :class="a.global_percent < 10 ? 'badge-terracotta' : 'badge-info'"
              >
                全球 {{ Number(a.global_percent).toFixed(1) }}%
              </span>
            </div>
            <p v-if="a.description" class="muted" style="margin: 0; font-size: 12px; line-height: 1.45">
              {{ a.description }}
            </p>
            <div class="row-between" style="flex-wrap: wrap; gap: 6px; margin-top: 2px">
              <div class="row" style="gap: 5px; flex-wrap: wrap">
                <span class="badge badge-accent">{{ a.player_name || a.steam_id }}</span>
                <span v-if="a.game_name" class="badge">{{ a.game_name }}</span>
              </div>
              <span class="muted mono" style="font-size: 11px">
                {{ a.time_source === "observed" ? "发现于" : a.time_source === "steam" ? "解锁于" : "记录于" }}
                {{ formatTs(a.unlocked_at) }}
              </span>
            </div>
          </div>
        </article>
      </div>
      <div v-else class="empty-state">
        <AppIcon name="star" :size="24" />
        <span>暂未捕捉到新的 Steam 成就解锁记录。</span>
      </div>
    </section>

    <!-- 4. Steam Monitor Config (Protected by SafetyLockBar + Masked Secrets) -->
    <SchemaConfigEditor
      v-else
      :api-prefix="apiPrefix"
      domain="steam"
      title="Steam 监控参数与密钥配置"
      subtitle="配置 Steam / SGDB / ITAD 密钥（默认脱敏隐藏）、轮询间隔、防抖窗口及播报开关（默认防误触锁定）。"
      :reset-body="{ reset: true }"
      @saved="loadOverview"
    />

    <!-- Add Binding Drawer -->
    <BaseDrawer
      :open="bindDrawerOpen"
      title="新增 Steam 账号绑定"
      subtitle="支持直接粘贴 SteamID64、好友代码、自定义 URL 名称或完整 Steam 个人主页链接。"
      width="460px"
      @close="bindDrawerOpen = false"
    >
      <div class="stack" style="gap: 12px">
        <label class="field">
          <span class="field-label">Steam 账号标识 (SteamID64 / 自定义 URL / 主页链接)</span>
          <input
            v-model="bindForm.steam_input"
            class="input mono"
            placeholder="例如：76561198000000000 或 https://steamcommunity.com/id/xxx"
          />
        </label>
        <div class="grid-2">
          <label class="field">
            <span class="field-label">归属群号（可选）</span>
            <input v-model="bindForm.group_id" list="steam-group-list" class="input mono" placeholder="例如 bot1:42，留空仅全局绑定" />
            <datalist id="steam-group-list">
              <option v-for="g in groups" :key="g.group_id" :value="g.group_id" />
            </datalist>
          </label>
          <label class="field">
            <span class="field-label">关联 QQ 号（可选）</span>
            <input v-model="bindForm.qq_id" class="input mono" placeholder="用于群聊 @ 识别" />
          </label>
        </div>
        <label class="field">
          <span class="field-label">自定义显示昵称（可选）</span>
          <input v-model="bindForm.nickname" class="input" placeholder="留空自动使用 Steam 昵称" />
        </label>
      </div>
      <template #footer>
        <button class="btn" @click="bindDrawerOpen = false">取消</button>
        <button class="btn btn-primary" :disabled="bindSaving" @click="submitBinding">
          {{ bindSaving ? "解析并绑定中..." : "确认绑定" }}
        </button>
      </template>
    </BaseDrawer>
  </div>
</template>

<style scoped>
.steam-playing-card {
  overflow: hidden;
}

.steam-cover-wrap {
  margin: -12px -14px 2px;
  height: 92px;
  overflow: hidden;
  border-bottom: 1px solid var(--ds-border);
  background: var(--ds-surface-subtle);
}

.steam-cover-img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}

.steam-avatar-img {
  width: 38px;
  height: 38px;
  border-radius: 999px;
  object-fit: cover;
  border: 2px solid var(--ds-accent);
  flex-shrink: 0;
  display: block;
}

.steam-avatar-xs {
  width: 28px;
  height: 28px;
  border-radius: 999px;
  object-fit: cover;
  border: 1px solid var(--ds-border);
  flex-shrink: 0;
  display: block;
}

.steam-game-banner {
  display: flex;
  align-items: center;
  gap: 7px;
  padding: 7px 10px;
  border-radius: var(--ds-radius-xs);
  background: var(--ds-accent-soft);
  border: 1px solid color-mix(in srgb, var(--ds-accent) 26%, transparent);
}

.steam-copy-btn {
  border: 0;
  background: transparent;
  padding: 0;
  font-size: 11px;
  cursor: pointer;
}

.steam-copy-btn:hover {
  color: var(--ds-accent);
  text-decoration: underline;
}

.steam-ach-icon,
.steam-ach-fallback {
  width: 44px;
  height: 44px;
  border-radius: var(--ds-radius-xs);
  border: 1px solid var(--ds-border);
  flex-shrink: 0;
}

.steam-ach-icon {
  object-fit: cover;
  display: block;
}

.steam-ach-fallback {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  background: var(--ds-accent-soft);
  color: var(--ds-accent);
}
</style>



