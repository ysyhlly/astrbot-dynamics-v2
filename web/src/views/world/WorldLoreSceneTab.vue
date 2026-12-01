<script setup lang="ts">
import { onMounted, reactive, ref, watch } from "vue";
import { apiGet, apiPost, unwrapWorld } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import { logAudit } from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import BaseModal from "@/components/BaseModal.vue";
import ImageLightbox from "@/components/ImageLightbox.vue";

interface WorldEntry {
  uid: string;
  name?: string;
  keys?: string[];
  content?: string;
  enabled?: boolean;
  priority?: number;
  constant?: boolean;
}

interface WorldBookItem {
  id: string;
  name: string;
  description?: string;
  enabled?: boolean;
  entries?: WorldEntry[];
}

interface CharacterCardItem {
  id: string;
  name: string;
  persona_id?: string;
  description?: string;
  personality?: string;
  scenario?: string;
  tags?: string[];
}

interface PostcardItem {
  postcard_id?: string;
  title?: string;
  caption?: string;
  shot?: string;
  renderer?: string;
  mime?: string;
  data_url?: string;
  data_base64?: string;
}

const props = defineProps<{
  apiPrefix: string;
  personaId: string;
  scene?: { cabin_style?: string; keepsakes?: Array<{ title?: string; note?: string }> };
  mapDoc?: { mode?: string; seed?: string; name?: string; latitude?: number; longitude?: number };
}>();

const emit = defineEmits<{ changed: [] }>();

const worldbooks = ref<WorldBookItem[]>([]);
const cards = ref<CharacterCardItem[]>([]);
const postcards = ref<PostcardItem[]>([]);
const streamEvents = ref<Array<Record<string, unknown>>>([]);
const streamSeq = ref(0);
const lightbox = reactive({ open: false, src: "", title: "" });

// Worldbook trigger preview, search & batch toggle, entry modal
const entrySearch = ref("");
const selectedUids = reactive<Record<string, string[]>>({});
const batchToggleBusy = ref(false);
const previewText = ref("");
const previewResult = ref<{ auto_scenario?: string; matched_uids?: string[]; preview?: string } | null>(null);
const entryModalOpen = ref(false);
const entryBookId = ref("");
const entryForm = reactive({
  uid: "",
  name: "",
  keys: "",
  content: "",
  priority: 100,
  constant: false,
  enabled: true,
});

// Character Card modal (CRUD + SillyTavern JSON import)
const cardModalOpen = ref(false);
const cardImportJson = ref("");
const cardForm = reactive({
  id: "",
  name: "",
  persona_id: "",
  description: "",
  personality: "",
  tags: "",
});

// Map / Weather / Scene forms
const mapForm = reactive({
  mode: "virtual",
  seed: "",
  name: "",
  latitude: 31.23,
  longitude: 121.47,
  timezone: "Asia/Shanghai",
});
const weatherForm = reactive({ mode: "simulated", climate: "temperate" });
const cabinStyle = ref("cottage");
const keepsakeForm = reactive({ title: "", note: "" });

async function loadAll() {
  const [wbRes, cardRes, pcRes, streamRes] = await Promise.all([
    apiGet(`${props.apiPrefix}/worldbooks`).catch(() => ({ items: [] })),
    apiGet(`${props.apiPrefix}/cards`).catch(() => ({ items: [] })),
    apiGet(`${props.apiPrefix}/postcards`, {
      persona_id: props.personaId,
      limit: 12,
    }).catch(() => ({ items: [] })),
    apiGet(`${props.apiPrefix}/stream`, {
      persona_id: props.personaId,
      since_seq: 0,
    }).catch(() => ({ seq: 0, events: [] })),
  ]);
  worldbooks.value = unwrapWorld<{ items?: WorldBookItem[] }>(wbRes).items ?? [];
  cards.value = unwrapWorld<{ items?: CharacterCardItem[] }>(cardRes).items ?? [];
  postcards.value = unwrapWorld<{ items?: PostcardItem[] }>(pcRes).items ?? [];
  const streamData = unwrapWorld<{ seq?: number; events?: Array<Record<string, unknown>> }>(streamRes);
  streamSeq.value = streamData.seq ?? 0;
  streamEvents.value = streamData.events ?? [];
  cabinStyle.value = props.scene?.cabin_style || "cottage";
  mapForm.mode = props.mapDoc?.mode || "virtual";
  mapForm.seed = props.mapDoc?.seed || "";
  mapForm.name = props.mapDoc?.name || "";
}

async function testWorldbookTrigger() {
  if (!previewText.value.trim()) return;
  try {
    const res = await apiPost(`${props.apiPrefix}/worldbooks`, {
      action: "preview",
      text: previewText.value.trim(),
    });
    previewResult.value = unwrapWorld<NonNullable<typeof previewResult.value>>(res);
  } catch (err) {
    pushToast(`测试失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

function openEntryEditor(bookId: string, ent?: WorldEntry) {
  entryBookId.value = bookId;
  entryForm.uid = ent?.uid || "";
  entryForm.name = ent?.name || "";
  entryForm.keys = (ent?.keys || []).join(", ");
  entryForm.content = ent?.content || "";
  entryForm.priority = ent?.priority ?? 100;
  entryForm.constant = Boolean(ent?.constant);
  entryForm.enabled = ent?.enabled !== false;
  entryModalOpen.value = true;
}

async function saveWorldEntry() {
  if (!entryBookId.value) return;
  try {
    await apiPost(`${props.apiPrefix}/worldbooks/entry`, {
      book_id: entryBookId.value,
      action: "upsert",
      entry: {
        uid: entryForm.uid || undefined,
        name: entryForm.name.trim(),
        keys: entryForm.keys.split(/[,，]+/).map((s) => s.trim()).filter(Boolean),
        content: entryForm.content.trim(),
        priority: entryForm.priority,
        constant: entryForm.constant,
        enabled: entryForm.enabled,
      },
    });
    entryModalOpen.value = false;
    pushToast("世界书条目已保存", "success");
    await loadAll();
  } catch (err) {
    pushToast(`保存失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

function filteredEntries(wb: WorldBookItem): WorldEntry[] {
  const all = wb.entries || [];
  const q = entrySearch.value.trim().toLowerCase();
  if (!q) return all;
  return all.filter((e) => {
    const hay = `${e.name || ""} ${e.uid} ${(e.keys || []).join(" ")} ${e.content || ""}`.toLowerCase();
    return hay.includes(q);
  });
}

function toggleEntrySelect(bookId: string, uid: string) {
  const cur = selectedUids[bookId] || [];
  selectedUids[bookId] = cur.includes(uid) ? cur.filter((x) => x !== uid) : [...cur, uid];
}

function selectAllBookEntries(wb: WorldBookItem) {
  const visible = filteredEntries(wb).map((e) => e.uid);
  const cur = selectedUids[wb.id] || [];
  if (visible.length && visible.every((u) => cur.includes(u))) {
    selectedUids[wb.id] = [];
  } else {
    selectedUids[wb.id] = visible;
  }
}

async function batchToggleEntries(bookId: string, enabled: boolean) {
  const uids = selectedUids[bookId] || [];
  if (!uids.length) return;
  const label = enabled ? "批量启用" : "批量停用";
  const ok = await confirmAction({
    title: `${label}世界书条目`,
    target: `${uids.length} 条世界书设定`,
    message: `确定${label}选中的 ${uids.length} 条世界书条目吗？`,
    confirmLabel: `确认${label}`,
    danger: !enabled,
  });
  if (!ok) return;
  batchToggleBusy.value = true;
  try {
    await apiPost(`${props.apiPrefix}/worldbooks/batch_toggle`, {
      book_id: bookId,
      uids,
      enabled,
    });
    void logAudit("world", "worldbook_batch_toggle", { book_id: bookId, count: uids.length, enabled });
    selectedUids[bookId] = [];
    pushToast(`已${label} ${uids.length} 条世界书条目`, "success");
    await loadAll();
  } catch (err) {
    pushToast(`${label}失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    batchToggleBusy.value = false;
  }
}

async function mutateEntry(bookId: string, uid: string, action: "toggle" | "delete") {
  if (action === "delete") {
    const ok = await confirmAction({
      title: "删除世界书条目",
      target: uid,
      message: "确定删除该世界书设定条目吗？删除后将不再触发注入。",
      confirmLabel: "确认删除",
      danger: true,
    });
    if (!ok) return;
  }
  try {
    await apiPost(`${props.apiPrefix}/worldbooks/entry`, {
      book_id: bookId,
      action,
      entry: { uid },
    });
    if (action === "delete") void logAudit("world", "delete_worldbook_entry", { book_id: bookId, uid });
    pushToast(action === "delete" ? "已删除条目" : "已切换启用状态", "success");
    await loadAll();
  } catch (err) {
    pushToast(`操作失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

function openCardModal(card?: CharacterCardItem) {
  cardForm.id = card?.id || "";
  cardForm.name = card?.name || "";
  cardForm.persona_id = card?.persona_id || props.personaId;
  cardForm.description = card?.description || "";
  cardForm.personality = card?.personality || "";
  cardForm.tags = (card?.tags || []).join(", ");
  cardImportJson.value = "";
  cardModalOpen.value = true;
}

async function saveCard() {
  try {
    if (cardImportJson.value.trim()) {
      const parsed = JSON.parse(cardImportJson.value);
      await apiPost(`${props.apiPrefix}/cards`, parsed);
      pushToast("已导入 SillyTavern 角色卡 JSON", "success");
    } else {
      await apiPost(`${props.apiPrefix}/cards`, {
        card: {
          id: cardForm.id || undefined,
          name: cardForm.name.trim(),
          persona_id: cardForm.persona_id.trim(),
          description: cardForm.description.trim(),
          personality: cardForm.personality.trim(),
          tags: cardForm.tags.split(/[,，]+/).map((s) => s.trim()).filter(Boolean),
        },
      });
      pushToast("已保存角色卡", "success");
    }
    cardModalOpen.value = false;
    await loadAll();
    emit("changed");
  } catch (err) {
    pushToast(`保存角色卡失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function exportCardJson(cardId: string) {
  try {
    const res = await apiGet(`${props.apiPrefix}/cards/export`, { card_id: cardId });
    const text = JSON.stringify(unwrapWorld(res), null, 2);
    await navigator.clipboard?.writeText(text).catch(() => undefined);
    pushToast("已导出 SillyTavern V2 JSON（并尝试复制到剪贴板）", "success");
  } catch (err) {
    pushToast(`导出失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function deleteCard(cardId: string) {
  const ok = await confirmAction({
    title: "删除角色卡",
    target: cardId,
    message: "确定永久删除这张角色卡吗？建议删除前先「导出」SillyTavern JSON 备份。",
    confirmLabel: "确认删除角色卡",
    danger: true,
    highDanger: true,
  });
  if (!ok) return;
  try {
    await apiPost(`${props.apiPrefix}/cards`, { action: "delete", card_id: cardId });
    void logAudit("world", "delete_character_card", { card_id: cardId });
    pushToast("已删除角色卡", "success");
    await loadAll();
  } catch (err) {
    pushToast(`删除失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function saveMapConfig() {
  try {
    if (mapForm.mode === "real") {
      await apiPost(`${props.apiPrefix}/map`, {
        persona_id: props.personaId,
        mode: "real",
        name: mapForm.name,
        latitude: mapForm.latitude,
        longitude: mapForm.longitude,
        timezone: mapForm.timezone,
      });
    } else {
      await apiPost(`${props.apiPrefix}/map`, {
        persona_id: props.personaId,
        mode: "virtual",
        seed: mapForm.seed,
      });
    }
    pushToast("地图配置已更新", "success");
    emit("changed");
  } catch (err) {
    pushToast(`地图配置失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function uploadAzgaarMap(ev: Event) {
  const file = (ev.target as HTMLInputElement).files?.[0];
  if (!file) return;
  try {
    const mapText = await file.text();
    await apiPost(`${props.apiPrefix}/map`, {
      persona_id: props.personaId,
      action: "upload_azgaar",
      map_data: mapText,
      name: file.name,
    });
    pushToast(`已上传 Azgaar 地图文件：${file.name}`, "success");
    emit("changed");
  } catch (err) {
    pushToast(`上传失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function refreshWeather() {
  try {
    await apiPost(`${props.apiPrefix}/weather`, {
      persona_id: props.personaId,
      ...weatherForm,
    });
    await apiGet(`${props.apiPrefix}/weather`, { persona_id: props.personaId, refresh: 1 });
    pushToast("天气配置已保存并刷新", "success");
    emit("changed");
  } catch (err) {
    pushToast(`天气更新失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function updateCabinStyle() {
  try {
    await apiPost(`${props.apiPrefix}/scene`, {
      persona_id: props.personaId,
      cabin_style: cabinStyle.value,
    });
    pushToast("已切换小屋装潢风格", "success");
    emit("changed");
  } catch (err) {
    pushToast(`切换失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function addKeepsake() {
  if (!keepsakeForm.title.trim()) return;
  try {
    await apiPost(`${props.apiPrefix}/scene`, {
      persona_id: props.personaId,
      keepsake: { title: keepsakeForm.title.trim(), note: keepsakeForm.note.trim() },
    });
    keepsakeForm.title = "";
    keepsakeForm.note = "";
    pushToast("已添加小屋纪念品", "success");
    emit("changed");
  } catch (err) {
    pushToast(`添加失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function deleteKeepsake(title?: string, index?: number) {
  const ok = await confirmAction({
    title: "移除小屋纪念品",
    target: title || `#${index ?? 0}`,
    message: `确定从小屋陈设中移除纪念品「${title || "未命名"}」吗？`,
    confirmLabel: "确认移除",
    danger: true,
  });
  if (!ok) return;
  try {
    await apiPost(`${props.apiPrefix}/scene`, {
      persona_id: props.personaId,
      keepsake_action: "delete",
      title,
      index,
    });
    pushToast("已移除纪念品", "success");
    emit("changed");
  } catch (err) {
    pushToast(`移除失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function generatePostcard() {
  try {
    await apiPost(`${props.apiPrefix}/postcard`, {
      persona_id: props.personaId,
      prefer_3d: false,
      save: true,
    });
    pushToast("新明信片已渲染并收入画廊", "success");
    await loadAll();
  } catch (err) {
    pushToast(`渲染明信片失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function deletePostcard(id?: string) {
  if (!id) return;
  const ok = await confirmAction({
    title: "删除明信片",
    target: id,
    message: "确定从画廊中永久删除这张世界明信片吗？",
    confirmLabel: "确认删除",
    danger: true,
  });
  if (!ok) return;
  try {
    await apiPost(`${props.apiPrefix}/postcards`, { action: "delete", postcard_id: id });
    void logAudit("world", "delete_postcard", { postcard_id: id });
    pushToast("已删除明信片", "success");
    await loadAll();
  } catch (err) {
    pushToast(`删除失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

function postcardSrc(pc: PostcardItem): string {
  if (pc.data_url) return pc.data_url;
  if (pc.data_base64) return `data:${pc.mime || "image/png"};base64,${pc.data_base64}`;
  return "";
}

watch(() => props.personaId, loadAll);
onMounted(loadAll);
</script>

<template>
  <div class="stack">
    <!-- Worldbook CRUD + Trigger Matcher -->
    <section class="card stack">
      <div class="row-between">
        <div>
          <h3 class="card-title">世界书条目管理与触发测试（{{ worldbooks.length }} 本）</h3>
          <p class="card-desc">支持逐条新增/编辑/开关/删除设定，并模拟文本检验世界书命中结果。</p>
        </div>
      </div>

      <div class="row" style="flex-wrap: wrap; gap: 8px">
        <input
          v-model="entrySearch"
          class="input"
          style="width: 240px"
          placeholder="搜索世界书条目名称/关键词..."
        />
        <form class="row" style="flex: 1; min-width: 260px" @submit.prevent="testWorldbookTrigger">
          <input v-model="previewText" class="input" style="flex: 1" placeholder="输入测试对话文本，检验触发的世界书条目..." />
          <button type="submit" class="btn btn-sm btn-primary">触发测试</button>
        </form>
      </div>
      <div v-if="previewResult" class="card-subtle">
        <div class="row">
          <span class="badge badge-accent">命中 {{ previewResult.matched_uids?.length ?? 0 }} 条</span>
          <span v-if="previewResult.auto_scenario" class="badge badge-info">场景：{{ previewResult.auto_scenario }}</span>
        </div>
        <pre v-if="previewResult.preview" style="margin: 6px 0 0; font-size: 12px; white-space: pre-wrap">{{
          previewResult.preview
        }}</pre>
      </div>

      <div v-if="worldbooks.length" class="stack" style="gap: 12px">
        <article v-for="wb in worldbooks" :key="wb.id" class="card-subtle stack" style="gap: 8px">
          <div class="row-between" style="flex-wrap: wrap; gap: 8px">
            <div class="row">
              <strong>{{ wb.name }}</strong>
              <span class="badge badge-accent">{{ filteredEntries(wb).length }} / {{ wb.entries?.length ?? 0 }} 条</span>
            </div>
            <div class="row" style="flex-wrap: wrap">
              <button type="button" class="btn btn-sm" @click="selectAllBookEntries(wb)">
                {{ (selectedUids[wb.id]?.length || 0) > 0 ? `已选 ${selectedUids[wb.id]?.length}` : "全选" }}
              </button>
              <button
                v-if="(selectedUids[wb.id]?.length || 0) > 0"
                type="button"
                class="btn btn-sm"
                :disabled="batchToggleBusy"
                @click="batchToggleEntries(wb.id, true)"
              >
                批量启用
              </button>
              <button
                v-if="(selectedUids[wb.id]?.length || 0) > 0"
                type="button"
                class="btn btn-sm btn-danger"
                :disabled="batchToggleBusy"
                @click="batchToggleEntries(wb.id, false)"
              >
                批量停用
              </button>
              <button class="btn btn-sm btn-primary" @click="openEntryEditor(wb.id)">+ 新增条目</button>
            </div>
          </div>
          <div v-if="filteredEntries(wb).length" class="grid-2" style="gap: 8px; max-height: 320px; overflow-y: auto">
            <div
              v-for="ent in filteredEntries(wb)"
              :key="ent.uid"
              style="padding: 9px 11px; border-radius: 8px; background: var(--ds-surface); border: 1px solid var(--ds-border)"
            >
              <div class="row-between">
                <label class="row" style="gap: 6px; cursor: pointer; min-width: 0">
                  <input
                    type="checkbox"
                    :checked="(selectedUids[wb.id] || []).includes(ent.uid)"
                    style="width: 14px; height: 14px; accent-color: var(--ds-accent)"
                    @change="toggleEntrySelect(wb.id, ent.uid)"
                  />
                  <strong style="font-size: 12.5px">{{ ent.name || ent.uid }}</strong>
                </label>
                <div class="row">
                  <button class="btn btn-sm btn-ghost" style="padding: 2px 6px" @click="mutateEntry(wb.id, ent.uid, 'toggle')">
                    {{ ent.enabled !== false ? "已启用" : "已停用" }}
                  </button>
                  <button class="btn btn-sm btn-ghost" style="padding: 2px 6px" @click="openEntryEditor(wb.id, ent)">编辑</button>
                  <button class="btn btn-sm btn-ghost" style="padding: 2px 6px; color: var(--ds-danger)" @click="mutateEntry(wb.id, ent.uid, 'delete')">删</button>
                </div>
              </div>
              <div class="row" style="margin-top: 4px; gap: 4px">
                <span v-for="k in (ent.keys || []).slice(0, 4)" :key="k" class="badge">{{ k }}</span>
              </div>
              <p v-if="ent.content" class="muted" style="margin: 4px 0 0; font-size: 11.5px">
                {{ ent.content.slice(0, 100) }}{{ ent.content.length > 100 ? "..." : "" }}
              </p>
            </div>
          </div>
        </article>
      </div>
    </section>

    <!-- Character Cards CRUD + SillyTavern Import/Export -->
    <section class="card stack">
      <div class="row-between">
        <div>
          <h3 class="card-title">角色卡档案库（{{ cards.length }}）</h3>
          <p class="card-desc">完整 CRUD 与 SillyTavern V1 / V2 JSON 导入导出。</p>
        </div>
        <button class="btn btn-sm btn-primary" @click="openCardModal()">+ 新建 / 导入角色卡</button>
      </div>
      <div v-if="cards.length" class="grid-3">
        <article v-for="c in cards" :key="c.id" class="card-subtle stack" style="gap: 8px">
          <div class="row-between">
            <div class="row">
              <span class="avatar-sm">{{ (c.name || "?").slice(0, 1) }}</span>
              <div>
                <strong>{{ c.name }}</strong>
                <div v-if="c.persona_id" class="mono muted" style="font-size: 11px">{{ c.persona_id }}</div>
              </div>
            </div>
            <div class="row">
              <button class="btn btn-sm btn-ghost" @click="openCardModal(c)">编辑</button>
              <button class="btn btn-sm btn-ghost" @click="exportCardJson(c.id)">导出</button>
              <button class="btn btn-sm btn-ghost" style="color: var(--ds-danger)" @click="deleteCard(c.id)">删</button>
            </div>
          </div>
          <p v-if="c.description" class="muted" style="margin: 0; font-size: 12px">{{ c.description.slice(0, 96) }}</p>
        </article>
      </div>
    </section>

    <!-- Map/Weather + Scene/Keepsakes + Postcard Gallery -->
    <div class="grid-2" style="align-items: start">
      <section class="card stack">
        <h3 class="card-title">地图、天气与小屋装潢</h3>
        <div class="grid-2">
          <label class="field">
            <span class="field-label">地图模式</span>
            <select v-model="mapForm.mode" class="select">
              <option value="virtual">虚拟世界（Azgaar）</option>
              <option value="real">现实地理（经纬度）</option>
            </select>
          </label>
          <label v-if="mapForm.mode === 'virtual'" class="field">
            <span class="field-label">Azgaar 种子 Seed</span>
            <input v-model="mapForm.seed" class="input" />
          </label>
          <label v-else class="field">
            <span class="field-label">城市名</span>
            <input v-model="mapForm.name" class="input" placeholder="如 上海" />
          </label>
        </div>
        <div v-if="mapForm.mode === 'real'" class="grid-2">
          <input v-model.number="mapForm.latitude" type="number" step="any" class="input" placeholder="纬度" />
          <input v-model.number="mapForm.longitude" type="number" step="any" class="input" placeholder="经度" />
        </div>
        <div class="row">
          <button class="btn btn-primary btn-sm" @click="saveMapConfig">保存地图设置</button>
          <label class="btn btn-sm">
            上传 .map 文件
            <input type="file" accept=".map,.json,.txt" style="display: none" @change="uploadAzgaarMap" />
          </label>
        </div>

        <div class="row" style="padding-top: 10px; border-top: 1px solid var(--ds-border)">
          <select v-model="weatherForm.mode" class="select" style="width: 130px">
            <option value="simulated">模拟气候</option>
            <option value="open_meteo">Open-Meteo 实时</option>
          </select>
          <select v-model="weatherForm.climate" class="select" style="width: 130px">
            <option value="temperate">温带</option>
            <option value="coastal">海滨</option>
            <option value="alpine">山地</option>
            <option value="tropical">热带</option>
          </select>
          <button class="btn btn-sm" @click="refreshWeather">刷新天气</button>
        </div>

        <div class="row" style="padding-top: 10px; border-top: 1px solid var(--ds-border)">
          <select v-model="cabinStyle" class="select" style="flex: 1">
            <option value="cottage">森系木屋（cottage）</option>
            <option value="studio">静谧书房（studio）</option>
            <option value="loft">暖光阁楼（loft）</option>
            <option value="seaside">海滨窗房（seaside）</option>
          </select>
          <button class="btn btn-sm" @click="updateCabinStyle">应用小屋风格</button>
        </div>

        <div class="stack" style="gap: 8px; padding-top: 10px; border-top: 1px solid var(--ds-border)">
          <span class="field-label">小屋纪念品（{{ scene?.keepsakes?.length ?? 0 }}）</span>
          <div v-if="scene?.keepsakes?.length" class="row">
            <span
              v-for="(ks, kIdx) in scene.keepsakes"
              :key="kIdx"
              class="badge badge-terracotta"
              style="cursor: pointer"
              title="点击移除"
              @click="deleteKeepsake(ks.title, kIdx)"
            >
              {{ ks.title }} ×
            </span>
          </div>
          <div class="row">
            <input v-model="keepsakeForm.title" class="input" style="flex: 1" placeholder="新纪念品名称" />
            <input v-model="keepsakeForm.note" class="input" style="flex: 1" placeholder="来历备注" />
            <button class="btn btn-sm btn-primary" @click="addKeepsake">添加</button>
          </div>
        </div>
      </section>

      <!-- Postcard Gallery + Live World Stream -->
      <section class="card stack">
        <div class="row-between">
          <h3 class="card-title">明信片画廊（{{ postcards.length }}）</h3>
          <button class="btn btn-sm btn-primary" @click="generatePostcard">
            <AppIcon name="image" :size="13" /> 渲染并收藏明信片
          </button>
        </div>

        <div v-if="postcards.length" class="polaroid-grid">
          <article v-for="(pc, idx) in postcards" :key="pc.postcard_id || idx" class="polaroid-card stack" style="gap: 8px">
            <img
              v-if="postcardSrc(pc)"
              :src="postcardSrc(pc)"
              alt="明信片"
              class="polaroid-photo"
              @click="
                lightbox.src = postcardSrc(pc);
                lightbox.title = pc.title || '世界明信片';
                lightbox.open = true;
              "
            />
            <div class="row-between" style="gap: 4px">
              <strong style="font-size: 12.5px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap">
                {{ pc.title || pc.shot || "旅行明信片" }}
              </strong>
              <button
                v-if="pc.postcard_id"
                class="btn btn-sm btn-ghost"
                style="padding: 2px 5px; color: var(--ds-danger)"
                title="删除明信片"
                @click="deletePostcard(pc.postcard_id)"
              >
                <AppIcon name="trash" :size="12" />
              </button>
            </div>
            <p v-if="pc.caption" class="muted" style="margin: 0; font-size: 11.5px; line-height: 1.45">{{ pc.caption }}</p>
          </article>
        </div>
        <div v-else class="empty-state">尚未收藏明信片，点击上方按钮生成第一张。</div>

        <div v-if="streamEvents.length" style="padding-top: 8px; border-top: 1px solid var(--ds-border)">
          <div class="field-label" style="margin-bottom: 6px">实时世界事件流（seq={{ streamSeq }}）</div>
          <div class="muted mono" style="font-size: 11px; max-height: 96px; overflow-y: auto">
            <div v-for="(ev, idx) in streamEvents.slice(-6)" :key="idx">
              #{{ ev.seq }} [{{ ev.topic || ev.type }}] {{ JSON.stringify(ev.payload || {}).slice(0, 90) }}
            </div>
          </div>
        </div>
      </section>
    </div>

    <!-- Entry Modal -->
    <BaseModal :open="entryModalOpen" title="编辑世界书条目" @close="entryModalOpen = false">
      <div class="grid-2">
        <label class="field">
          <span class="field-label">条目名称</span>
          <input v-model="entryForm.name" class="input" required />
        </label>
        <label class="field">
          <span class="field-label">触发关键词（逗号分隔）</span>
          <input v-model="entryForm.keys" class="input" />
        </label>
      </div>
      <label class="field">
        <span class="field-label">设定正文</span>
        <textarea v-model="entryForm.content" class="textarea" style="min-height: 120px" />
      </label>
      <div class="row" style="gap: 16px">
        <label class="field" style="width: 110px">
          <span class="field-label">优先级</span>
          <input v-model.number="entryForm.priority" type="number" step="1" class="input" />
        </label>
        <label class="checkbox-row"><input v-model="entryForm.constant" type="checkbox" /> <span>常驻注入</span></label>
        <label class="checkbox-row"><input v-model="entryForm.enabled" type="checkbox" /> <span>启用条目</span></label>
      </div>
      <template #footer>
        <button class="btn" @click="entryModalOpen = false">取消</button>
        <button class="btn btn-primary" @click="saveWorldEntry">保存条目</button>
      </template>
    </BaseModal>

    <!-- Character Card Modal -->
    <BaseModal :open="cardModalOpen" title="角色卡编辑 / SillyTavern JSON 导入" @close="cardModalOpen = false">
      <div class="grid-2">
        <label class="field"><span class="field-label">角色名称</span><input v-model="cardForm.name" class="input" /></label>
        <label class="field"><span class="field-label">绑定 Persona ID</span><input v-model="cardForm.persona_id" class="input" /></label>
      </div>
      <label class="field"><span class="field-label">角色简介</span><textarea v-model="cardForm.description" class="textarea" /></label>
      <label class="field"><span class="field-label">性格与标签</span><input v-model="cardForm.tags" class="input" placeholder="标签（逗号分隔）" /></label>
      <label class="field">
        <span class="field-label">或直接粘贴 SillyTavern V1/V2 JSON 导入（非空时优先导入）</span>
        <textarea v-model="cardImportJson" class="textarea mono" placeholder='{"spec":"chara_card_v2","data":{...}}' />
      </label>
      <template #footer>
        <button class="btn" @click="cardModalOpen = false">取消</button>
        <button class="btn btn-primary" @click="saveCard">保存 / 导入</button>
      </template>
    </BaseModal>

    <ImageLightbox :open="lightbox.open" :src="lightbox.src" :title="lightbox.title" @close="lightbox.open = false" />
  </div>
</template>
