<script setup lang="ts">
import { placeNames } from "../autonomy/format";
import { computed, onMounted, reactive, ref, watch } from "vue";
import { apiGet, apiPost, unwrapWorld } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import { logAudit } from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import BaseDrawer from "@/components/BaseDrawer.vue";

interface KeepsakeItem {
  id?: string;
  slot?: string;
  title?: string;
  kind?: string;
  sender?: string;
  summary?: string;
  note?: string;
  color?: string;
  archived?: boolean;
  placed_at?: string | number;
  archived_at?: string | number;
}

interface KeepsakesPayload {
  persona_id?: string;
  revision?: number;
  updated_at?: string | number;
  items?: KeepsakeItem[];
  slots?: Record<string, KeepsakeItem | null>;
  slot_list?: KeepsakeItem[];
  archive?: KeepsakeItem[];
  legacy_keepsakes?: Array<{ title?: string; note?: string }>;
  total_count?: number;
}

interface SceneRoomEntry {
  id?: string;
  name?: string;
  label?: string;
  description?: string;
  items?: string[];
}

interface ScenePayload {
  persona_id?: string;
  location_mode?: "home" | "outing" | string;
  current_room?: string;
  active_place_id?: string;
  active_place_name?: string;
  rooms?: Record<string, SceneRoomEntry> | SceneRoomEntry[];
  carrying?: string[];
  active_action?: { kind?: string; target?: string; label?: string } | null;
  updated_at?: string | number;
}

const props = defineProps<{
  apiPrefix: string;
  personaId: string;
}>();

const emit = defineEmits<{ changed: [] }>();

const ROOM_LABELS: Record<string, string> = {
  study: "书房",
  bedroom: "卧室",
  living_room: "客厅",
  kitchen: "厨房",
  dining_room: "餐厅",
  balcony: "阳台",
  courtyard: "庭院",
};

const KIND_LABELS: Record<string, string> = {
  gift: "礼物",
  memento: "纪念品",
  daily: "日常物件",
  craft: "手作",
  parcel: "寄件",
};

const loading = ref(false);
const sceneBusy = ref(false);
const keepsakes = ref<KeepsakesPayload>({});
const scene = ref<ScenePayload>({});

// Add Gift / Item Drawer
const placeDrawerOpen = ref(false);
const placeSaving = ref(false);
const placeForm = reactive({
  title: "",
  kind: "gift",
  sender: "",
  summary: "",
  color: "#246246",
});

const activeItems = computed<KeepsakeItem[]>(() => {
  const out: KeepsakeItem[] = [];
  const seen = new Set<string>();
  const pushUnique = (item: KeepsakeItem | null | undefined) => {
    if (!item || typeof item !== "object") return;
    if (item.archived || item.archived_at) return;
    const key = item.id || `${item.title || ""}::${item.sender || ""}::${item.placed_at || ""}`;
    if (seen.has(key)) return;
    seen.add(key);
    out.push(item);
  };

  if (Array.isArray(keepsakes.value.items) && keepsakes.value.items.length) {
    for (const it of keepsakes.value.items) pushUnique(it);
  } else {
    for (const it of keepsakes.value.slot_list ?? []) pushUnique(it);
    if (keepsakes.value.slots && typeof keepsakes.value.slots === "object") {
      for (const it of Object.values(keepsakes.value.slots)) pushUnique(it);
    }
  }
  return out;
});

const archivedItems = computed<KeepsakeItem[]>(() => {
  const out: KeepsakeItem[] = [];
  const seen = new Set<string>();
  const pushUnique = (item: KeepsakeItem | null | undefined) => {
    if (!item || typeof item !== "object") return;
    const key = item.id || `${item.title || ""}::${item.archived_at || ""}`;
    if (seen.has(key)) return;
    seen.add(key);
    out.push(item);
  };
  for (const it of keepsakes.value.archive ?? []) pushUnique(it);
  for (const it of keepsakes.value.items ?? []) {
    if (it.archived || it.archived_at) pushUnique(it);
  }
  return out;
});

const roomList = computed<Array<{ id: string; name: string; items: string[]; description: string }>>(() => {
  const raw = scene.value.rooms;
  if (!raw) return [];
  if (Array.isArray(raw)) {
    return raw.map((r, idx) => {
      const id = r.id || `room_${idx}`;
      return {
        id,
        name: r.name || r.label || ROOM_LABELS[id] || id,
        items: Array.isArray(r.items) ? r.items : [],
        description: r.description || "",
      };
    });
  }
  return Object.entries(raw).map(([id, r]) => ({
    id,
    name: r?.name || r?.label || ROOM_LABELS[id] || id,
    items: Array.isArray(r?.items) ? r.items : [],
    description: r?.description || "",
  }));
});

const currentRoomName = computed(() => {
  const cur = (scene.value.current_room || "").trim();
  if (!cur) return "家中";
  const found = roomList.value.find((r) => r.id === cur);
  return found?.name || ROOM_LABELS[cur] || cur;
});

const isOuting = computed(() => scene.value.location_mode === "outing");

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

interface Handmade { object_id:string; name:string; description:string; position:string; revision:number }
const personalCabinet = ref<Handmade[]>([]);
let loadTicket = 0;
async function loadAll() {
  loading.value = true;
  try {
    const ticket = ++loadTicket;
    const pid = props.personaId;
    personalCabinet.value = [];
    const [ksRes, scRes, cabinet] = await Promise.all([
      apiGet(`${props.apiPrefix}/keepsakes`, { persona_id: props.personaId }),
      apiGet(`${props.apiPrefix}/scene`, { persona_id: props.personaId }),
      apiGet(`${props.apiPrefix}/autonomy/goals`, {persona_id:pid,view:"cabinet"}).catch(()=>null),
    ]);
    if (ticket !== loadTicket || pid !== props.personaId) return;
    const made = cabinet ? unwrapWorld<{persona_id?:string;objects?:Handmade[]}>(cabinet) : null;
    if (made && made.persona_id===pid) personalCabinet.value = made.objects || [];
    keepsakes.value = unwrapWorld<KeepsakesPayload>(ksRes);
    scene.value = unwrapWorld<ScenePayload>(scRes);
  } catch (err) {
    pushToast(`加载礼物与房间状态失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    loading.value = false;
  }
}

function openPlaceDrawer() {
  placeForm.title = "";
  placeForm.kind = "gift";
  placeForm.sender = "";
  placeForm.summary = "";
  placeForm.color = "#246246";
  placeDrawerOpen.value = true;
}

async function submitPlaceKeepsake() {
  if (!placeForm.title.trim()) {
    pushToast("请填写礼物或物件名称", "error");
    return;
  }
  placeSaving.value = true;
  try {
    await apiPost(`${props.apiPrefix}/keepsakes`, {
      persona_id: props.personaId,
      action: "place",
      title: placeForm.title.trim(),
      kind: placeForm.kind.trim() || "gift",
      sender: placeForm.sender.trim() || undefined,
      summary: placeForm.summary.trim() || undefined,
      color: placeForm.color.trim() || undefined,
    });
    void logAudit("world", "place_keepsake", { title: placeForm.title.trim(), sender: placeForm.sender.trim() || undefined });
    pushToast(`已收下「${placeForm.title.trim()}」到身边物件`, "success");
    placeDrawerOpen.value = false;
    await loadAll();
    emit("changed");
  } catch (err) {
    pushToast(`添加失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    placeSaving.value = false;
  }
}

async function archiveItem(item: KeepsakeItem) {
  try {
    await apiPost(`${props.apiPrefix}/keepsakes`, {
      persona_id: props.personaId,
      action: "archive",
      item_id: item.id || undefined,
      slot: item.slot || undefined,
    });
    void logAudit("world", "archive_keepsake", { item_id: item.id, title: item.title });
    pushToast(`已将「${item.title || "物件"}」收进归档箱`, "success");
    await loadAll();
    emit("changed");
  } catch (err) {
    pushToast(`归档失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function restoreArchiveItem(item: KeepsakeItem) {
  if (!item.id) return;
  try {
    await apiPost(`${props.apiPrefix}/keepsakes`, {
      persona_id: props.personaId,
      action: "restore",
      item_id: item.id,
    });
    void logAudit("world", "restore_keepsake", { item_id: item.id });
    pushToast(`已将「${item.title || item.id}」放回手边`, "success");
    await loadAll();
    emit("changed");
  } catch (err) {
    pushToast(`恢复失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function deleteKeepsake(item: KeepsakeItem) {
  const ok = await confirmAction({
    title: "删除礼物 / 身边物件",
    target: item.title || item.id || "物件",
    message: `确定永久删除「${item.title || item.id || "未命名物件"}」吗？`,
    confirmLabel: "确认删除",
    danger: true,
  });
  if (!ok) return;
  try {
    await apiPost(`${props.apiPrefix}/keepsakes`, {
      persona_id: props.personaId,
      action: "delete",
      item_id: item.id || undefined,
      slot: item.slot || undefined,
    });
    void logAudit("world", "delete_keepsake", { item_id: item.id, title: item.title });
    pushToast("已删除物件", "success");
    await loadAll();
    emit("changed");
  } catch (err) {
    pushToast(`删除失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function switchRoom(roomId: string) {
  sceneBusy.value = true;
  try {
    const res = await apiPost(`${props.apiPrefix}/scene`, {
      persona_id: props.personaId,
      kind: "enter",
      target: roomId,
    });
    scene.value = unwrapWorld<ScenePayload>(res);
    pushToast(`已切换到「${ROOM_LABELS[roomId] || roomId}」`, "success");
    emit("changed");
  } catch (err) {
    pushToast(`切换房间失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    sceneBusy.value = false;
  }
}

async function returnHome() {
  sceneBusy.value = true;
  try {
    const res = await apiPost(`${props.apiPrefix}/scene`, {
      persona_id: props.personaId,
      kind: "return_home",
    });
    scene.value = unwrapWorld<ScenePayload>(res);
    pushToast("已返回家中", "success");
    emit("changed");
  } catch (err) {
    pushToast(`操作失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    sceneBusy.value = false;
  }
}

watch(() => props.personaId, loadAll);
onMounted(loadAll);

defineExpose({ refresh: loadAll });
</script>

<template>
  <div class="stack">
    <!-- 1. Gifts & Belongings (Flexible Slotless List) -->
    <section class="card stack">
      <div class="card-header" style="margin-bottom: 0; flex-wrap: wrap; gap: 10px">
        <div>
          <h3 class="card-title">礼物与身边物件</h3>
          <p class="card-desc">记录群友赠予的礼物与角色手边常备物件；在聊到相关话题或送礼人发言时会自然浮现。</p>
        </div>
        <div class="row" style="gap: 8px; flex-wrap: wrap">
          <span class="badge badge-terracotta">
            手边 {{ activeItems.length }} 件 · 归档 {{ archivedItems.length }} 件
          </span>
          <button class="btn btn-sm btn-primary" @click="openPlaceDrawer">
            <AppIcon name="sparkles" :size="13" />
            <span>记录新礼物 / 物件</span>
          </button>
        </div>
      </div>

      <div v-if="activeItems.length" class="grid-3">
        <article
          v-for="(item, idx) in activeItems"
          :key="item.id || idx"
          class="card-subtle stack"
          style="gap: 8px"
        >
          <div class="row" style="gap: 8px">
            <span class="ks-dot" :style="{ background: item.color || 'var(--ds-terracotta)' }" />
            <strong style="font-size: 13.5px">{{ item.title || "未命名物件" }}</strong>
          </div>
          <div class="row" style="flex-wrap: wrap; gap: 4px">
            <span v-if="item.kind" class="badge">{{ KIND_LABELS[item.kind] || item.kind }}</span>
            <span v-if="item.sender" class="badge badge-accent">赠予：{{ item.sender }}</span>
          </div>
          <p v-if="item.summary || item.note" class="muted" style="margin: 0; font-size: 12px; line-height: 1.5">
            {{ item.summary || item.note }}
          </p>
          <div class="row-between" style="margin-top: auto; padding-top: 6px; border-top: 1px solid var(--ds-border)">
            <span class="muted mono" style="font-size: 11px">{{ formatTime(item.placed_at) || "已收下" }}</span>
            <div class="row" style="gap: 4px">
              <button class="btn btn-sm btn-ghost" @click="archiveItem(item)">归档</button>
              <button
                class="btn btn-sm btn-ghost"
                style="color: var(--ds-danger)"
                @click="deleteKeepsake(item)"
              >
                删除
              </button>
            </div>
          </div>
        </article>
      </div>
      <div v-else class="empty-state">
        <AppIcon name="star" :size="22" />
        <span>{{ loading ? "正在加载身边物件..." : "暂无手边礼物或物件，可点击上方按钮记录，或在群聊中自然赠予。" }}</span>
      </div>

      <section v-if="personalCabinet.length" class="stack" aria-label="自己的手作">
        <span class="field-label">自己的手作 · {{ personalCabinet.length }}</span>
        <div class="grid-2">
          <article class="card-subtle stack" style="padding:12px; gap:6px; overflow-wrap:anywhere"
            v-for="item in personalCabinet" :key="item.object_id">
            <div class="row wrap"><span class="badge">{{placeNames[item.position]}}</span><b>{{item.name}}</b></div>
            <small class="muted">{{item.description}}</small>
          </article>
        </div>
      </section>

      <!-- Archive List -->
      <div class="stack" style="gap: 8px; padding-top: 10px; border-top: 1px solid var(--ds-border)">
        <div class="row-between">
          <span class="field-label">物件归档箱（{{ archivedItems.length }}）</span>
          <span v-if="keepsakes.legacy_keepsakes?.length" class="muted" style="font-size: 11.5px">
            兼容旧版记录：{{ keepsakes.legacy_keepsakes.length }} 项
          </span>
        </div>
        <div v-if="archivedItems.length" class="grid-2">
          <article
            v-for="(item, idx) in archivedItems"
            :key="item.id || idx"
            class="card-subtle row-between"
            style="gap: 10px; padding: 10px 12px"
          >
            <div class="stack" style="gap: 4px; min-width: 0">
              <div class="row" style="gap: 6px; flex-wrap: wrap">
                <span class="ks-dot" :style="{ background: item.color || 'var(--ds-muted)' }" />
                <strong style="font-size: 13px">{{ item.title || "未命名物件" }}</strong>
                <span v-if="item.sender" class="badge">赠予：{{ item.sender }}</span>
              </div>
              <div v-if="item.summary || item.note" class="muted" style="font-size: 12px">{{ item.summary || item.note }}</div>
              <div v-if="item.archived_at" class="muted mono" style="font-size: 11px">
                归档于 {{ formatTime(item.archived_at) }}
              </div>
            </div>
            <div class="row" style="flex-shrink: 0">
              <button v-if="item.id" class="btn btn-sm" @click="restoreArchiveItem(item)">放回手边</button>
              <button
                class="btn btn-sm btn-ghost"
                style="color: var(--ds-danger)"
                @click="deleteKeepsake(item)"
              >
                <AppIcon name="trash" :size="12" />
              </button>
            </div>
          </article>
        </div>
        <div v-else class="muted" style="font-size: 12.5px">归档箱为空，暂时收起的物件会保存在这里。</div>
      </div>
    </section>

    <!-- 2. Compact Current Home Room & Carrying Items Card -->
    <section class="card stack">
      <div class="row-between" style="flex-wrap: wrap; gap: 8px">
        <div>
          <h3 class="card-title">当前居家房间与随身物品</h3>
          <p class="card-desc">与角色时钟单轨同步的统一位置状态（居家房间或真实城市外出地点）。</p>
        </div>
        <div class="row" style="gap: 6px; flex-wrap: wrap">
          <span class="badge" :class="isOuting ? 'badge-terracotta' : 'badge-accent'">
            {{ isOuting ? `外出中 · ${scene.active_place_name || "城市街区"}` : `居家 · ${currentRoomName}` }}
          </span>
          <button v-if="isOuting" class="btn btn-sm" :disabled="sceneBusy" @click="returnHome">
            回到家中
          </button>
        </div>
      </div>

      <!-- Carrying Items -->
      <div class="row" style="flex-wrap: wrap; gap: 6px; align-items: center">
        <span class="field-label" style="margin: 0">随身物品：</span>
        <template v-if="scene.carrying?.length">
          <span v-for="(item, idx) in scene.carrying" :key="idx" class="badge badge-info">{{ item }}</span>
        </template>
        <span v-else class="muted" style="font-size: 12px">当前未携带特定物品</span>
      </div>

      <!-- Home Room List -->
      <div v-if="roomList.length" class="grid-2" style="gap: 8px">
        <article
          v-for="rm in roomList"
          :key="rm.id"
          class="card-subtle stack"
          style="gap: 6px; padding: 10px 12px"
          :style="!isOuting && scene.current_room === rm.id ? 'border-color: var(--ds-accent)' : ''"
        >
          <div class="row-between">
            <div class="row" style="gap: 6px">
              <strong style="font-size: 13px">{{ rm.name }}</strong>
              <span class="mono muted" style="font-size: 11px">{{ rm.id }}</span>
            </div>
            <span v-if="!isOuting && scene.current_room === rm.id" class="badge badge-accent">当前所在</span>
            <button
              v-else
              class="btn btn-sm btn-ghost"
              style="padding: 2px 8px"
              :disabled="sceneBusy"
              @click="switchRoom(rm.id)"
            >
              前往
            </button>
          </div>
          <div v-if="rm.items.length" class="row" style="flex-wrap: wrap; gap: 4px">
            <span v-for="(it, idx) in rm.items" :key="idx" class="badge">{{ it }}</span>
          </div>
          <div v-else class="muted" style="font-size: 11.5px">房间陈设整洁</div>
        </article>
      </div>
      <div v-else class="muted" style="font-size: 12.5px">暂无房间清单数据。</div>
    </section>

    <!-- Add Gift / Belonging Drawer -->
    <BaseDrawer
      :open="placeDrawerOpen"
      title="记录新礼物 / 身边物件"
      subtitle="添加一件群友送的礼物或角色手边常备物件，不限槽位数量。"
      width="460px"
      @close="placeDrawerOpen = false"
    >
      <div class="stack" style="gap: 12px">
        <label class="field">
          <span class="field-label">物件名称</span>
          <input v-model="placeForm.title" class="input" placeholder="如 浅蓝保温杯、干花书签、手冲滤杯..." />
        </label>
        <div class="grid-2">
          <label class="field">
            <span class="field-label">类别</span>
            <select v-model="placeForm.kind" class="select">
              <option value="gift">礼物 (gift)</option>
              <option value="memento">纪念品 (memento)</option>
              <option value="daily">日常物件 (daily)</option>
              <option value="craft">手作 (craft)</option>
            </select>
          </label>
          <label class="field">
            <span class="field-label">赠予人 / 来源（可选）</span>
            <input v-model="placeForm.sender" class="input" placeholder="如 小明" />
          </label>
        </div>
        <label class="field">
          <span class="field-label">代表色</span>
          <div class="row">
            <input v-model="placeForm.color" type="color" style="width: 38px; height: 34px; border: 0; background: none" />
            <input v-model="placeForm.color" class="input mono" style="flex: 1" />
          </div>
        </label>
        <label class="field">
          <span class="field-label">附言 / 来历备注</span>
          <textarea v-model="placeForm.summary" class="textarea" rows="3" placeholder="记录这件礼物或物件背后的小故事..." />
        </label>
      </div>
      <template #footer>
        <button class="btn" @click="placeDrawerOpen = false">取消</button>
        <button class="btn btn-primary" :disabled="placeSaving" @click="submitPlaceKeepsake">
          {{ placeSaving ? "保存中..." : "确认添加" }}
        </button>
      </template>
    </BaseDrawer>
  </div>
</template>

<style scoped>
.ks-dot {
  width: 10px;
  height: 10px;
  border-radius: 999px;
  flex-shrink: 0;
  border: 1px solid rgba(0, 0, 0, 0.14);
}
</style>
