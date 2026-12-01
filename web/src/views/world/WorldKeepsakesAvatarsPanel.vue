<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from "vue";
import { apiGet, apiPost, unwrapWorld } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import { computeConfigDiff, logAudit } from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import BaseDrawer from "@/components/BaseDrawer.vue";
import SafetyLockBar from "@/components/SafetyLockBar.vue";

interface KeepsakeItem {
  id?: string;
  slot?: string;
  title?: string;
  kind?: string;
  sender?: string;
  summary?: string;
  color?: string;
  placed_at?: string | number;
  archived_at?: string | number;
}

interface KeepsakesPayload {
  persona_id?: string;
  revision?: number;
  updated_at?: string | number;
  slots?: Record<string, KeepsakeItem | null>;
  slot_list?: KeepsakeItem[];
  archive?: KeepsakeItem[];
  legacy_keepsakes?: Array<{ title?: string; note?: string }>;
  available_slots?: string[];
  total_count?: number;
}

interface AvatarModel {
  model_id: string;
  id?: string;
  name?: string;
  format?: string;
  meta?: Record<string, unknown>;
  updated_at?: string | number;
}

interface AvatarSelection {
  persona_id?: string;
  model_id?: string;
  texture_index?: number;
  home_room_id?: string;
  garden_room_id?: string;
  revision?: number;
}

interface AvatarsPayload {
  persona_id?: string;
  models?: AvatarModel[];
  selection?: AvatarSelection;
}

const props = defineProps<{
  apiPrefix: string;
  personaId: string;
}>();

const emit = defineEmits<{ changed: [] }>();

const SLOT_LABELS: Record<string, string> = {
  windowsill_vase: "窗台花瓶",
  table_snack: "桌边茶点",
  desk_charm: "书桌摆件",
  bookshelf_memento: "书架纪念",
  entry_trinket: "玄关小物",
};

const loading = ref(false);
const keepsakes = ref<KeepsakesPayload>({});
const avatars = ref<AvatarsPayload>({});

// Keepsake Place Drawer
const placeDrawerOpen = ref(false);
const placeSaving = ref(false);
const placeForm = reactive({
  slot: "desk_charm",
  title: "",
  kind: "memento",
  sender: "",
  summary: "",
  color: "#246246",
});

// Avatar Register Drawer
const avatarDrawerOpen = ref(false);
const avatarSaving = ref(false);
const avatarForm = reactive({
  model_id: "",
  name: "",
  format: "vrm",
});

// Avatar Selection Safety Lock
const avatarLockUnlocked = ref(false);
const selectionSaving = ref(false);
const selForm = reactive({
  model_id: "",
  texture_index: 0,
  home_room_id: "",
  garden_room_id: "",
});
const selBaseline = reactive({
  model_id: "",
  texture_index: 0,
  home_room_id: "",
  garden_room_id: "",
});
const selDiffs = computed(() =>
  computeConfigDiff(
    { ...selBaseline },
    { ...selForm },
    {
      model_id: "选中模型 ID",
      texture_index: "贴图索引",
      home_room_id: "室内房间 ID",
      garden_room_id: "花园场景 ID",
    }
  )
);

function cancelAvatarEdit() {
  Object.assign(selForm, selBaseline);
  avatarLockUnlocked.value = false;
}

const availableSlots = computed(() =>
  keepsakes.value.available_slots?.length
    ? keepsakes.value.available_slots
    : ["windowsill_vase", "table_snack", "desk_charm", "bookshelf_memento", "entry_trinket"]
);

const slotMap = computed<Record<string, KeepsakeItem>>(() => {
  const out: Record<string, KeepsakeItem> = {};
  if (keepsakes.value.slots && typeof keepsakes.value.slots === "object") {
    for (const [k, v] of Object.entries(keepsakes.value.slots)) {
      if (v && typeof v === "object") out[k] = v;
    }
  }
  for (const item of keepsakes.value.slot_list ?? []) {
    if (item.slot && !out[item.slot]) out[item.slot] = item;
  }
  return out;
});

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

async function loadAll() {
  loading.value = true;
  try {
    const [ksRes, avRes] = await Promise.all([
      apiGet(`${props.apiPrefix}/keepsakes`, { persona_id: props.personaId }).catch(() => ({})),
      apiGet(`${props.apiPrefix}/avatars`, { persona_id: props.personaId }).catch(() => ({})),
    ]);
    keepsakes.value = unwrapWorld<KeepsakesPayload>(ksRes);
    avatars.value = unwrapWorld<AvatarsPayload>(avRes);
    const sel = avatars.value.selection ?? {};
    selForm.model_id = sel.model_id || "";
    selForm.texture_index = Number(sel.texture_index ?? 0);
    selForm.home_room_id = sel.home_room_id || "";
    selForm.garden_room_id = sel.garden_room_id || "";
    Object.assign(selBaseline, selForm);
  } catch (err) {
    pushToast(`加载陈列与形象失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    loading.value = false;
  }
}

function openPlaceDrawer(slot?: string) {
  placeForm.slot = slot || availableSlots.value[0] || "desk_charm";
  placeForm.title = "";
  placeForm.kind = "memento";
  placeForm.sender = "";
  placeForm.summary = "";
  placeForm.color = "#246246";
  placeDrawerOpen.value = true;
}

async function submitPlaceKeepsake() {
  if (!placeForm.title.trim()) {
    pushToast("请填写纪念品名称", "error");
    return;
  }
  placeSaving.value = true;
  try {
    await apiPost(`${props.apiPrefix}/keepsakes`, {
      persona_id: props.personaId,
      action: "place",
      slot: placeForm.slot,
      title: placeForm.title.trim(),
      kind: placeForm.kind.trim() || "memento",
      sender: placeForm.sender.trim() || undefined,
      summary: placeForm.summary.trim() || undefined,
      color: placeForm.color.trim() || undefined,
    });
    void logAudit("world", "place_keepsake", { slot: placeForm.slot, title: placeForm.title.trim() });
    pushToast(`已将「${placeForm.title.trim()}」摆放到${SLOT_LABELS[placeForm.slot] || placeForm.slot}`, "success");
    placeDrawerOpen.value = false;
    await loadAll();
    emit("changed");
  } catch (err) {
    pushToast(`摆放纪念品失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    placeSaving.value = false;
  }
}

async function archiveSlot(slot: string, title?: string) {
  try {
    await apiPost(`${props.apiPrefix}/keepsakes`, {
      persona_id: props.personaId,
      action: "archive",
      slot,
    });
    void logAudit("world", "archive_keepsake", { slot, title });
    pushToast(`已将「${title || slot}」收入归档箱`, "success");
    await loadAll();
    emit("changed");
  } catch (err) {
    pushToast(`归档失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function restoreArchiveItem(item: KeepsakeItem) {
  if (!item.id) return;
  const targetSlot = item.slot && availableSlots.value.includes(item.slot) ? item.slot : availableSlots.value[0];
  try {
    await apiPost(`${props.apiPrefix}/keepsakes`, {
      persona_id: props.personaId,
      action: "restore",
      item_id: item.id,
      slot: targetSlot,
    });
    void logAudit("world", "restore_keepsake", { item_id: item.id, slot: targetSlot });
    pushToast(`已重新摆放「${item.title || item.id}」`, "success");
    await loadAll();
    emit("changed");
  } catch (err) {
    pushToast(`恢复摆放失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function deleteKeepsake(opts: { slot?: string; item_id?: string; title?: string }) {
  const ok = await confirmAction({
    title: "删除小屋纪念品",
    target: opts.title || opts.slot || opts.item_id || "纪念品",
    message: `确定永久删除纪念品「${opts.title || opts.slot || opts.item_id}」吗？`,
    confirmLabel: "确认删除",
    danger: true,
  });
  if (!ok) return;
  try {
    await apiPost(`${props.apiPrefix}/keepsakes`, {
      persona_id: props.personaId,
      action: "delete",
      slot: opts.slot,
      item_id: opts.item_id,
    });
    void logAudit("world", "delete_keepsake", opts);
    pushToast("已删除纪念品", "success");
    await loadAll();
    emit("changed");
  } catch (err) {
    pushToast(`删除失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function selectAvatarModel(modelId: string) {
  selectionSaving.value = true;
  try {
    await apiPost(`${props.apiPrefix}/avatars`, {
      persona_id: props.personaId,
      action: "select",
      model_id: modelId,
      texture_index: Math.max(0, Math.round(Number(selForm.texture_index || 0))),
      home_room_id: selForm.home_room_id.trim() || undefined,
      garden_room_id: selForm.garden_room_id.trim() || undefined,
    });
    void logAudit("world", "select_avatar", { model_id: modelId });
    pushToast(`已切换当前 3D 形象：${modelId}`, "success");
    await loadAll();
    emit("changed");
  } catch (err) {
    pushToast(`切换形象失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    selectionSaving.value = false;
  }
}

async function saveAvatarSelection() {
  if (!selForm.model_id.trim()) {
    pushToast("请先选择一个形象模型", "error");
    return;
  }
  await selectAvatarModel(selForm.model_id.trim());
  avatarLockUnlocked.value = false;
}

async function registerAvatar() {
  if (!avatarForm.name.trim()) {
    pushToast("请填写形象模型名称", "error");
    return;
  }
  avatarSaving.value = true;
  try {
    await apiPost(`${props.apiPrefix}/avatars`, {
      persona_id: props.personaId,
      action: "register",
      model_id: avatarForm.model_id.trim() || undefined,
      name: avatarForm.name.trim(),
      format: avatarForm.format.trim() || "vrm",
    });
    void logAudit("world", "register_avatar", { name: avatarForm.name.trim(), format: avatarForm.format });
    pushToast(`已注册形象模型「${avatarForm.name.trim()}」`, "success");
    avatarDrawerOpen.value = false;
    avatarForm.model_id = "";
    avatarForm.name = "";
    avatarForm.format = "vrm";
    await loadAll();
  } catch (err) {
    pushToast(`注册形象失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    avatarSaving.value = false;
  }
}

async function deleteAvatar(m: AvatarModel) {
  const ok = await confirmAction({
    title: "删除 3D 形象模型",
    target: m.name || m.model_id,
    message: `确定移除形象模型「${m.name || m.model_id}」的注册记录吗？`,
    confirmLabel: "确认删除",
    danger: true,
  });
  if (!ok) return;
  try {
    await apiPost(`${props.apiPrefix}/avatars`, {
      persona_id: props.personaId,
      action: "delete",
      model_id: m.model_id,
    });
    void logAudit("world", "delete_avatar", { model_id: m.model_id });
    pushToast("已移除形象模型", "success");
    await loadAll();
  } catch (err) {
    pushToast(`移除失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

watch(() => props.personaId, loadAll);
onMounted(loadAll);

defineExpose({ refresh: loadAll });
</script>

<template>
  <div class="stack">
    <!-- 1. Keepsakes Slots & Archive -->
    <section class="card stack">
      <div class="card-header" style="margin-bottom: 0">
        <div>
          <h3 class="card-title">纪念品陈列槽位与归档箱</h3>
          <p class="card-desc">管理 3D 小屋五个陈列位上的纪念品摆件，支持随时收进归档箱或重新摆放。</p>
        </div>
        <div class="row">
          <span class="badge badge-terracotta">
            在展 {{ Object.keys(slotMap).length }} / {{ availableSlots.length }} · 归档 {{ keepsakes.archive?.length ?? 0 }}
          </span>
          <button class="btn btn-sm btn-primary" @click="openPlaceDrawer()">
            <AppIcon name="sparkles" :size="13" />
            <span>摆放新纪念品</span>
          </button>
        </div>
      </div>

      <div class="grid-3">
        <article v-for="slot in availableSlots" :key="slot" class="card-subtle stack" style="gap: 8px">
          <div class="row-between">
            <span class="badge badge-info">{{ SLOT_LABELS[slot] || slot }}</span>
            <span class="mono muted" style="font-size: 11px">{{ slot }}</span>
          </div>

          <template v-if="slotMap[slot]">
            <div class="row" style="gap: 8px">
              <span
                class="ks-dot"
                :style="{ background: slotMap[slot].color || 'var(--ds-terracotta)' }"
              />
              <strong style="font-size: 13.5px">{{ slotMap[slot].title || "未命名摆件" }}</strong>
            </div>
            <div class="row" style="flex-wrap: wrap; gap: 4px">
              <span v-if="slotMap[slot].kind" class="badge">{{ slotMap[slot].kind }}</span>
              <span v-if="slotMap[slot].sender" class="badge badge-accent">赠予：{{ slotMap[slot].sender }}</span>
            </div>
            <p v-if="slotMap[slot].summary" class="muted" style="margin: 0; font-size: 12px; line-height: 1.5">
              {{ slotMap[slot].summary }}
            </p>
            <div class="row-between" style="margin-top: auto; padding-top: 6px; border-top: 1px solid var(--ds-border)">
              <span class="muted mono" style="font-size: 11px">{{ formatTime(slotMap[slot].placed_at) }}</span>
              <div class="row" style="gap: 4px">
                <button class="btn btn-sm btn-ghost" @click="archiveSlot(slot, slotMap[slot].title)">归档</button>
                <button
                  class="btn btn-sm btn-ghost"
                  style="color: var(--ds-danger)"
                  @click="deleteKeepsake({ slot, title: slotMap[slot].title })"
                >
                  删除
                </button>
              </div>
            </div>
          </template>
          <template v-else>
            <div class="muted" style="font-size: 12px; padding: 8px 0">此陈列位暂空。</div>
            <button class="btn btn-sm" style="margin-top: auto" @click="openPlaceDrawer(slot)">
              + 摆放到此处
            </button>
          </template>
        </article>
      </div>

      <!-- Archive List -->
      <div class="stack" style="gap: 8px; padding-top: 10px; border-top: 1px solid var(--ds-border)">
        <div class="row-between">
          <span class="field-label">纪念品归档库（{{ keepsakes.archive?.length ?? 0 }}）</span>
          <span v-if="keepsakes.legacy_keepsakes?.length" class="muted" style="font-size: 11.5px">
            兼容旧版记录：{{ keepsakes.legacy_keepsakes.length }} 项
          </span>
        </div>
        <div v-if="keepsakes.archive?.length" class="grid-2">
          <article
            v-for="(item, idx) in keepsakes.archive"
            :key="item.id || idx"
            class="card-subtle row-between"
            style="gap: 10px; padding: 10px 12px"
          >
            <div class="stack" style="gap: 4px; min-width: 0">
              <div class="row" style="gap: 6px; flex-wrap: wrap">
                <span class="ks-dot" :style="{ background: item.color || 'var(--ds-muted)' }" />
                <strong style="font-size: 13px">{{ item.title || "未命名纪念品" }}</strong>
                <span v-if="item.slot" class="badge mono">{{ SLOT_LABELS[item.slot] || item.slot }}</span>
                <span v-if="item.sender" class="badge">赠予：{{ item.sender }}</span>
              </div>
              <div v-if="item.summary" class="muted" style="font-size: 12px">{{ item.summary }}</div>
            </div>
            <div class="row" style="flex-shrink: 0">
              <button v-if="item.id" class="btn btn-sm" @click="restoreArchiveItem(item)">重新摆放</button>
              <button
                v-if="item.id"
                class="btn btn-sm btn-ghost"
                style="color: var(--ds-danger)"
                @click="deleteKeepsake({ item_id: item.id, title: item.title })"
              >
                <AppIcon name="trash" :size="12" />
              </button>
            </div>
          </article>
        </div>
        <div v-else class="muted" style="font-size: 12.5px">归档箱为空，已下架的纪念品会保存在这里。</div>
      </div>
    </section>

    <!-- 2. 3D Avatar Models & Selection -->
    <section class="card stack">
      <div class="card-header" style="margin-bottom: 0">
        <div>
          <h3 class="card-title">3D 小屋形象模型与房间绑定</h3>
          <p class="card-desc">管理角色在 3D 实况小屋中使用的形象模型、贴图编号及主屋/花园房间映射。</p>
        </div>
        <button class="btn btn-sm btn-primary" @click="avatarDrawerOpen = true">
          <AppIcon name="box" :size="13" />
          <span>注册形象模型</span>
        </button>
      </div>

      <div v-if="avatars.models?.length" class="grid-3">
        <article
          v-for="m in avatars.models"
          :key="m.model_id"
          class="card-subtle stack"
          style="gap: 8px"
          :style="avatars.selection?.model_id === m.model_id ? 'border-color: var(--ds-accent)' : ''"
        >
          <div class="row-between">
            <strong style="font-size: 13.5px">{{ m.name || m.model_id }}</strong>
            <span
              class="badge"
              :class="avatars.selection?.model_id === m.model_id ? 'badge-accent' : ''"
            >
              {{ avatars.selection?.model_id === m.model_id ? "当前使用" : m.format || "model" }}
            </span>
          </div>
          <div class="mono muted" style="font-size: 11px">{{ m.model_id }}</div>
          <div class="row-between" style="margin-top: auto; padding-top: 6px; border-top: 1px solid var(--ds-border)">
            <button
              class="btn btn-sm"
              :class="avatars.selection?.model_id === m.model_id ? 'btn-ghost' : 'btn-primary'"
              :disabled="selectionSaving || avatars.selection?.model_id === m.model_id"
              @click="selectAvatarModel(m.model_id)"
            >
              {{ avatars.selection?.model_id === m.model_id ? "已启用" : "设为当前形象" }}
            </button>
            <button
              class="btn btn-sm btn-ghost"
              style="color: var(--ds-danger)"
              title="删除模型记录"
              @click="deleteAvatar(m)"
            >
              <AppIcon name="trash" :size="12" />
            </button>
          </div>
        </article>
      </div>
      <div v-else class="empty-state">
        <AppIcon name="box" :size="22" />
        <span>{{ loading ? "正在加载形象模型..." : "尚未注册自定义 3D 形象模型。" }}</span>
      </div>

      <!-- Protected Selection Settings -->
      <div class="stack" style="gap: 10px; padding-top: 10px; border-top: 1px solid var(--ds-border)">
        <SafetyLockBar
          :unlocked="avatarLockUnlocked"
          :diffs="selDiffs"
          :saving="selectionSaving"
          title="形象房间绑定参数已锁定"
          locked-hint="防止误改 3D 小屋模型与场景映射，解锁后方可编辑。"
          @unlock="avatarLockUnlocked = true"
          @cancel="cancelAvatarEdit"
          @save="saveAvatarSelection"
        />
        <fieldset :disabled="!avatarLockUnlocked" class="safety-fieldset">
          <div class="grid-3">
            <label class="field">
              <span class="field-label">选中模型 ID</span>
              <input v-model="selForm.model_id" class="input mono" placeholder="model_id" />
            </label>
            <label class="field">
              <span class="field-label">贴图索引 (texture_index)</span>
              <input v-model.number="selForm.texture_index" type="number" min="0" step="1" class="input mono" />
            </label>
            <label class="field">
              <span class="field-label">室内房间 ID (home_room_id)</span>
              <input v-model="selForm.home_room_id" class="input mono" placeholder="如 study" />
            </label>
          </div>
          <div class="row" style="margin-top: 10px">
            <label class="field" style="flex: 1; max-width: 300px">
              <span class="field-label">花园场景 ID (garden_room_id)</span>
              <input v-model="selForm.garden_room_id" class="input mono" placeholder="如 courtyard" />
            </label>
          </div>
        </fieldset>
      </div>
    </section>

    <!-- Place Keepsake Drawer -->
    <BaseDrawer
      :open="placeDrawerOpen"
      title="摆放小屋纪念品"
      subtitle="选择陈列位置并填写摆件名称与来历说明；若槽位已有摆件会自动移入归档箱。"
      width="460px"
      @close="placeDrawerOpen = false"
    >
      <div class="stack" style="gap: 12px">
        <label class="field">
          <span class="field-label">陈列槽位</span>
          <select v-model="placeForm.slot" class="select">
            <option v-for="s in availableSlots" :key="s" :value="s">
              {{ SLOT_LABELS[s] || s }} ({{ s }})
            </option>
          </select>
        </label>
        <label class="field">
          <span class="field-label">纪念品名称</span>
          <input v-model="placeForm.title" class="input" placeholder="如 干花玻璃瓶、旅行明信片..." />
        </label>
        <div class="grid-2">
          <label class="field">
            <span class="field-label">类别 (kind)</span>
            <input v-model="placeForm.kind" class="input" placeholder="memento / craft / gift" />
          </label>
          <label class="field">
            <span class="field-label">赠予人 / 来源 (sender)</span>
            <input v-model="placeForm.sender" class="input" placeholder="可选" />
          </label>
        </div>
        <label class="field">
          <span class="field-label">代表色 (color)</span>
          <div class="row">
            <input v-model="placeForm.color" type="color" style="width: 38px; height: 34px; border: 0; background: none" />
            <input v-model="placeForm.color" class="input mono" style="flex: 1" />
          </div>
        </label>
        <label class="field">
          <span class="field-label">来历故事 / 备注</span>
          <textarea v-model="placeForm.summary" class="textarea" rows="3" placeholder="记录这件纪念品背后的小故事..." />
        </label>
      </div>
      <template #footer>
        <button class="btn" @click="placeDrawerOpen = false">取消</button>
        <button class="btn btn-primary" :disabled="placeSaving" @click="submitPlaceKeepsake">
          {{ placeSaving ? "摆放中..." : "确认摆放" }}
        </button>
      </template>
    </BaseDrawer>

    <!-- Register Avatar Drawer -->
    <BaseDrawer
      :open="avatarDrawerOpen"
      title="注册 3D 形象模型"
      subtitle="登记可供 3D 实况小屋加载的 VRM / GLB 形象资源元数据。"
      width="440px"
      @close="avatarDrawerOpen = false"
    >
      <div class="stack" style="gap: 12px">
        <label class="field">
          <span class="field-label">模型显示名称</span>
          <input v-model="avatarForm.name" class="input" placeholder="例如：默认常服 / 冬日大衣" />
        </label>
        <div class="grid-2">
          <label class="field">
            <span class="field-label">模型 ID（留空自动生成）</span>
            <input v-model="avatarForm.model_id" class="input mono" placeholder="可选" />
          </label>
          <label class="field">
            <span class="field-label">文件格式</span>
            <select v-model="avatarForm.format" class="select">
              <option value="vrm">VRM</option>
              <option value="glb">GLB</option>
              <option value="gltf">glTF</option>
              <option value="pixel">Pixel Sprite</option>
            </select>
          </label>
        </div>
      </div>
      <template #footer>
        <button class="btn" @click="avatarDrawerOpen = false">取消</button>
        <button class="btn btn-primary" :disabled="avatarSaving" @click="registerAvatar">
          {{ avatarSaving ? "注册中..." : "注册模型" }}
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
