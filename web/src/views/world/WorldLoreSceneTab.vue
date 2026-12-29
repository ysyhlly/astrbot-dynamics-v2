<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from "vue";
import { apiGet, apiPost, unwrapWorld } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import { downloadTextFile, logAudit } from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import BaseModal from "@/components/BaseModal.vue";
import ImageLightbox from "@/components/ImageLightbox.vue";
import type { WorldMapData, WorldPlaceItem, WorldSceneData } from "@/views/WorldView.vue";

interface WorldEntry {
  uid: string;
  name?: string;
  keys?: string[];
  secondary_keys?: string[];
  content?: string;
  scenarios?: string[];
  behavior?: string;
  enabled?: boolean;
  priority?: number;
  constant?: boolean;
  case_sensitive?: boolean;
  match_whole_word?: boolean;
  selective?: boolean;
  [key: string]: unknown;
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
  first_mes?: string;
  mes_example?: string;
  system_prompt?: string;
  post_history_instructions?: string;
  linked_book_id?: string;
  tags?: string[];
  [key: string]: unknown;
}

interface SnapshotItem {
  postcard_id?: string;
  business_id?: string;
  delivery_status?: string;
  snapshot_id?: string;
  title?: string;
  caption?: string;
  shot?: string;
  prompt?: string;
  renderer?: string;
  mime?: string;
  file_path?: string;
  data_url?: string;
  data_base64?: string;
  created_at?: number | string;
}

const props = defineProps<{
  apiPrefix: string;
  personaId: string;
  scene?: WorldSceneData;
  mapDoc?: WorldMapData;
  snapshotAvailable?: boolean;
}>();

const emit = defineEmits<{ changed: [] }>();

const worldbooks = ref<WorldBookItem[]>([]);
const cards = ref<CharacterCardItem[]>([]);
const snapshots = ref<SnapshotItem[]>([]);
const liveMap = ref<WorldMapData | null>(null);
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

// Real City Anchor & Nearby POI Pool forms
const mapForm = reactive({
  city: "",
  latitude: "",
  longitude: "",
  timezone: "Asia/Shanghai",
});
const savedCity = ref("");
const savedLat = ref("");
const savedLon = ref("");
const mapBusy = ref(false);
const poiRefreshBusy = ref(false);
const placeForm = reactive({
  name: "",
  kind: "cafe",
  latitude: "",
  longitude: "",
});
const placeBusy = ref(false);

const weatherForm = reactive({ mode: "simulated", climate: "temperate" });
const snapshotHint = ref("");
const snapshotBusy = ref(false);

const effectiveMap = computed<WorldMapData>(() => liveMap.value || props.mapDoc || {});

const geoProviderBadge = computed(() => {
  const provider = (effectiveMap.value.poi_cache_meta?.provider || "").toLowerCase();
  if (provider === "amap") return { label: "高德", cls: "badge-accent" };
  if (provider === "osm") return { label: "OSM", cls: "badge-info" };
  if (provider === "manual") return { label: "手动", cls: "" };
  return { label: provider ? provider : "手动 / 自动", cls: "" };
});

const trafficSummary = computed(() => {
  const hint = effectiveMap.value.traffic_hint;
  if (!hint) return "";
  if (typeof hint === "string") return hint.trim();
  return (hint.summary || "").trim();
});

const mapPlaces = computed<WorldPlaceItem[]>(() =>
  Array.isArray(effectiveMap.value.places) ? effectiveMap.value.places : [],
);

const PLACE_KIND_LABELS: Record<string, string> = {
  home: "住处",
  cafe: "咖啡馆",
  bookstore: "书店",
  park: "公园",
  restaurant: "餐厅",
  convenience: "便利店",
  commercial: "商圈",
  landmark: "常去地点",
};

function syncMapForm(doc?: WorldMapData | null) {
  if (!doc) return;
  const placeLabel = (doc.home_label && doc.home_label !== "家里" ? doc.home_label : "") || doc.name || doc.city || "";
  mapForm.city = placeLabel;
  const centerLon = Array.isArray(doc.center) && doc.center.length >= 2 ? doc.center[0] : doc.longitude;
  const centerLat = Array.isArray(doc.center) && doc.center.length >= 2 ? doc.center[1] : doc.latitude;
  mapForm.latitude = centerLat != null && Number.isFinite(Number(centerLat)) ? String(centerLat) : "";
  mapForm.longitude = centerLon != null && Number.isFinite(Number(centerLon)) ? String(centerLon) : "";
  mapForm.timezone = doc.timezone || "Asia/Shanghai";
  savedCity.value = mapForm.city.trim();
  savedLat.value = mapForm.latitude.trim();
  savedLon.value = mapForm.longitude.trim();
}

function formatPoiSource(src?: string): string {
  const s = (src || "").toLowerCase();
  if (s === "amap") return "高德";
  if (s === "osm") return "OSM";
  if (s === "manual") return "手动";
  return s || "地点";
}

function formatDistance(meters?: number): string {
  if (meters == null || !Number.isFinite(Number(meters)) || Number(meters) <= 0) return "";
  const m = Number(meters);
  return m >= 1000 ? `${(m / 1000).toFixed(1)} km` : `${Math.round(m)} m`;
}

async function loadAll() {
  const failed: string[] = [];
  const safe = <T,>(label: string, p: Promise<unknown>, fallback: T) =>
    p.catch((err) => {
      failed.push(`${label}(${err instanceof Error ? err.message : String(err)})`);
      return fallback;
    });
  const [wbRes, cardRes, pcRes, mapRes, weatherRes, streamRes] = await Promise.all([
    safe("世界书", apiGet(`${props.apiPrefix}/worldbooks`), { items: [] }),
    safe("角色卡", apiGet(`${props.apiPrefix}/cards`), { items: [] }),
    safe("随手拍", apiGet(`${props.apiPrefix}/postcards`, { persona_id: props.personaId, limit: 12 }), { items: [] }),
    safe("现实地理", apiGet(`${props.apiPrefix}/map`, { persona_id: props.personaId }), null),
    safe("天气配置", apiGet(`${props.apiPrefix}/weather`, { persona_id: props.personaId }), null),
    safe("事件流", apiGet(`${props.apiPrefix}/stream`, { persona_id: props.personaId, since_seq: 0 }), { seq: 0, events: [] }),
  ]);
  worldbooks.value = unwrapWorld<{ items?: WorldBookItem[] }>(wbRes).items ?? [];
  cards.value = unwrapWorld<{ items?: CharacterCardItem[] }>(cardRes).items ?? [];
  snapshots.value = unwrapWorld<{ items?: SnapshotItem[] }>(pcRes).items ?? [];
  if (mapRes) {
    liveMap.value = unwrapWorld<WorldMapData>(mapRes);
    syncMapForm(liveMap.value);
  } else {
    syncMapForm(props.mapDoc);
  }
  if (weatherRes) {
    const weatherData = unwrapWorld<{
      mode?: string;
      climate?: string;
      settings?: { mode?: string; climate?: string };
      weather?: { mode?: string; climate?: string };
    }>(weatherRes);
    const hydratedMode = weatherData.settings?.mode ?? weatherData.weather?.mode ?? weatherData.mode;
    const hydratedClimate = weatherData.settings?.climate ?? weatherData.weather?.climate ?? weatherData.climate;
    if (hydratedMode) weatherForm.mode = hydratedMode;
    if (hydratedClimate) weatherForm.climate = hydratedClimate;
  }
  const streamData = unwrapWorld<{ seq?: number; events?: Array<Record<string, unknown>> }>(streamRes);
  streamSeq.value = streamData.seq ?? 0;
  streamEvents.value = streamData.events ?? [];
  if (failed.length) {
    pushToast(`部分世界设定数据加载失败：${failed[0]}${failed.length > 1 ? ` 等 ${failed.length} 项` : ""}`, "error");
  }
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

const editingEntryOriginal = ref<WorldEntry | null>(null);

function openEntryEditor(bookId: string, ent?: WorldEntry) {
  editingEntryOriginal.value = ent ? (JSON.parse(JSON.stringify(ent)) as WorldEntry) : null;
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
    const mergedEntry: Record<string, unknown> = {
      ...(editingEntryOriginal.value ?? {}),
      uid: entryForm.uid || undefined,
      name: entryForm.name.trim(),
      keys: entryForm.keys.split(/[,，]+/).map((s) => s.trim()).filter(Boolean),
      content: entryForm.content.trim(),
      priority: entryForm.priority,
      constant: entryForm.constant,
      enabled: entryForm.enabled,
    };
    await apiPost(`${props.apiPrefix}/worldbooks/entry`, {
      book_id: entryBookId.value,
      action: "upsert",
      entry: mergedEntry,
    });
    editingEntryOriginal.value = null;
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

const editingCardOriginal = ref<CharacterCardItem | null>(null);

function openCardModal(card?: CharacterCardItem) {
  editingCardOriginal.value = card ? (JSON.parse(JSON.stringify(card)) as CharacterCardItem) : null;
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
      const mergedCard: Record<string, unknown> = {
        ...(editingCardOriginal.value ?? {}),
        id: cardForm.id || undefined,
        name: cardForm.name.trim(),
        persona_id: cardForm.persona_id.trim(),
        description: cardForm.description.trim(),
        personality: cardForm.personality.trim(),
        tags: cardForm.tags.split(/[,，]+/).map((s) => s.trim()).filter(Boolean),
      };
      await apiPost(`${props.apiPrefix}/cards`, {
        card: mergedCard,
      });
      pushToast("已保存角色卡", "success");
    }
    editingCardOriginal.value = null;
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
    const safeId = cardId.replace(/[^a-zA-Z0-9_-]/g, "_") || "card";
    downloadTextFile(`character-card-${safeId}.json`, text, "application/json;charset=utf-8");
    pushToast("已下载 SillyTavern V2 角色卡 JSON 备份", "success");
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

async function saveRealGeoAnchor() {
  const nextCity = mapForm.city.trim();
  const nextLat = mapForm.latitude.trim();
  const nextLon = mapForm.longitude.trim();
  if (!nextCity && (!nextLat || !nextLon)) {
    pushToast("请填写城市/街区名或提供经纬度坐标", "error");
    return;
  }
  mapBusy.value = true;
  try {
    const payload: Record<string, unknown> = {
      persona_id: props.personaId,
      action: "configure_real",
      mode: "real",
      city: nextCity,
      name: nextCity,
      timezone: mapForm.timezone.trim() || "Asia/Shanghai",
      geocode: true,
    };
    const placeChangedWithUneditedCoords =
      Boolean(nextCity) &&
      nextCity !== savedCity.value &&
      nextLat === savedLat.value &&
      nextLon === savedLon.value;
    if (!placeChangedWithUneditedCoords) {
      if (nextLat !== "" && Number.isFinite(Number(nextLat))) {
        payload.latitude = Number(nextLat);
      }
      if (nextLon !== "" && Number.isFinite(Number(nextLon))) {
        payload.longitude = Number(nextLon);
      }
    }
    const res = await apiPost(`${props.apiPrefix}/map`, payload);
    liveMap.value = unwrapWorld<WorldMapData>(res);
    syncMapForm(liveMap.value);
    void logAudit("world", "configure_real_geo", { city: nextCity });
    pushToast("现实城市锚点已保存并同步周边地点", "success");
    emit("changed");
  } catch (err) {
    pushToast(`保存现实锚点失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    mapBusy.value = false;
  }
}

async function refreshNearbyPois() {
  poiRefreshBusy.value = true;
  try {
    const res = await apiPost(`${props.apiPrefix}/map`, {
      persona_id: props.personaId,
      action: "refresh_pois",
      force: true,
      include_traffic: true,
    });
    liveMap.value = unwrapWorld<WorldMapData>(res);
    syncMapForm(liveMap.value);
    pushToast("已刷新周边真实地点池", "success");
    emit("changed");
  } catch (err) {
    pushToast(`刷新周边地点池失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    poiRefreshBusy.value = false;
  }
}

async function addCustomPlace() {
  if (!placeForm.name.trim()) {
    pushToast("请填写常去地点名称", "error");
    return;
  }
  placeBusy.value = true;
  try {
    const fallbackLon = Array.isArray(effectiveMap.value.center) ? effectiveMap.value.center[0] : (effectiveMap.value.longitude ?? 0);
    const fallbackLat = Array.isArray(effectiveMap.value.center) ? effectiveMap.value.center[1] : (effectiveMap.value.latitude ?? 0);
    const x = placeForm.longitude.trim() !== "" && Number.isFinite(Number(placeForm.longitude))
      ? Number(placeForm.longitude)
      : Number(fallbackLon || 0);
    const y = placeForm.latitude.trim() !== "" && Number.isFinite(Number(placeForm.latitude))
      ? Number(placeForm.latitude)
      : Number(fallbackLat || 0);
    const res = await apiPost(`${props.apiPrefix}/map`, {
      persona_id: props.personaId,
      action: "upsert_place",
      name: placeForm.name.trim(),
      kind: placeForm.kind || "landmark",
      x,
      y,
    });
    liveMap.value = unwrapWorld<WorldMapData>(res);
    placeForm.name = "";
    placeForm.latitude = "";
    placeForm.longitude = "";
    pushToast("已添加自定义常去地点", "success");
    emit("changed");
  } catch (err) {
    pushToast(`添加地点失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    placeBusy.value = false;
  }
}

async function deleteCustomPlace(place: WorldPlaceItem) {
  if (!place.id || place.id === "home") return;
  const ok = await confirmAction({
    title: "移除地点",
    target: place.name || place.id,
    message: `确定从地点池中移除「${place.name || place.id}」吗？`,
    confirmLabel: "确认移除",
    danger: true,
  });
  if (!ok) return;
  try {
    const res = await apiPost(`${props.apiPrefix}/map`, {
      persona_id: props.personaId,
      action: "delete_place",
      place_id: place.id,
    });
    liveMap.value = unwrapWorld<WorldMapData>(res);
    pushToast(`已移除地点「${place.name || place.id}」`, "success");
    emit("changed");
  } catch (err) {
    pushToast(`移除地点失败：${err instanceof Error ? err.message : String(err)}`, "error");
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

async function captureSnapshot() {
  if (snapshotBusy.value) return;
  snapshotBusy.value = true;
  try {
    const res = await apiPost(`${props.apiPrefix}/snapshot`, {
      persona_id: props.personaId,
      shot_hint: snapshotHint.value.trim() || undefined,
      save: true,
    });
    const created = unwrapWorld<SnapshotItem>(res);
    snapshotHint.value = "";
    pushToast(
      created.renderer === "text_only"
        ? "已生成纯文字实况随手拍（未启用多模态生图或已优雅降级）"
        : "生活随手拍已生成并收入画廊",
      "success",
    );
    await loadAll();
  } catch (err) {
    pushToast(`生成随手拍失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    snapshotBusy.value = false;
  }
}

async function deleteSnapshot(id?: string) {
  if (!id) return;
  const ok = await confirmAction({
    title: "删除随手拍",
    target: id,
    message: "确定从画廊中永久删除这条生活随手拍记录吗？",
    confirmLabel: "确认删除",
    danger: true,
  });
  if (!ok) return;
  try {
    await apiPost(`${props.apiPrefix}/postcards`, { action: "delete", postcard_id: id });
    void logAudit("world", "delete_snapshot", { postcard_id: id });
    pushToast("已删除随手拍记录", "success");
    await loadAll();
  } catch (err) {
    pushToast(`删除失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

function snapshotImageSrc(pc: SnapshotItem): string {
  if (pc.renderer === "text_only") return "";
  if (pc.data_url && pc.data_url.startsWith("data:image/")) return pc.data_url;
  if (pc.data_url && /^https?:\/\/|^\//.test(pc.data_url)) return pc.data_url;
  if (pc.data_base64 && (!pc.mime || pc.mime.startsWith("image/"))) {
    return `data:${pc.mime || "image/png"};base64,${pc.data_base64}`;
  }
  return "";
}

function rendererBadge(renderer?: string): { label: string; cls: string } {
  if (renderer === "visual_media") return { label: "visual_media", cls: "badge-accent" };
  if (renderer === "text_only") return { label: "text_only", cls: "badge-info" };
  return { label: renderer || "text_only", cls: "" };
}

watch(() => props.mapDoc, (next) => {
  if (!liveMap.value && next) syncMapForm(next);
});
watch(() => props.personaId, loadAll);
onMounted(loadAll);
</script>

<template>
  <div class="stack">
    <!-- Real City Anchor & POI Pool + Weather | Life Snapshot Gallery -->
    <div class="grid-2" style="align-items: start">
      <div class="stack">
        <!-- Real City Anchor & Nearby POI Pool -->
        <section class="card stack">
          <div class="row-between" style="flex-wrap: wrap; gap: 8px">
            <div>
              <h3 class="card-title">现实城市锚点与周边地点池</h3>
              <p class="card-desc">配置角色所在的真实城市或街区，自动缓存周边咖啡馆、书店、公园与路况。</p>
            </div>
            <div class="row" style="gap: 6px; flex-wrap: wrap">
              <span class="badge" :class="geoProviderBadge.cls">数据源：{{ geoProviderBadge.label }}</span>
              <span v-if="effectiveMap.city" class="badge">{{ effectiveMap.city }}</span>
              <span v-if="effectiveMap.district" class="badge">{{ effectiveMap.district }}</span>
            </div>
          </div>

          <div class="grid-2">
            <label class="field">
              <span class="field-label">城市 / 街区 / 地标名</span>
              <input v-model="mapForm.city" class="input" placeholder="如 深圳大学粤海校区 / 上海静安寺" />
            </label>
            <label class="field">
              <span class="field-label">时区</span>
              <input v-model="mapForm.timezone" class="input mono" placeholder="Asia/Shanghai" />
            </label>
          </div>
          <div class="grid-2">
            <label class="field">
              <span class="field-label">纬度（修改地名时自动解析，可留空）</span>
              <input v-model="mapForm.latitude" type="text" inputmode="decimal" class="input mono" placeholder="如 31.223" />
            </label>
            <label class="field">
              <span class="field-label">经度（修改地名时自动解析，可留空）</span>
              <input v-model="mapForm.longitude" type="text" inputmode="decimal" class="input mono" placeholder="如 121.445" />
            </label>
          </div>
          <div class="row" style="flex-wrap: wrap; gap: 8px">
            <button class="btn btn-primary btn-sm" :disabled="mapBusy" @click="saveRealGeoAnchor">
              <AppIcon name="map" :size="13" />
              <span>{{ mapBusy ? "解析并保存中..." : "保存现实锚点" }}</span>
            </button>
            <button class="btn btn-sm" :disabled="poiRefreshBusy" @click="refreshNearbyPois">
              <AppIcon name="refresh" :size="13" />
              <span>{{ poiRefreshBusy ? "刷新中..." : "刷新周边地点池" }}</span>
            </button>
          </div>

          <div v-if="trafficSummary" class="card-subtle row" style="gap: 8px; padding: 8px 12px">
            <span class="badge badge-info">周边路况</span>
            <span style="font-size: 12.5px">{{ trafficSummary }}</span>
          </div>

          <!-- Cached Places & Custom Frequent Places -->
          <div class="stack" style="gap: 8px; padding-top: 10px; border-top: 1px solid var(--ds-border)">
            <div class="row-between">
              <span class="field-label">缓存地点与常去地点池（{{ mapPlaces.length }}）</span>
              <span v-if="effectiveMap.poi_cache_meta?.status" class="muted mono" style="font-size: 11px">
                状态：{{ effectiveMap.poi_cache_meta.status }}
              </span>
            </div>

            <div v-if="mapPlaces.length" class="stack" style="gap: 6px; max-height: 240px; overflow-y: auto">
              <div
                v-for="pl in mapPlaces"
                :key="pl.id"
                class="row-between"
                style="padding: 7px 10px; border-radius: 8px; background: var(--ds-surface-subtle); border: 1px solid var(--ds-border); gap: 8px"
              >
                <div class="stack" style="gap: 2px; min-width: 0; flex: 1">
                  <div class="row" style="gap: 6px; flex-wrap: wrap">
                    <strong style="font-size: 12.5px">{{ pl.name }}</strong>
                    <span class="badge">{{ PLACE_KIND_LABELS[pl.kind || ""] || pl.kind || "地点" }}</span>
                    <span class="badge muted">{{ formatPoiSource(pl.source) }}</span>
                    <span v-if="formatDistance(pl.distance_m)" class="muted mono" style="font-size: 11px">
                      {{ formatDistance(pl.distance_m) }}
                    </span>
                  </div>
                  <div v-if="pl.address" class="muted" style="font-size: 11.5px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap">
                    {{ pl.address }}
                  </div>
                </div>
                <button
                  v-if="pl.id !== 'home'"
                  class="btn btn-sm btn-ghost"
                  style="padding: 2px 6px; color: var(--ds-danger)"
                  title="移除地点"
                  @click="deleteCustomPlace(pl)"
                >
                  <AppIcon name="trash" :size="12" />
                </button>
              </div>
            </div>
            <div v-else class="muted" style="font-size: 12px">暂无缓存地点，可点击「刷新周边地点池」或手动添加常去地点。</div>

            <!-- Add Custom Place -->
            <div class="row" style="flex-wrap: wrap; gap: 6px">
              <input v-model="placeForm.name" class="input" style="flex: 1; min-width: 140px" placeholder="新增常去地点名（如 愚园路书店）" />
              <select v-model="placeForm.kind" class="select" style="width: 110px">
                <option value="cafe">咖啡馆</option>
                <option value="bookstore">书店</option>
                <option value="park">公园</option>
                <option value="restaurant">餐厅</option>
                <option value="commercial">商圈</option>
                <option value="landmark">常去地点</option>
              </select>
              <button class="btn btn-sm btn-primary" :disabled="placeBusy" @click="addCustomPlace">
                {{ placeBusy ? "添加中..." : "+ 添加地点" }}
              </button>
            </div>
          </div>
        </section>

        <!-- Weather Mode Card -->
        <section class="card stack">
          <div>
            <h3 class="card-title">天气模式与气候</h3>
            <p class="card-desc">基于现实城市坐标拉取 Open-Meteo 实时天气，或使用本地模拟气候。</p>
          </div>
          <div class="row" style="flex-wrap: wrap; gap: 8px">
            <select v-model="weatherForm.mode" class="select" style="width: 150px">
              <option value="simulated">模拟气候</option>
              <option value="open_meteo">Open-Meteo 实时</option>
            </select>
            <select v-model="weatherForm.climate" class="select" style="width: 140px">
              <option value="temperate">温带</option>
              <option value="warm">温暖/亚热带</option>
              <option value="cold">寒冷/高纬</option>
              <option value="dry">干燥/大陆</option>
            </select>
            <button class="btn btn-sm btn-primary" @click="refreshWeather">
              <AppIcon name="refresh" :size="13" /> 刷新天气
            </button>
          </div>
        </section>
      </div>

      <!-- Life Snapshot Gallery + Live World Stream -->
      <section class="card stack">
        <div class="row-between" style="flex-wrap: wrap; gap: 8px">
          <div>
            <div class="row" style="gap: 8px">
              <h3 class="card-title">生活随手拍画廊（{{ snapshots.length }}）</h3>
              <span
                v-if="snapshotAvailable !== undefined"
                class="badge"
                :class="snapshotAvailable ? 'badge-accent' : 'badge-info'"
              >
                {{ snapshotAvailable ? "visual_media 可用" : "纯文字降级模式" }}
              </span>
            </div>
            <p class="card-desc">结合当前地点、天气、穿搭与手边物件生成第一人称随手拍。</p>
          </div>
        </div>

        <form class="row" style="flex-wrap: wrap; gap: 8px" @submit.prevent="captureSnapshot">
          <input
            v-model="snapshotHint"
            class="input"
            style="flex: 1; min-width: 180px"
            placeholder="可选拍摄提示，如 窗边雨景 / 手里的热拿铁..."
          />
          <button type="submit" class="btn btn-sm btn-primary" :disabled="snapshotBusy">
            <AppIcon name="image" :size="13" /> {{ snapshotBusy ? "拍摄中..." : "拍一张随手拍" }}
          </button>
        </form>

        <div v-if="snapshots.length" class="polaroid-grid">
          <article
            v-for="(pc, idx) in snapshots"
            :key="pc.postcard_id || pc.snapshot_id || idx"
            class="polaroid-card stack"
            style="gap: 8px"
          >
            <img
              v-if="snapshotImageSrc(pc)"
              :src="snapshotImageSrc(pc)"
              alt="生活随手拍"
              class="polaroid-photo"
              @click="
                lightbox.src = snapshotImageSrc(pc);
                lightbox.title = pc.title || pc.shot || '生活随手拍';
                lightbox.open = true;
              "
            />
            <div v-else class="text-snapshot-box stack" style="gap: 6px">
              <div class="row" style="gap: 6px">
                <AppIcon name="sparkles" :size="14" />
                <span style="font-size: 11.5px; font-weight: 600">文字实况随手拍</span>
              </div>
              <p style="margin: 0; font-size: 12.5px; line-height: 1.55">
                {{ pc.caption || pc.prompt || "此刻的生活片段已记录。" }}
              </p>
            </div>
            <div class="row-between" style="gap: 4px">
              <div class="row" style="gap: 5px; min-width: 0; flex: 1">
                <strong style="font-size: 12.5px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap">
                  {{ pc.title || pc.shot || "生活随手拍" }}
                </strong>
                <span class="badge mono" :class="rendererBadge(pc.renderer).cls">
                  {{ rendererBadge(pc.renderer).label }}
                </span>
              </div>
              <button
                v-if="pc.postcard_id || pc.snapshot_id"
                class="btn btn-sm btn-ghost"
                style="padding: 2px 5px; color: var(--ds-danger)"
                title="删除随手拍"
                @click="deleteSnapshot(pc.postcard_id || pc.snapshot_id)"
              >
                <AppIcon name="trash" :size="12" />
              </button>
            </div>
            <div v-if="pc.delivery_status === 'unconfirmed'" class="stack" style="gap: 4px">
              <span class="badge badge-warn">投递待核对</span>
              <small class="muted">平台回执未确认，请在会话记录中核对。</small>
              <code>{{ pc.business_id || pc.postcard_id }}</code>
            </div>
            <p v-if="snapshotImageSrc(pc) && pc.caption" class="muted" style="margin: 0; font-size: 11.5px; line-height: 1.45">
              {{ pc.caption }}
            </p>
          </article>
        </div>
        <div v-else class="empty-state">尚未拍摄生活随手拍，点击上方按钮拍下第一张。</div>

        <div v-if="streamEvents.length" style="padding-top: 8px; border-top: 1px solid var(--ds-border)">
          <div class="field-label" style="margin-bottom: 6px">实时世界事件流（seq={{ streamSeq }}）</div>
          <div class="muted mono" style="font-size: 11px; max-height: 96px; overflow-y: auto">
            <div v-for="(ev, idx) in streamEvents.slice(-6)" :key="idx">
              #{{ ev.seq }} [{{ ev.topic || ev.type }}] {{ JSON.stringify(ev.data ?? ev.payload ?? {}).slice(0, 90) }}
            </div>
          </div>
        </div>
      </section>
    </div>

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
      <label class="field"><span class="field-label">性格描述</span><textarea v-model="cardForm.personality" class="textarea" rows="2" placeholder="例如：外冷内热、毒舌但重情义..." /></label>
      <label class="field"><span class="field-label">角色标签</span><input v-model="cardForm.tags" class="input" placeholder="标签（逗号分隔）" /></label>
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

<style scoped>
.text-snapshot-box {
  padding: 12px 13px;
  border-radius: 10px;
  background: var(--ds-surface-subtle);
  border: 1px dashed var(--ds-border);
  color: var(--ds-text);
  min-height: 92px;
  justify-content: center;
}
</style>
