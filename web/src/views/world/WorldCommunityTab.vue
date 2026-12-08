<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from "vue";
import { apiGet, apiPost, unwrapWorld } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import { logAudit } from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import BaseDrawer from "@/components/BaseDrawer.vue";
import WorldKeepsakesAvatarsPanel from "@/views/world/WorldKeepsakesAvatarsPanel.vue";

interface ResidentItem {
  id?: string;
  resident_id?: string;
  card_id?: string;
  name?: string;
  relation?: string;
  last_met_at?: string | number;
  enabled?: boolean;
  profile?: { description?: string; personality?: string; relation?: string };
  state?: Record<string, unknown> | string;
  updated_at?: string | number;
}

interface InvitationItem {
  id?: string;
  invitation_id?: string;
  host?: string;
  guest?: string;
  host_name?: string;
  guest_name?: string;
  place_id?: string;
  when?: string | number;
  scheduled_at?: string | number;
  status?: string;
  reason?: string;
  started_at?: string | number;
  ends_at?: string | number;
}

interface ResidentsPayload {
  persona_id?: string;
  residents?: ResidentItem[];
  invitations?: InvitationItem[];
  recent_encounters?: Array<string | { summary?: string; resident?: string; at?: string | number }>;
  stats?: { total?: number; enabled?: number; invitations_total?: number; active_invitations?: number };
}

interface EcologyPayload {
  persona_id?: string;
  enabled?: boolean;
  revision?: number;
  updated_at?: string | number;
  flowerbed?: {
    stage?: string;
    progress?: number;
    watered_at?: string | number;
    species?: string[];
    bloom_count?: number;
  };
  veg_patch?: {
    stage?: string;
    progress?: number;
    watered_at?: string | number;
    crops?: string[];
    harvest_count?: number;
  };
  pantry?: Record<string, number>;
  recent_meals?: Array<{
    id?: string;
    title?: string;
    kind?: string;
    ingredients?: string[];
    at?: string | number;
    status?: string;
  }>;
}

interface ActivityItem {
  entry_id?: string;
  source?: string;
  category?: string;
  kind?: string;
  summary?: string;
  occurred_at?: string | number;
  payload?: Record<string, unknown>;
}

interface ActivityPayload {
  persona_id?: string;
  category?: string;
  items?: ActivityItem[];
  total?: number;
  limit?: number;
  offset?: number;
  counts?: Record<string, number>;
}

const props = defineProps<{
  apiPrefix: string;
  personaId: string;
}>();

const emit = defineEmits<{ changed: [] }>();

const RELATION_PRESETS = ["朋友", "同事", "室友", "邻居", "同学", "老友"];

const INVITE_STATUS_LABELS: Record<string, { label: string; cls: string }> = {
  pending: { label: "待回复", cls: "badge-warn" },
  accepted: { label: "已约好", cls: "badge-accent" },
  declined: { label: "已婉拒", cls: "badge-danger" },
  completed: { label: "已碰面", cls: "badge-info" },
  cancelled: { label: "已取消", cls: "muted" },
};

const ACTIVITY_CATEGORIES: Array<{ id: string; label: string }> = [
  { id: "all", label: "全部" },
  { id: "projects", label: "创作" },
  { id: "room", label: "房间" },
  { id: "residents", label: "社交" },
  { id: "movement", label: "出行" },
  { id: "admin", label: "管理" },
];

const ACTIVITY_CATEGORY_LABELS: Record<string, string> = {
  projects: "创作",
  room: "房间",
  residents: "社交",
  movement: "出行",
  admin: "管理",
};

const innerSection = ref<"residents" | "ecology" | "activity" | "keepsakes">("residents");
const loading = ref(false);

// 1. Social Circle & Encounters
const residentsData = ref<ResidentsPayload>({});
const residentDrawerOpen = ref(false);
const residentSaving = ref(false);
const residentForm = reactive({
  id: "",
  name: "",
  relation: "",
  description: "",
  personality: "",
  enabled: true,
});

const inviteDrawerOpen = ref(false);
const inviteSaving = ref(false);
const inviteForm = reactive({
  guest: "",
  place_id: "living_room",
  scheduled_at: "",
  reason: "",
});

// 2. Optional Hobby: Gardening & Cooking
const ecology = ref<EcologyPayload>({ enabled: false });
const ecologyBusy = ref(false);
const cookDrawerOpen = ref(false);
const cookForm = reactive({
  title: "",
  kind: "meal" as "meal" | "tea",
});

// 3. Activity Feed
const ACTIVITY_LIMIT = 30;
const activityCategory = ref("all");
const activityQuery = ref("");
const activityOffset = ref(0);
const activityData = ref<ActivityPayload>({});
const activityLoading = ref(false);

const ecologyEnabled = computed(() => Boolean(ecology.value.enabled));

const pantryEntries = computed(() =>
  Object.entries(ecology.value.pantry ?? {}).filter(([, count]) => Number(count) > 0),
);

const recentEncounterItems = computed<Array<{ text: string; time: string }>>(() => {
  const raw = residentsData.value.recent_encounters ?? [];
  const list: Array<{ text: string; time: string }> = [];
  for (const item of raw) {
    if (typeof item === "string") {
      if (item.trim()) list.push({ text: item.trim(), time: "" });
    } else if (item && typeof item === "object") {
      const text = item.summary || item.resident || "";
      if (text) list.push({ text, time: formatTime(item.at) });
    }
  }
  return list;
});

function residentRelation(r: ResidentItem): string {
  return (r.relation || r.profile?.relation || "").trim();
}

function monogram(name?: string): string {
  const s = (name || "?").trim();
  return s ? s.slice(0, 1).toUpperCase() : "?";
}

function formatTime(val?: string | number): string {
  if (val == null || val === "" || val === 0) return "";
  const numericVal =
    typeof val === "number"
      ? val
      : typeof val === "string" && /^\d+(\.\d+)?$/.test(val.trim())
        ? Number(val.trim())
        : null;
  if (numericVal != null && Number.isFinite(numericVal) && numericVal > 0) {
    try {
      const d = new Date(numericVal > 1e12 ? numericVal : numericVal * 1000);
      if (!Number.isNaN(d.getTime())) {
        return d.toLocaleString("zh-CN", {
          month: "2-digit",
          day: "2-digit",
          hour: "2-digit",
          minute: "2-digit",
        });
      }
    } catch {
      return String(val);
    }
  }
  return String(val).replace("T", " ").slice(0, 16);
}

function clampPct(v?: number): number {
  const n = Number(v ?? 0);
  if (Number.isNaN(n)) return 0;
  return Math.max(0, Math.min(100, n <= 1 && n > 0 ? Math.round(n * 100) : Math.round(n)));
}

async function loadResidents() {
  loading.value = true;
  try {
    const res = await apiGet(`${props.apiPrefix}/residents`, { persona_id: props.personaId });
    residentsData.value = unwrapWorld<ResidentsPayload>(res);
  } catch (err) {
    pushToast(`加载亲友社交圈失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    loading.value = false;
  }
}

async function loadEcology() {
  loading.value = true;
  try {
    const res = await apiGet(`${props.apiPrefix}/ecology`, { persona_id: props.personaId });
    ecology.value = unwrapWorld<EcologyPayload>(res);
  } catch (err) {
    pushToast(`加载园艺与料理爱好失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    loading.value = false;
  }
}

async function loadActivity(resetOffset = false) {
  if (resetOffset) activityOffset.value = 0;
  activityLoading.value = true;
  try {
    const res = await apiGet(`${props.apiPrefix}/activity`, {
      persona_id: props.personaId,
      category: activityCategory.value,
      q: activityQuery.value.trim() || undefined,
      limit: ACTIVITY_LIMIT,
      offset: activityOffset.value,
    });
    activityData.value = unwrapWorld<ActivityPayload>(res);
  } catch (err) {
    pushToast(`加载生活动态失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    activityLoading.value = false;
  }
}

async function loadAll() {
  await Promise.all([loadResidents(), loadEcology(), loadActivity(true)]);
}

// Resident actions
function openResidentDrawer(item?: ResidentItem) {
  residentForm.id = item?.resident_id || item?.id || "";
  residentForm.name = item?.name || "";
  residentForm.relation = residentRelation(item || {});
  residentForm.description = item?.profile?.description || "";
  residentForm.personality = item?.profile?.personality || "";
  residentForm.enabled = item?.enabled !== false;
  residentDrawerOpen.value = true;
}

async function saveResident() {
  if (!residentForm.name.trim()) {
    pushToast("请填写亲友名称", "error");
    return;
  }
  residentSaving.value = true;
  try {
    await apiPost(`${props.apiPrefix}/residents`, {
      persona_id: props.personaId,
      action: "upsert_resident",
      resident: {
        id: residentForm.id || undefined,
        name: residentForm.name.trim(),
        relation: residentForm.relation.trim() || undefined,
        description: residentForm.description.trim() || undefined,
        personality: residentForm.personality.trim() || undefined,
        enabled: residentForm.enabled,
      },
    });
    void logAudit("world", "upsert_resident", {
      name: residentForm.name.trim(),
      relation: residentForm.relation.trim() || undefined,
    });
    pushToast(`已保存亲友「${residentForm.name.trim()}」`, "success");
    residentDrawerOpen.value = false;
    await loadResidents();
    emit("changed");
  } catch (err) {
    pushToast(`保存失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    residentSaving.value = false;
  }
}

async function toggleResident(item: ResidentItem) {
  const rid = item.resident_id || item.id || "";
  if (!rid) return;
  const nextEnabled = item.enabled === false;
  if (!nextEnabled) {
    const ok = await confirmAction({
      title: "停用亲友互动",
      target: item.name || rid,
      message: `确定暂时停用「${item.name || rid}」的日常偶遇与互动吗？`,
      confirmLabel: "确认停用",
      danger: true,
    });
    if (!ok) return;
  }
  try {
    await apiPost(`${props.apiPrefix}/residents`, {
      persona_id: props.personaId,
      action: "toggle_resident",
      resident_id: rid,
      enabled: nextEnabled,
    });
    void logAudit("world", "toggle_resident", { resident_id: rid, enabled: nextEnabled });
    pushToast(`已${nextEnabled ? "启用" : "停用"}「${item.name || rid}」`, "success");
    await loadResidents();
    emit("changed");
  } catch (err) {
    pushToast(`操作失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function deleteResident(item: ResidentItem) {
  const rid = item.resident_id || item.id || "";
  if (!rid) return;
  const ok = await confirmAction({
    title: "移除亲友档案",
    target: item.name || rid,
    message: `确定永久移除「${item.name || rid}」吗？`,
    confirmLabel: "确认删除",
    danger: true,
  });
  if (!ok) return;
  try {
    await apiPost(`${props.apiPrefix}/residents`, {
      persona_id: props.personaId,
      action: "delete_resident",
      resident_id: rid,
    });
    void logAudit("world", "delete_resident", { resident_id: rid });
    pushToast(`已移除「${item.name || rid}」`, "success");
    await loadResidents();
    emit("changed");
  } catch (err) {
    pushToast(`删除失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

// Invitation / Encounter actions
function openInviteDrawer() {
  inviteForm.guest = residentsData.value.residents?.[0]?.name || "";
  inviteForm.place_id = "living_room";
  inviteForm.scheduled_at = "";
  inviteForm.reason = "";
  inviteDrawerOpen.value = true;
}

async function createInvitation() {
  if (!inviteForm.guest.trim()) {
    pushToast("请填写约定对象名称或 ID", "error");
    return;
  }
  let scheduledAt: number | undefined;
  const rawScheduled = inviteForm.scheduled_at.trim();
  if (rawScheduled) {
    const ts = new Date(rawScheduled).getTime();
    if (!Number.isFinite(ts)) {
      pushToast("预约时间格式无效", "error");
      return;
    }
    scheduledAt = Math.floor(ts / 1000);
  }
  inviteSaving.value = true;
  try {
    await apiPost(`${props.apiPrefix}/residents`, {
      persona_id: props.personaId,
      action: "create_invitation",
      guest: inviteForm.guest.trim(),
      place_id: inviteForm.place_id.trim() || undefined,
      scheduled_at: scheduledAt,
      reason: inviteForm.reason.trim() || undefined,
    });
    void logAudit("world", "create_invitation", { guest: inviteForm.guest.trim() });
    pushToast(`已记录与「${inviteForm.guest.trim()}」的见面约定`, "success");
    inviteDrawerOpen.value = false;
    await loadResidents();
    emit("changed");
  } catch (err) {
    pushToast(`创建约定失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    inviteSaving.value = false;
  }
}

async function respondInvitation(inv: InvitationItem, status: "accepted" | "declined" | "completed" | "cancelled") {
  const invId = inv.invitation_id || inv.id || "";
  if (!invId) return;
  if (status === "declined" || status === "cancelled") {
    const label = status === "declined" ? "婉拒" : "取消";
    const ok = await confirmAction({
      title: `确认${label}见面约定`,
      target: `${inv.host_name || inv.host || "主人"} → ${inv.guest_name || inv.guest || "亲友"}`,
      message: `确定${label}这条见面约定吗？`,
      confirmLabel: `确认${label}`,
      danger: true,
    });
    if (!ok) return;
  }
  try {
    await apiPost(`${props.apiPrefix}/residents`, {
      persona_id: props.personaId,
      action: "respond_invitation",
      invitation_id: invId,
      status,
    });
    void logAudit("world", "respond_invitation", { invitation_id: invId, status });
    pushToast(`已更新约定状态为「${INVITE_STATUS_LABELS[status]?.label || status}」`, "success");
    await loadResidents();
    emit("changed");
  } catch (err) {
    pushToast(`更新失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

// Ecology actions
async function toggleEcologyHobby() {
  const nextEnabled = !ecologyEnabled.value;
  ecologyBusy.value = true;
  try {
    const res = await apiPost(`${props.apiPrefix}/ecology`, {
      persona_id: props.personaId,
      action: "toggle",
      enabled: nextEnabled,
    });
    ecology.value = unwrapWorld<EcologyPayload>(res);
    void logAudit("world", "toggle_ecology", { persona_id: props.personaId, enabled: nextEnabled });
    pushToast(nextEnabled ? "已为当前角色启用园艺与料理爱好" : "已关闭当前角色的园艺与料理爱好", "success");
    emit("changed");
  } catch (err) {
    pushToast(`切换失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    ecologyBusy.value = false;
  }
}

async function waterGarden() {
  ecologyBusy.value = true;
  try {
    await apiPost(`${props.apiPrefix}/ecology`, {
      persona_id: props.personaId,
      action: "water",
      actor: "admin",
    });
    void logAudit("world", "water_garden", { persona_id: props.personaId });
    pushToast("已为花圃与菜园浇水养护", "success");
    await loadEcology();
    emit("changed");
  } catch (err) {
    pushToast(`浇水失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    ecologyBusy.value = false;
  }
}

async function cookMeal() {
  ecologyBusy.value = true;
  try {
    await apiPost(`${props.apiPrefix}/ecology`, {
      persona_id: props.personaId,
      action: "cook",
      title: cookForm.title.trim() || undefined,
      kind: cookForm.kind,
    });
    void logAudit("world", "cook_meal", { kind: cookForm.kind, title: cookForm.title.trim() });
    pushToast(cookForm.kind === "tea" ? "已泡好一壶新茶" : "已备好一份家常餐食", "success");
    cookDrawerOpen.value = false;
    cookForm.title = "";
    await loadEcology();
    emit("changed");
  } catch (err) {
    pushToast(`烹饪失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    ecologyBusy.value = false;
  }
}

// Activity pagination
function selectActivityCategory(cat: string) {
  activityCategory.value = cat;
  void loadActivity(true);
}

function pageActivity(delta: number) {
  const total = activityData.value.total ?? 0;
  const next = Math.max(0, activityOffset.value + delta * ACTIVITY_LIMIT);
  if (next >= total && delta > 0) return;
  activityOffset.value = next;
  void loadActivity();
}

watch(() => props.personaId, loadAll);
onMounted(loadAll);
</script>

<template>
  <div class="stack">
    <!-- Inner Navigation Pills -->
    <div class="row-between" style="flex-wrap: wrap; gap: 8px">
      <div class="chip-bar">
        <button class="chip" :class="{ active: innerSection === 'residents' }" @click="innerSection = 'residents'">
          <AppIcon name="users" :size="13" />
          <span>群外亲友与偶遇（{{ residentsData.stats?.total ?? residentsData.residents?.length ?? 0 }}）</span>
        </button>
        <button class="chip" :class="{ active: innerSection === 'ecology' }" @click="innerSection = 'ecology'">
          <AppIcon name="sparkles" :size="13" />
          <span>园艺与料理爱好</span>
          <span v-if="!ecologyEnabled" class="muted" style="font-size: 11px">· 未开启</span>
        </button>
        <button class="chip" :class="{ active: innerSection === 'activity' }" @click="innerSection = 'activity'">
          <AppIcon name="history" :size="13" />
          <span>生活动态回执流（{{ activityData.counts?.all ?? activityData.total ?? 0 }}）</span>
        </button>
        <button class="chip" :class="{ active: innerSection === 'keepsakes' }" @click="innerSection = 'keepsakes'">
          <AppIcon name="star" :size="13" />
          <span>礼物物件与房间状态</span>
        </button>
      </div>
      <button class="btn btn-sm" :disabled="loading || activityLoading" @click="loadAll">
        <AppIcon name="refresh" :size="13" />
        <span>刷新</span>
      </button>
    </div>

    <!-- 1. Social Circle & Recent Encounters -->
    <template v-if="innerSection === 'residents'">
      <!-- Social Circle Directory -->
      <section class="card stack">
        <div class="card-header" style="margin-bottom: 0">
          <div>
            <h3 class="card-title">群外社交圈与亲友（{{ residentsData.residents?.length ?? 0 }}）</h3>
            <p class="card-desc">
              已启用 {{ residentsData.stats?.enabled ?? 0 }} 位亲友，会在日常日程与近期偶遇中自然浮现。
            </p>
          </div>
          <button class="btn btn-sm btn-primary" @click="openResidentDrawer()">
            <AppIcon name="users" :size="13" />
            <span>新增亲友</span>
          </button>
        </div>

        <div v-if="residentsData.residents?.length" class="grid-2">
          <article
            v-for="r in residentsData.residents"
            :key="r.resident_id || r.id || r.name"
            class="card-subtle stack"
            style="gap: 8px"
          >
            <div class="row-between" style="align-items: flex-start">
              <div class="row">
                <span class="avatar-sm">{{ monogram(r.name || r.resident_id) }}</span>
                <div>
                  <div class="row" style="gap: 6px; flex-wrap: wrap">
                    <strong>{{ r.name || r.resident_id || r.id }}</strong>
                    <span v-if="residentRelation(r)" class="badge badge-info">{{ residentRelation(r) }}</span>
                    <span class="badge" :class="r.enabled !== false ? 'badge-accent' : 'muted'">
                      {{ r.enabled !== false ? "活跃中" : "已停用" }}
                    </span>
                  </div>
                  <div class="mono muted" style="font-size: 11px">
                    {{ r.resident_id || r.id }}
                    <template v-if="r.last_met_at"> · 最近碰面 {{ formatTime(r.last_met_at) }}</template>
                  </div>
                </div>
              </div>
              <div class="row" style="gap: 4px">
                <button class="btn btn-sm btn-ghost" @click="toggleResident(r)">
                  {{ r.enabled !== false ? "停用" : "启用" }}
                </button>
                <button class="btn btn-sm btn-ghost" @click="openResidentDrawer(r)">编辑</button>
                <button
                  class="btn btn-sm btn-ghost"
                  style="color: var(--ds-danger)"
                  title="删除亲友"
                  @click="deleteResident(r)"
                >
                  <AppIcon name="trash" :size="12" />
                </button>
              </div>
            </div>

            <p v-if="r.profile?.description" class="muted" style="margin: 0; font-size: 12px; line-height: 1.5">
              {{ r.profile.description }}
            </p>
            <div v-if="r.profile?.personality" class="badge" style="white-space: normal; justify-content: flex-start">
              性格：{{ r.profile.personality }}
            </div>
          </article>
        </div>
        <div v-else class="empty-state">
          <AppIcon name="users" :size="22" />
          <span>暂无群外亲友档案，可点击上方按钮添加朋友、同事、室友或邻居。</span>
        </div>
      </section>

      <!-- Recent Social Encounters & Meetups -->
      <section class="card stack">
        <div class="card-header" style="margin-bottom: 0">
          <div>
            <h3 class="card-title">近期偶遇与见面约定（{{ residentsData.invitations?.length ?? 0 }}）</h3>
            <p class="card-desc">记录和亲友的近期碰面、咖啡小聚与待响应约定。</p>
          </div>
          <button class="btn btn-sm btn-primary" @click="openInviteDrawer">
            <AppIcon name="message" :size="13" />
            <span>记录见面约定</span>
          </button>
        </div>

        <div v-if="recentEncounterItems.length" class="stack" style="gap: 6px">
          <span class="field-label">近期偶遇动态</span>
          <div
            v-for="(enc, idx) in recentEncounterItems"
            :key="idx"
            class="card-subtle row-between"
            style="padding: 8px 12px; gap: 8px"
          >
            <span style="font-size: 12.5px">{{ enc.text }}</span>
            <span v-if="enc.time" class="muted mono" style="font-size: 11px; flex-shrink: 0">{{ enc.time }}</span>
          </div>
        </div>

        <div v-if="residentsData.invitations?.length" class="stack" style="gap: 10px">
          <article
            v-for="inv in residentsData.invitations"
            :key="inv.invitation_id || inv.id"
            class="card-subtle row-between"
            style="flex-wrap: wrap; gap: 10px"
          >
            <div class="stack" style="gap: 4px; min-width: 220px; flex: 1">
              <div class="row" style="flex-wrap: wrap; gap: 6px">
                <strong>{{ inv.host_name || inv.host || personaId }}</strong>
                <span class="muted">→</span>
                <strong>{{ inv.guest_name || inv.guest || "亲友" }}</strong>
                <span class="badge" :class="INVITE_STATUS_LABELS[inv.status || 'pending']?.cls || ''">
                  {{ INVITE_STATUS_LABELS[inv.status || "pending"]?.label || inv.status }}
                </span>
                <span v-if="inv.place_id" class="badge mono">{{ inv.place_id }}</span>
              </div>
              <div v-if="inv.reason" class="muted" style="font-size: 12px">{{ inv.reason }}</div>
              <div class="muted mono" style="font-size: 11px">
                时间：{{ formatTime(inv.scheduled_at || inv.when) || "随时" }}
              </div>
            </div>
            <div class="row" style="gap: 6px">
              <template v-if="inv.status === 'pending'">
                <button class="btn btn-sm btn-primary" @click="respondInvitation(inv, 'accepted')">接受</button>
                <button class="btn btn-sm btn-danger" @click="respondInvitation(inv, 'declined')">婉拒</button>
              </template>
              <template v-else-if="inv.status === 'accepted'">
                <button class="btn btn-sm" @click="respondInvitation(inv, 'completed')">标记已碰面</button>
                <button class="btn btn-sm btn-danger" @click="respondInvitation(inv, 'cancelled')">取消</button>
              </template>
            </div>
          </article>
        </div>
        <div v-else-if="!recentEncounterItems.length" class="empty-state">
          <AppIcon name="message" :size="22" />
          <span>当前暂无亲友偶遇或见面约定记录。</span>
        </div>
      </section>
    </template>

    <!-- 2. Optional Hobby: Gardening & Cooking -->
    <template v-else-if="innerSection === 'ecology'">
      <section class="card stack">
        <div class="card-header" style="margin-bottom: 0; flex-wrap: wrap; gap: 10px">
          <div>
            <div class="row" style="gap: 8px; flex-wrap: wrap">
              <h3 class="card-title">园艺与料理爱好</h3>
              <span class="badge" :class="ecologyEnabled ? 'badge-accent' : 'muted'">
                {{ ecologyEnabled ? "已开启" : "未开启" }}
              </span>
            </div>
            <p class="card-desc">按角色可选开启的生活爱好模块；关闭时不会出现在日程与聊天上下文中。</p>
          </div>
          <div class="row" style="flex-wrap: wrap; gap: 8px">
            <button
              class="btn btn-sm"
              :class="ecologyEnabled ? '' : 'btn-primary'"
              :disabled="ecologyBusy"
              @click="toggleEcologyHobby"
            >
              <AppIcon :name="ecologyEnabled ? 'x-circle' : 'check-circle'" :size="13" />
              <span>{{ ecologyEnabled ? "停用园艺/料理爱好" : "启用园艺/料理爱好" }}</span>
            </button>
            <template v-if="ecologyEnabled">
              <button class="btn btn-sm btn-primary" :disabled="ecologyBusy" @click="waterGarden">
                <AppIcon name="sparkles" :size="13" />
                <span>浇水养护</span>
              </button>
              <button class="btn btn-sm" :disabled="ecologyBusy" @click="cookDrawerOpen = true">
                <span>准备餐食 / 茶点</span>
              </button>
            </template>
          </div>
        </div>

        <!-- Compact Disabled Notice -->
        <div v-if="!ecologyEnabled" class="card-subtle row-between" style="flex-wrap: wrap; gap: 12px; padding: 14px 16px">
          <div class="stack" style="gap: 4px; flex: 1; min-width: 220px">
            <strong style="font-size: 13.5px">当前角色未启用园艺/料理爱好</strong>
            <span class="muted" style="font-size: 12.5px">
              适合现代都市或非田园向人设；启用后将记录阳台/花圃养护、食材库存与自制餐茶，并作为近期生活小事自然融入对话。
            </span>
          </div>
          <button class="btn btn-sm btn-primary" :disabled="ecologyBusy" @click="toggleEcologyHobby">
            启用
          </button>
        </div>

        <!-- Enabled Farm / Kitchen Details -->
        <template v-else>
          <div class="grid-2">
            <!-- Flowerbed -->
            <article class="card-subtle stack" style="gap: 10px">
              <div class="row-between">
                <strong>花草绿植 (flowerbed)</strong>
                <span class="badge badge-accent">{{ ecology.flowerbed?.stage || "生长中" }}</span>
              </div>
              <div class="stack" style="gap: 4px">
                <div class="row-between" style="font-size: 12px">
                  <span class="muted">生长进度</span>
                  <span class="mono">{{ clampPct(ecology.flowerbed?.progress) }}%</span>
                </div>
                <div class="eco-bar">
                  <div class="eco-bar-fill is-flower" :style="{ width: `${clampPct(ecology.flowerbed?.progress)}%` }" />
                </div>
              </div>
              <div class="row" style="flex-wrap: wrap; gap: 6px">
                <span class="badge badge-terracotta">盛开累计 {{ ecology.flowerbed?.bloom_count ?? 0 }} 次</span>
                <span v-if="ecology.flowerbed?.watered_at" class="muted" style="font-size: 11.5px">
                  上次浇水：{{ formatTime(ecology.flowerbed.watered_at) }}
                </span>
              </div>
              <div v-if="ecology.flowerbed?.species?.length" class="row" style="flex-wrap: wrap; gap: 6px">
                <span v-for="sp in ecology.flowerbed.species" :key="sp" class="badge">{{ sp }}</span>
              </div>
            </article>

            <!-- Veg Patch -->
            <article class="card-subtle stack" style="gap: 10px">
              <div class="row-between">
                <strong>香草与蔬果角 (veg_patch)</strong>
                <span class="badge badge-info">{{ ecology.veg_patch?.stage || "育苗中" }}</span>
              </div>
              <div class="stack" style="gap: 4px">
                <div class="row-between" style="font-size: 12px">
                  <span class="muted">成熟进度</span>
                  <span class="mono">{{ clampPct(ecology.veg_patch?.progress) }}%</span>
                </div>
                <div class="eco-bar">
                  <div class="eco-bar-fill is-veg" :style="{ width: `${clampPct(ecology.veg_patch?.progress)}%` }" />
                </div>
              </div>
              <div class="row" style="flex-wrap: wrap; gap: 6px">
                <span class="badge badge-accent">累计收获 {{ ecology.veg_patch?.harvest_count ?? 0 }} 次</span>
                <span v-if="ecology.veg_patch?.watered_at" class="muted" style="font-size: 11.5px">
                  上次照料：{{ formatTime(ecology.veg_patch.watered_at) }}
                </span>
              </div>
              <div v-if="ecology.veg_patch?.crops?.length" class="row" style="flex-wrap: wrap; gap: 6px">
                <span v-for="crop in ecology.veg_patch.crops" :key="crop" class="badge">{{ crop }}</span>
              </div>
            </article>
          </div>

          <!-- Pantry -->
          <div class="stack" style="gap: 8px; padding-top: 8px; border-top: 1px solid var(--ds-border)">
            <span class="field-label">厨房食材库存（{{ pantryEntries.length }} 种）</span>
            <div v-if="pantryEntries.length" class="row" style="flex-wrap: wrap; gap: 6px">
              <span v-for="[item, qty] in pantryEntries" :key="item" class="badge">
                {{ item }} <strong class="mono" style="margin-left: 4px">×{{ qty }}</strong>
              </span>
            </div>
            <div v-else class="muted" style="font-size: 12.5px">厨房暂无登记食材。</div>
          </div>

          <!-- Recent Meals -->
          <div class="stack" style="gap: 8px; padding-top: 8px; border-top: 1px solid var(--ds-border)">
            <span class="field-label">近期餐食与茶点（{{ ecology.recent_meals?.length ?? 0 }}）</span>
            <div v-if="ecology.recent_meals?.length" class="grid-2">
              <article
                v-for="(meal, idx) in ecology.recent_meals"
                :key="meal.id || idx"
                class="card-subtle stack"
                style="gap: 6px"
              >
                <div class="row-between">
                  <strong>{{ meal.title || "家常小食" }}</strong>
                  <div class="row" style="gap: 4px">
                    <span class="badge" :class="meal.kind === 'tea' ? 'badge-terracotta' : 'badge-accent'">
                      {{ meal.kind === "tea" ? "茶点" : "餐食" }}
                    </span>
                    <span v-if="meal.status" class="badge">{{ meal.status }}</span>
                  </div>
                </div>
                <div v-if="meal.ingredients?.length" class="row" style="flex-wrap: wrap; gap: 4px">
                  <span v-for="ing in meal.ingredients" :key="ing" class="badge muted">{{ ing }}</span>
                </div>
                <div v-if="meal.at" class="muted mono" style="font-size: 11px">{{ formatTime(meal.at) }}</div>
              </article>
            </div>
            <div v-else class="muted" style="font-size: 12.5px">近期暂无餐食或茶点记录。</div>
          </div>
        </template>
      </section>
    </template>

    <!-- 3. Paginated World Activity Feed -->
    <template v-else-if="innerSection === 'activity'">
      <section class="card stack">
        <div class="card-header" style="margin-bottom: 0">
          <div>
            <h3 class="card-title">生活动态回执流</h3>
            <p class="card-desc">完整记录创作进展、居家房间变动、亲友偶遇、出行移动与管理操作的时间线回执。</p>
          </div>
          <span class="badge badge-accent">共 {{ activityData.total ?? 0 }} 条</span>
        </div>

        <!-- Category Filter Pills + Search -->
        <div class="row-between" style="flex-wrap: wrap; gap: 10px">
          <div class="chip-bar">
            <button
              v-for="cat in ACTIVITY_CATEGORIES"
              :key="cat.id"
              class="chip"
              :class="{ active: activityCategory === cat.id }"
              @click="selectActivityCategory(cat.id)"
            >
              <span>{{ cat.label }}</span>
              <span v-if="activityData.counts && activityData.counts[cat.id] != null" class="mono muted" style="font-size: 11px">
                {{ activityData.counts[cat.id] }}
              </span>
            </button>
          </div>
          <form class="row" @submit.prevent="loadActivity(true)">
            <input
              v-model="activityQuery"
              type="text"
              class="input"
              style="width: 220px"
              placeholder="搜索动态摘要或类型..."
            />
            <button type="submit" class="btn btn-sm" :disabled="activityLoading">
              <AppIcon name="search" :size="13" />
              <span>检索</span>
            </button>
          </form>
        </div>

        <!-- Activity Rows -->
        <div v-if="activityData.items?.length" class="stack" style="gap: 8px">
          <article
            v-for="(item, idx) in activityData.items"
            :key="item.entry_id || idx"
            class="card-subtle stack"
            style="gap: 6px; padding: 11px 14px"
          >
            <div class="row-between" style="flex-wrap: wrap; gap: 6px">
              <div class="row" style="gap: 6px; flex-wrap: wrap">
                <span class="badge badge-info">
                  {{ ACTIVITY_CATEGORY_LABELS[item.category || ""] || item.category || "动态" }}
                </span>
                <span v-if="item.kind" class="badge mono">{{ item.kind }}</span>
                <span v-if="item.source" class="badge muted">{{ item.source }}</span>
              </div>
              <span class="muted mono" style="font-size: 11.5px">{{ formatTime(item.occurred_at) }}</span>
            </div>
            <div style="font-size: 13px; line-height: 1.55">{{ item.summary || "（无摘要）" }}</div>
          </article>
        </div>
        <div v-else class="empty-state">
          <AppIcon name="history" :size="22" />
          <span>{{ activityLoading ? "正在加载生活动态..." : "当前分类下暂无动态回执记录。" }}</span>
        </div>

        <!-- Pagination -->
        <div
          v-if="(activityData.total ?? 0) > ACTIVITY_LIMIT"
          class="row-between"
          style="padding-top: 8px; border-top: 1px solid var(--ds-border)"
        >
          <span class="muted" style="font-size: 12px">
            第 {{ Math.floor(activityOffset / ACTIVITY_LIMIT) + 1 }} /
            {{ Math.max(1, Math.ceil((activityData.total ?? 0) / ACTIVITY_LIMIT)) }} 页 · 共 {{ activityData.total }} 条
          </span>
          <div class="row">
            <button class="btn btn-sm" :disabled="activityOffset <= 0 || activityLoading" @click="pageActivity(-1)">
              上一页
            </button>
            <button
              class="btn btn-sm"
              :disabled="activityOffset + ACTIVITY_LIMIT >= (activityData.total ?? 0) || activityLoading"
              @click="pageActivity(1)"
            >
              下一页
            </button>
          </div>
        </div>
      </section>
    </template>

    <!-- 4. Gifts, Belongings & Home Room State -->
    <WorldKeepsakesAvatarsPanel
      v-else
      :api-prefix="apiPrefix"
      :persona-id="personaId"
      @changed="emit('changed')"
    />

    <!-- Upsert Resident Drawer -->
    <BaseDrawer
      :open="residentDrawerOpen"
      :title="residentForm.id ? '编辑亲友档案' : '新增群外亲友'"
      subtitle="维护角色群外社交圈中的朋友、同事、室友或邻居设定。"
      width="460px"
      @close="residentDrawerOpen = false"
    >
      <div class="stack" style="gap: 12px">
        <div class="grid-2">
          <label class="field">
            <span class="field-label">亲友名称</span>
            <input v-model="residentForm.name" class="input" placeholder="例如：林澈 / 隔壁咖啡师" />
          </label>
          <label class="field">
            <span class="field-label">关系标签（可选）</span>
            <input
              v-model="residentForm.relation"
              list="world-relation-presets"
              class="input"
              placeholder="朋友 / 同事 / 室友 / 邻居"
            />
            <datalist id="world-relation-presets">
              <option v-for="rel in RELATION_PRESETS" :key="rel" :value="rel" />
            </datalist>
          </label>
        </div>
        <label class="field">
          <span class="field-label">背景简介</span>
          <textarea v-model="residentForm.description" class="textarea" rows="3" placeholder="职业、来历或平时常见面的场景..." />
        </label>
        <label class="field">
          <span class="field-label">性格关键词</span>
          <input v-model="residentForm.personality" class="input" placeholder="例如：健谈、温柔、爱带点心" />
        </label>
        <label class="row" style="font-size: 13px; cursor: pointer">
          <input v-model="residentForm.enabled" type="checkbox" />
          <span>启用该亲友参与日常偶遇与社交互动</span>
        </label>
      </div>
      <template #footer>
        <button class="btn" @click="residentDrawerOpen = false">取消</button>
        <button class="btn btn-primary" :disabled="residentSaving" @click="saveResident">
          {{ residentSaving ? "保存中..." : "保存亲友" }}
        </button>
      </template>
    </BaseDrawer>

    <!-- Create Meetup / Invitation Drawer -->
    <BaseDrawer
      :open="inviteDrawerOpen"
      title="记录见面约定"
      subtitle="为角色安排一次与群外亲友的碰面或小聚。"
      width="440px"
      @close="inviteDrawerOpen = false"
    >
      <div class="stack" style="gap: 12px">
        <label class="field">
          <span class="field-label">约定对象</span>
          <input v-model="inviteForm.guest" list="world-residents-list" class="input" placeholder="输入亲友名称或 ID" />
          <datalist id="world-residents-list">
            <option
              v-for="r in residentsData.residents ?? []"
              :key="r.resident_id || r.id"
              :value="r.name || r.resident_id || r.id"
            />
          </datalist>
        </label>
        <div class="grid-2">
          <label class="field">
            <span class="field-label">碰面地点</span>
            <input v-model="inviteForm.place_id" class="input" placeholder="客厅 / 咖啡馆" />
          </label>
          <label class="field">
            <span class="field-label">预约时间（可选）</span>
            <input v-model="inviteForm.scheduled_at" type="datetime-local" class="input" />
          </label>
        </div>
        <label class="field">
          <span class="field-label">事由</span>
          <textarea v-model="inviteForm.reason" class="textarea" rows="3" placeholder="例如：一起喝咖啡、还书、分享近况..." />
        </label>
      </div>
      <template #footer>
        <button class="btn" @click="inviteDrawerOpen = false">取消</button>
        <button class="btn btn-primary" :disabled="inviteSaving" @click="createInvitation">
          {{ inviteSaving ? "保存中..." : "保存约定" }}
        </button>
      </template>
    </BaseDrawer>

    <!-- Cook / Brew Drawer -->
    <BaseDrawer
      :open="cookDrawerOpen"
      title="准备餐食与茶点"
      subtitle="使用厨房食材为角色准备一份餐食或手冲茶点。"
      width="420px"
      @close="cookDrawerOpen = false"
    >
      <div class="stack" style="gap: 12px">
        <label class="field">
          <span class="field-label">类型</span>
          <select v-model="cookForm.kind" class="select">
            <option value="meal">家常餐食 (meal)</option>
            <option value="tea">手冲茶饮 / 茶点 (tea)</option>
          </select>
        </label>
        <label class="field">
          <span class="field-label">菜品或茶点名称（留空由厨房自动搭配）</span>
          <input v-model="cookForm.title" class="input" placeholder="如 番茄罗勒浓汤 / 桂花乌龙" />
        </label>
      </div>
      <template #footer>
        <button class="btn" @click="cookDrawerOpen = false">取消</button>
        <button class="btn btn-primary" :disabled="ecologyBusy" @click="cookMeal">
          {{ ecologyBusy ? "准备中..." : "开始制作" }}
        </button>
      </template>
    </BaseDrawer>
  </div>
</template>

<style scoped>
.eco-bar {
  height: 7px;
  border-radius: 999px;
  background: var(--ds-surface-subtle);
  border: 1px solid var(--ds-border);
  overflow: hidden;
}

.eco-bar-fill {
  height: 100%;
  border-radius: 999px;
  transition: width 0.25s ease;
}

.eco-bar-fill.is-flower {
  background: linear-gradient(90deg, var(--ds-terracotta), var(--ds-warning));
}

.eco-bar-fill.is-veg {
  background: linear-gradient(90deg, var(--ds-accent), var(--ds-info));
}
</style>
