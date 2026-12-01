<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from "vue";
import { apiGet, apiPost, unwrapWorld } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import { computeConfigDiff, logAudit } from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import BaseDrawer from "@/components/BaseDrawer.vue";
import SafetyLockBar from "@/components/SafetyLockBar.vue";
import WorldKeepsakesAvatarsPanel from "@/views/world/WorldKeepsakesAvatarsPanel.vue";

interface ResidentItem {
  id?: string;
  resident_id?: string;
  card_id?: string;
  name?: string;
  enabled?: boolean;
  profile?: { description?: string; personality?: string };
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
  when?: string;
  scheduled_at?: string;
  status?: string;
  reason?: string;
  started_at?: string | number;
  ends_at?: string | number;
}

interface ResidentsPayload {
  persona_id?: string;
  residents?: ResidentItem[];
  invitations?: InvitationItem[];
  visitor_policy?: { persona_id?: string; mode?: string; updated_at?: string | number };
  policy_modes?: string[];
  stats?: { total?: number; enabled?: number; invitations_total?: number; active_invitations?: number };
}

interface EcologyPayload {
  persona_id?: string;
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

const POLICY_LABELS: Record<string, string> = {
  auto: "自动判断 (auto)",
  pixel_avatar: "仅像素形象来访 (pixel_avatar)",
  allow: "欢迎所有访客 (allow)",
  friends_only: "仅熟人邻居 (friends_only)",
  deny: "谢绝来访 (deny)",
  close: "闭门静休 (close)",
};

const INVITE_STATUS_LABELS: Record<string, { label: string; cls: string }> = {
  pending: { label: "待回复", cls: "badge-warn" },
  accepted: { label: "已接受", cls: "badge-accent" },
  declined: { label: "已婉拒", cls: "badge-danger" },
  completed: { label: "已结束", cls: "badge-info" },
  cancelled: { label: "已取消", cls: "muted" },
};

const ACTIVITY_CATEGORIES: Array<{ id: string; label: string }> = [
  { id: "all", label: "全部" },
  { id: "projects", label: "创作" },
  { id: "room", label: "房间" },
  { id: "residents", label: "居民" },
  { id: "movement", label: "移动" },
  { id: "admin", label: "管理" },
];

const ACTIVITY_CATEGORY_LABELS: Record<string, string> = {
  projects: "创作",
  room: "房间",
  residents: "居民",
  movement: "移动",
  admin: "管理",
};

const innerSection = ref<"residents" | "ecology" | "activity" | "keepsakes">("residents");
const loading = ref(false);

// 1. Residents & Invitations & Policy
const residentsData = ref<ResidentsPayload>({});
const policyUnlocked = ref(false);
const policyMode = ref("auto");
const policyBaseline = ref("auto");
const policySaving = ref(false);
const policyDiffs = computed(() =>
  computeConfigDiff(
    { mode: policyBaseline.value },
    { mode: policyMode.value },
    { mode: "访客接待策略" }
  )
);

function cancelPolicyEdit() {
  policyMode.value = policyBaseline.value;
  policyUnlocked.value = false;
}

const residentDrawerOpen = ref(false);
const residentSaving = ref(false);
const residentForm = reactive({
  id: "",
  name: "",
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

// 2. Ecology
const ecology = ref<EcologyPayload>({});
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

const policyModes = computed(() =>
  residentsData.value.policy_modes?.length
    ? residentsData.value.policy_modes
    : ["auto", "pixel_avatar", "allow", "friends_only", "deny", "close"]
);

const pantryEntries = computed(() =>
  Object.entries(ecology.value.pantry ?? {}).filter(([, count]) => Number(count) > 0)
);

function monogram(name?: string): string {
  const s = (name || "?").trim();
  return s ? s.slice(0, 1).toUpperCase() : "?";
}

function formatTime(val?: string | number): string {
  if (val == null || val === "") return "";
  if (typeof val === "number") {
    try {
      return new Date(val * (val > 1e12 ? 1 : 1000)).toLocaleString("zh-CN", {
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
      });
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
    const data = unwrapWorld<ResidentsPayload>(res);
    residentsData.value = data;
    policyMode.value = data.visitor_policy?.mode || "auto";
    policyBaseline.value = policyMode.value;
  } catch (err) {
    pushToast(`加载邻居居民失败：${err instanceof Error ? err.message : String(err)}`, "error");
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
    pushToast(`加载院落花园生态失败：${err instanceof Error ? err.message : String(err)}`, "error");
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
    pushToast(`加载世界动态失败：${err instanceof Error ? err.message : String(err)}`, "error");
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
  residentForm.description = item?.profile?.description || "";
  residentForm.personality = item?.profile?.personality || "";
  residentForm.enabled = item?.enabled !== false;
  residentDrawerOpen.value = true;
}

async function saveResident() {
  if (!residentForm.name.trim()) {
    pushToast("请填写邻居居民名称", "error");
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
        description: residentForm.description.trim() || undefined,
        personality: residentForm.personality.trim() || undefined,
        enabled: residentForm.enabled,
      },
    });
    void logAudit("world", "upsert_resident", { name: residentForm.name.trim() });
    pushToast(`已保存居民「${residentForm.name.trim()}」`, "success");
    residentDrawerOpen.value = false;
    await loadResidents();
    emit("changed");
  } catch (err) {
    pushToast(`保存居民失败：${err instanceof Error ? err.message : String(err)}`, "error");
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
      title: "停用邻居居民",
      target: item.name || rid,
      message: `确定暂时停用居民「${item.name || rid}」的来访与互动吗？`,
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
    pushToast(`已${nextEnabled ? "启用" : "停用"}居民「${item.name || rid}」`, "success");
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
    title: "删除邻居居民",
    target: item.name || rid,
    message: `确定永久移除邻居居民「${item.name || rid}」吗？`,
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
    pushToast(`已移除居民「${item.name || rid}」`, "success");
    await loadResidents();
    emit("changed");
  } catch (err) {
    pushToast(`删除失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

// Invitation actions
function openInviteDrawer() {
  inviteForm.guest = residentsData.value.residents?.[0]?.name || "";
  inviteForm.place_id = "living_room";
  inviteForm.scheduled_at = "";
  inviteForm.reason = "";
  inviteDrawerOpen.value = true;
}

async function createInvitation() {
  if (!inviteForm.guest.trim()) {
    pushToast("请填写受邀访客名称或 ID", "error");
    return;
  }
  inviteSaving.value = true;
  try {
    await apiPost(`${props.apiPrefix}/residents`, {
      persona_id: props.personaId,
      action: "create_invitation",
      guest: inviteForm.guest.trim(),
      place_id: inviteForm.place_id.trim() || undefined,
      scheduled_at: inviteForm.scheduled_at.trim() || undefined,
      reason: inviteForm.reason.trim() || undefined,
    });
    void logAudit("world", "create_invitation", { guest: inviteForm.guest.trim() });
    pushToast(`已向「${inviteForm.guest.trim()}」发出访客邀请`, "success");
    inviteDrawerOpen.value = false;
    await loadResidents();
    emit("changed");
  } catch (err) {
    pushToast(`发起邀请失败：${err instanceof Error ? err.message : String(err)}`, "error");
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
      title: `确认${label}访客邀请`,
      target: `${inv.host_name || inv.host || "主人"} → ${inv.guest_name || inv.guest || "访客"}`,
      message: `确定${label}该条访客邀请吗？`,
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
    pushToast(`已更新邀请状态为「${INVITE_STATUS_LABELS[status]?.label || status}」`, "success");
    await loadResidents();
    emit("changed");
  } catch (err) {
    pushToast(`更新邀请失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function saveVisitorPolicy() {
  policySaving.value = true;
  try {
    await apiPost(`${props.apiPrefix}/residents`, {
      persona_id: props.personaId,
      action: "set_visitor_policy",
      mode: policyMode.value,
    });
    void logAudit("world", "set_visitor_policy", { mode: policyMode.value });
    pushToast(`已保存访客接待策略：${POLICY_LABELS[policyMode.value] || policyMode.value}`, "success");
    policyUnlocked.value = false;
    await loadResidents();
    emit("changed");
  } catch (err) {
    pushToast(`保存访客策略失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    policySaving.value = false;
  }
}

// Ecology actions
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
          <span>邻居与访客（{{ residentsData.stats?.total ?? residentsData.residents?.length ?? 0 }}）</span>
        </button>
        <button class="chip" :class="{ active: innerSection === 'ecology' }" @click="innerSection = 'ecology'">
          <AppIcon name="sparkles" :size="13" />
          <span>院落花园生态</span>
        </button>
        <button class="chip" :class="{ active: innerSection === 'activity' }" @click="innerSection = 'activity'">
          <AppIcon name="history" :size="13" />
          <span>世界动态回执流（{{ activityData.counts?.all ?? activityData.total ?? 0 }}）</span>
        </button>
        <button class="chip" :class="{ active: innerSection === 'keepsakes' }" @click="innerSection = 'keepsakes'">
          <AppIcon name="star" :size="13" />
          <span>纪念品陈列与 3D 形象</span>
        </button>
      </div>
      <button class="btn btn-sm" :disabled="loading || activityLoading" @click="loadAll">
        <AppIcon name="refresh" :size="13" />
        <span>刷新</span>
      </button>
    </div>

    <!-- 1. Residents, Invitations & Visitor Policy -->
    <template v-if="innerSection === 'residents'">
      <!-- Visitor Policy Bar -->
      <section class="card stack">
        <div class="row-between" style="flex-wrap: wrap; gap: 8px">
          <div>
            <h3 class="card-title">访客接待策略</h3>
            <p class="card-desc">控制邻居居民自主拜访小屋的准入规则。</p>
          </div>
          <span class="badge badge-accent">
            当前：{{ POLICY_LABELS[residentsData.visitor_policy?.mode || 'auto'] || residentsData.visitor_policy?.mode }}
          </span>
        </div>

        <SafetyLockBar
          :unlocked="policyUnlocked"
          :diffs="policyDiffs"
          :saving="policySaving"
          title="访客接待策略已锁定"
          locked-hint="解锁后可切换邻居居民自主拜访小屋的准入规则。"
          @unlock="policyUnlocked = true"
          @cancel="cancelPolicyEdit"
          @save="saveVisitorPolicy"
        />
        <fieldset :disabled="!policyUnlocked" class="safety-fieldset">
          <div class="row" style="flex-wrap: wrap; gap: 10px">
            <select v-model="policyMode" class="select" style="max-width: 280px">
              <option v-for="m in policyModes" :key="m" :value="m">{{ POLICY_LABELS[m] || m }}</option>
            </select>
          </div>
        </fieldset>
      </section>

      <!-- Residents Directory -->
      <section class="card stack">
        <div class="card-header" style="margin-bottom: 0">
          <div>
            <h3 class="card-title">邻居居民名录（{{ residentsData.residents?.length ?? 0 }}）</h3>
            <p class="card-desc">
              已启用 {{ residentsData.stats?.enabled ?? 0 }} 位居民，可在日程与小屋互动中串门交流。
            </p>
          </div>
          <button class="btn btn-sm btn-primary" @click="openResidentDrawer()">
            <AppIcon name="users" :size="13" />
            <span>新增邻居居民</span>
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
                  <div class="row" style="gap: 6px">
                    <strong>{{ r.name || r.resident_id || r.id }}</strong>
                    <span class="badge" :class="r.enabled !== false ? 'badge-accent' : 'muted'">
                      {{ r.enabled !== false ? "活跃中" : "已停用" }}
                    </span>
                  </div>
                  <div class="mono muted" style="font-size: 11px">
                    {{ r.resident_id || r.id }}
                    <template v-if="r.card_id"> · 卡 {{ r.card_id }}</template>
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
                  title="删除居民"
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
          <span>暂无邻居居民档案，可点击上方按钮添加。</span>
        </div>
      </section>

      <!-- Visitor Invitations -->
      <section class="card stack">
        <div class="card-header" style="margin-bottom: 0">
          <div>
            <h3 class="card-title">访客邀请函（{{ residentsData.invitations?.length ?? 0 }}）</h3>
            <p class="card-desc">管理待响应与历史的小屋做客预约。</p>
          </div>
          <button class="btn btn-sm btn-primary" @click="openInviteDrawer">
            <AppIcon name="message" :size="13" />
            <span>发起访客邀请</span>
          </button>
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
                <strong>{{ inv.guest_name || inv.guest || "访客" }}</strong>
                <span class="badge" :class="INVITE_STATUS_LABELS[inv.status || 'pending']?.cls || ''">
                  {{ INVITE_STATUS_LABELS[inv.status || "pending"]?.label || inv.status }}
                </span>
                <span v-if="inv.place_id" class="badge mono">{{ inv.place_id }}</span>
              </div>
              <div v-if="inv.reason" class="muted" style="font-size: 12px">{{ inv.reason }}</div>
              <div class="muted mono" style="font-size: 11px">
                预约时间：{{ inv.scheduled_at || inv.when || "随时" }}
              </div>
            </div>
            <div class="row" style="gap: 6px">
              <template v-if="inv.status === 'pending'">
                <button class="btn btn-sm btn-primary" @click="respondInvitation(inv, 'accepted')">接受</button>
                <button class="btn btn-sm btn-danger" @click="respondInvitation(inv, 'declined')">婉拒</button>
              </template>
              <template v-else-if="inv.status === 'accepted'">
                <button class="btn btn-sm" @click="respondInvitation(inv, 'completed')">标记结束</button>
                <button class="btn btn-sm btn-danger" @click="respondInvitation(inv, 'cancelled')">取消</button>
              </template>
            </div>
          </article>
        </div>
        <div v-else class="empty-state">
          <AppIcon name="message" :size="22" />
          <span>当前暂无访客邀请记录。</span>
        </div>
      </section>
    </template>

    <!-- 2. Garden & Courtyard Ecology -->
    <template v-else-if="innerSection === 'ecology'">
      <section class="card stack">
        <div class="card-header" style="margin-bottom: 0">
          <div>
            <h3 class="card-title">院落花园、菜畦与储藏室生态</h3>
            <p class="card-desc">实时观测小屋庭院的花草长势、蔬果收成、食材库存与近期餐茶记录。</p>
          </div>
          <div class="row">
            <button class="btn btn-sm btn-primary" :disabled="ecologyBusy" @click="waterGarden">
              <AppIcon name="sparkles" :size="13" />
              <span>浇水养护</span>
            </button>
            <button class="btn btn-sm" :disabled="ecologyBusy" @click="cookDrawerOpen = true">
              <span>准备餐食 / 茶点</span>
            </button>
          </div>
        </div>

        <div class="grid-2">
          <!-- Flowerbed -->
          <article class="card-subtle stack" style="gap: 10px">
            <div class="row-between">
              <strong>庭院花圃 (flowerbed)</strong>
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
              <strong>小菜园 (veg_patch)</strong>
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
          <span class="field-label">储藏室食材库存（{{ pantryEntries.length }} 种）</span>
          <div v-if="pantryEntries.length" class="row" style="flex-wrap: wrap; gap: 6px">
            <span v-for="[item, qty] in pantryEntries" :key="item" class="badge">
              {{ item }} <strong class="mono" style="margin-left: 4px">×{{ qty }}</strong>
            </span>
          </div>
          <div v-else class="muted" style="font-size: 12.5px">储藏室暂无登记食材。</div>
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
      </section>
    </template>

    <!-- 3. Paginated World Activity Feed -->
    <template v-else-if="innerSection === 'activity'">
      <section class="card stack">
        <div class="card-header" style="margin-bottom: 0">
          <div>
            <h3 class="card-title">世界动态回执流</h3>
            <p class="card-desc">完整记录创作进展、房间变动、邻居互动、出行移动与管理操作的时间线回执。</p>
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
          <span>{{ activityLoading ? "正在加载世界动态..." : "当前分类下暂无动态回执记录。" }}</span>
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

    <!-- 4. Keepsakes Archive & 3D Avatar Models -->
    <WorldKeepsakesAvatarsPanel
      v-else
      :api-prefix="apiPrefix"
      :persona-id="personaId"
      @changed="emit('changed')"
    />

    <!-- Upsert Resident Drawer -->
    <BaseDrawer
      :open="residentDrawerOpen"
      :title="residentForm.id ? '编辑邻居居民' : '新增邻居居民'"
      subtitle="维护小屋周边的常驻邻居设定与性格简介。"
      width="460px"
      @close="residentDrawerOpen = false"
    >
      <div class="stack" style="gap: 12px">
        <label class="field">
          <span class="field-label">居民名称</span>
          <input v-model="residentForm.name" class="input" placeholder="例如：林间邮差 / 隔壁花匠" />
        </label>
        <label class="field">
          <span class="field-label">背景简介</span>
          <textarea v-model="residentForm.description" class="textarea" rows="3" placeholder="居民的职业、来历或日常习惯..." />
        </label>
        <label class="field">
          <span class="field-label">性格关键词</span>
          <input v-model="residentForm.personality" class="input" placeholder="例如：健谈、温柔、爱带点心" />
        </label>
        <label class="row" style="font-size: 13px; cursor: pointer">
          <input v-model="residentForm.enabled" type="checkbox" />
          <span>启用该邻居参与日常来访与互动</span>
        </label>
      </div>
      <template #footer>
        <button class="btn" @click="residentDrawerOpen = false">取消</button>
        <button class="btn btn-primary" :disabled="residentSaving" @click="saveResident">
          {{ residentSaving ? "保存中..." : "保存居民" }}
        </button>
      </template>
    </BaseDrawer>

    <!-- Create Invitation Drawer -->
    <BaseDrawer
      :open="inviteDrawerOpen"
      title="发起访客邀请"
      subtitle="邀请邻居居民到小屋指定空间做客。"
      width="440px"
      @close="inviteDrawerOpen = false"
    >
      <div class="stack" style="gap: 12px">
        <label class="field">
          <span class="field-label">受邀访客 (guest)</span>
          <input v-model="inviteForm.guest" list="world-residents-list" class="input" placeholder="输入居民名称或 ID" />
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
            <span class="field-label">会面房间 (place_id)</span>
            <input v-model="inviteForm.place_id" class="input mono" placeholder="living_room / garden" />
          </label>
          <label class="field">
            <span class="field-label">预约时间（可选）</span>
            <input v-model="inviteForm.scheduled_at" class="input" placeholder="如 今晚 20:00" />
          </label>
        </div>
        <label class="field">
          <span class="field-label">邀请事由</span>
          <textarea v-model="inviteForm.reason" class="textarea" rows="3" placeholder="例如：一起喝刚采的薄荷茶、分享新书..." />
        </label>
      </div>
      <template #footer>
        <button class="btn" @click="inviteDrawerOpen = false">取消</button>
        <button class="btn btn-primary" :disabled="inviteSaving" @click="createInvitation">
          {{ inviteSaving ? "发送中..." : "发出邀请" }}
        </button>
      </template>
    </BaseDrawer>

    <!-- Cook / Brew Drawer -->
    <BaseDrawer
      :open="cookDrawerOpen"
      title="准备餐食与茶点"
      subtitle="使用院落菜园与储藏室食材，为角色准备一份餐食或下午茶。"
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
  background: var(--ds-surface-muted);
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
