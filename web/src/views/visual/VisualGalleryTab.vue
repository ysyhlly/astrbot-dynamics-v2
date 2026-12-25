<script setup lang="ts">
import { onMounted, onUnmounted, reactive, ref } from "vue";
import { apiGet, apiPost, resolveClampedPageOffset } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import { logAudit } from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import BaseDrawer from "@/components/BaseDrawer.vue";
import BaseModal from "@/components/BaseModal.vue";
import ImageLightbox from "@/components/ImageLightbox.vue";
import GalleryGroupField from "./GalleryGroupField.vue";
import { galleryScope } from "./galleryScope";

export interface StickerItem {
  sticker_id: string;
  category?: string;
  description?: string;
  overlay_text?: string;
  tags?: string[];
  scenes?: string[];
  emotions?: string[];
  character?: string;
  scope_mode?: string;
  origin_scope?: string;
  is_favorite?: boolean;
  use_count?: number;
  score?: number;
  width?: number;
  height?: number;
  file_size?: number;
}

interface UploadQueueItem {
  localId: string;
  fileName: string;
  previewUrl: string;
  image_base64: string;
  description: string;
  uploadError?: string;
}

interface DuplicateCluster {
  keeper_id: string;
  members: StickerItem[];
}

const props = defineProps<{
  apiPrefix: string;
  categories: string[];
}>();

const emit = defineEmits<{ changed: [] }>();

const PAGE_SIZE = 24;
const loading = ref(false);
const searchQuery = ref("");
const appliedQuery = ref("");
let loadSequence = 0;
const activeCategory = ref("");
const favoriteOnly = ref(false);
const pageOffset = ref(0);
const totalStickers = ref(0);
const stickers = ref<StickerItem[]>([]);
const previewCache = reactive<Record<string, string>>({});
const previewLoading = reactive<Record<string, boolean>>({});

// Selection & batch actions
const selectedIds = ref<string[]>([]);
const batchCategory = ref("");
const batchAddTags = ref("");

// Lightbox
const lightbox = reactive({ open: false, src: "", title: "", caption: "" });

// Inline Metadata Edit Drawer
const editDrawerOpen = ref(false);
const editSaving = ref(false);
const editingPending = ref(false);
const editForm = reactive({
  sticker_id: "",
  description: "",
  overlay_text: "",
  category: "general",
  tags: "",
  scenes: "",
  emotions: "",
  character: "",
  scope_mode: "public",
  origin_scope: "",
  is_favorite: false,
});

// Duplicate Clusters Modal
const dupModalOpen = ref(false);
const dupLoading = ref(false);
const dupClusters = ref<DuplicateCluster[]>([]);
const reindexing = ref(false);

// Multi-File & Clipboard Paste Upload Queue Modal (capped at 20 items)
const MAX_BATCH_UPLOAD = 20;
const uploadModalOpen = ref(false);
const uploadDragging = ref(false);
const uploadBusy = ref(false);
const uploadQueue = ref<UploadQueueItem[]>([]);
const uploadForm = reactive({
  category: "general",
  tags: "",
  character: "",
  scope_mode: "public",
  origin_scope: "",
});
let queueSeq = 1;

function formatBytes(bytes?: number): string {
  if (!bytes || bytes <= 0) return "—";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function parseList(raw: string): string[] {
  return raw.split(/[,，]+/).map((s) => s.trim()).filter(Boolean);
}

function readFileAsDataUrl(file: File): Promise<{ dataUrl: string; base64: string }> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const dataUrl = String(reader.result || "");
      const idx = dataUrl.indexOf(",");
      resolve({ dataUrl, base64: idx >= 0 ? dataUrl.slice(idx + 1) : dataUrl });
    };
    reader.onerror = () => reject(reader.error || new Error("读取图片失败"));
    reader.readAsDataURL(file);
  });
}

async function enqueueFiles(files: FileList | File[] | null | undefined) {
  if (!files || !files.length) return;
  const list = Array.from(files).filter((f) => f.type.startsWith("image/"));
  if (!list.length) {
    pushToast("仅支持添加图片文件", "error");
    return;
  }
  const slotsLeft = MAX_BATCH_UPLOAD - uploadQueue.value.length;
  if (slotsLeft <= 0) {
    pushToast(`单次批量上传最多支持 ${MAX_BATCH_UPLOAD} 张图片`, "error");
    return;
  }
  const picked = list.slice(0, slotsLeft);
  if (list.length > slotsLeft) {
    pushToast(`超出单次上限，已截取前 ${slotsLeft} 张加入队列`, "info");
  }
  for (const file of picked) {
    const { dataUrl, base64 } = await readFileAsDataUrl(file);
    const stem = file.name.replace(/\.[^.]+$/, "");
    uploadQueue.value.push({
      localId: `q-${queueSeq++}`,
      fileName: file.name,
      previewUrl: dataUrl,
      image_base64: base64,
      description: stem && stem !== "image" ? stem : "",
    });
  }
}

function removeQueueItem(localId: string) {
  uploadQueue.value = uploadQueue.value.filter((q) => q.localId !== localId);
}

function onWindowPaste(e: ClipboardEvent) {
  const items = e.clipboardData?.items;
  if (!items) return;
  const imageFiles: File[] = [];
  for (const it of Array.from(items)) {
    if (it.type.startsWith("image/")) {
      const f = it.getAsFile();
      if (f) imageFiles.push(f);
    }
  }
  if (imageFiles.length) {
    e.preventDefault();
    uploadModalOpen.value = true;
    void enqueueFiles(imageFiles).then(() => {
      pushToast(`已从剪贴板粘贴 ${imageFiles.length} 张图片到上传队列`, "success");
    });
  }
}

const MAX_PREVIEW_CACHE = 96;
const previewCacheOrder: string[] = [];

function setPreviewCache(id: string, dataUrl: string) {
  if (!(id in previewCache)) {
    previewCacheOrder.push(id);
    while (previewCacheOrder.length > MAX_PREVIEW_CACHE) {
      const oldest = previewCacheOrder.shift();
      if (oldest) delete previewCache[oldest];
    }
  }
  previewCache[id] = dataUrl;
}

async function hydratePreviews(ids: string[]) {
  const queue = ids.filter((id) => id && !previewCache[id] && !previewLoading[id]);
  if (!queue.length) return;
  let cursor = 0;
  const workers = Array.from({ length: Math.min(4, queue.length) }, async () => {
    while (cursor < queue.length) {
      const id = queue[cursor++];
      previewLoading[id] = true;
      try {
        const res = await apiGet<{ mime_type?: string; data_base64?: string }>(
          `${props.apiPrefix}/stickers/preview`,
          { sticker_id: id },
        );
        if (res?.data_base64) {
          setPreviewCache(id, `data:${res.mime_type || "image/png"};base64,${res.data_base64}`);
        }
      } catch {
        // ignore missing previews
      } finally {
        previewLoading[id] = false;
      }
    }
  });
  await Promise.all(workers);
}

async function loadStickers(resetPage = false, offset = pageOffset.value, allowClampRetry = true) {
  if (resetPage) {
    offset = 0;
    appliedQuery.value = searchQuery.value.trim();
  }
  const sequence = ++loadSequence;
  loading.value = true;
  try {
    const params = {
      category: activeCategory.value || undefined,
      favorite: favoriteOnly.value || undefined,
      limit: PAGE_SIZE,
      offset,
    };
    type Page = { items?: StickerItem[]; total?: number; count?: number };
    const res = appliedQuery.value
      ? await apiPost<Page>(`${props.apiPrefix}/stickers/search`, { ...params, query: appliedQuery.value })
      : await apiGet<Page>(`${props.apiPrefix}/stickers`, params);
    if (sequence !== loadSequence) return;
    const items = res?.items ?? [];
    const total = res?.total ?? res?.count ?? items.length;
    const clamped = resolveClampedPageOffset(params.offset, items.length, total, PAGE_SIZE);
    if (clamped.shouldReload && allowClampRetry) {
      await loadStickers(false, clamped.nextOffset, false);
      return;
    }
    pageOffset.value = clamped.nextOffset;
    stickers.value = items;
    totalStickers.value = total;
    void hydratePreviews(stickers.value.map((s) => s.sticker_id));
  } catch (err) {
    if (sequence !== loadSequence) return;
    if (resetPage) {
      stickers.value = [];
      totalStickers.value = 0;
      pageOffset.value = 0;
    }
    pushToast(`加载表情库失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    if (sequence === loadSequence) loading.value = false;
  }
}

function toggleSelect(id: string) {
  if (selectedIds.value.includes(id)) {
    selectedIds.value = selectedIds.value.filter((x) => x !== id);
  } else {
    selectedIds.value = [...selectedIds.value, id];
  }
}

function openLightbox(stk: StickerItem) {
  const src = previewCache[stk.sticker_id];
  if (!src) return;
  lightbox.src = src;
  lightbox.title = stk.description || stk.overlay_text || stk.sticker_id;
  lightbox.caption = [
    stk.category,
    stk.width && stk.height ? `${stk.width}×${stk.height}` : "",
    (stk.tags || []).join(" / "),
  ]
    .filter(Boolean)
    .join(" · ");
  lightbox.open = true;
}

function openEditDrawer(stk: StickerItem) {
  editForm.sticker_id = stk.sticker_id;
  editForm.description = stk.description || "";
  editForm.overlay_text = stk.overlay_text || "";
  editForm.category = stk.category || "general";
  editForm.tags = (stk.tags || []).join(", ");
  editForm.scenes = (stk.scenes || []).join(", ");
  editForm.emotions = (stk.emotions || []).join(", ");
  editForm.character = stk.character || "";
  editForm.scope_mode = stk.scope_mode || "public";
  editingPending.value = editForm.scope_mode === "pending";
  editForm.origin_scope = ["group", "pending"].includes(editForm.scope_mode) ? stk.origin_scope || "" : "";
  editForm.is_favorite = Boolean(stk.is_favorite);
  editDrawerOpen.value = true;
}

async function saveEditDrawer() {
  editSaving.value = true;
  try {
    await apiPost(`${props.apiPrefix}/stickers/update`, {
      sticker_id: editForm.sticker_id,
      description: editForm.description.trim(),
      overlay_text: editForm.overlay_text.trim(),
      category: editForm.category,
      tags: parseList(editForm.tags),
      scenes: parseList(editForm.scenes),
      emotions: parseList(editForm.emotions),
      character: editForm.character.trim(),
      ...galleryScope(editForm),
      is_favorite: editForm.is_favorite,
    });
    editDrawerOpen.value = false;
    pushToast("表情元数据已更新", "success");
    await loadStickers();
    emit("changed");
  } catch (err) {
    pushToast(`更新失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    editSaving.value = false;
  }
}

async function toggleFavorite(stk: StickerItem) {
  const next = !stk.is_favorite;
  try {
    await apiPost(`${props.apiPrefix}/stickers/update`, {
      sticker_id: stk.sticker_id,
      is_favorite: next,
    });
    stk.is_favorite = next;
    if (favoriteOnly.value || appliedQuery.value) await loadStickers();
  } catch (err) {
    pushToast(`收藏操作失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function deleteSticker(stickerId: string) {
  const ok = await confirmAction({
    title: "删除表情包",
    target: stickerId,
    message: "确定从表情库中永久删除这张表情包吗？",
    confirmLabel: "确认删除",
    danger: true,
  });
  if (!ok) return;
  try {
    await apiPost(`${props.apiPrefix}/stickers/delete`, { sticker_id: stickerId });
    void logAudit("visual", "delete_sticker", { sticker_id: stickerId });
    selectedIds.value = selectedIds.value.filter((x) => x !== stickerId);
    pushToast("已删除表情包", "success");
    await loadStickers();
    emit("changed");
  } catch (err) {
    pushToast(`删除失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

const batchBusy = ref(false);

async function runBatch(action: "delete" | "update") {
  if (!selectedIds.value.length || batchBusy.value) return;
  if (action === "delete") {
    const ok = await confirmAction({
      title: "批量删除表情包",
      target: `已选 ${selectedIds.value.length} 张表情`,
      message: `确定永久批量删除这 ${selectedIds.value.length} 张表情包吗？`,
      warning: "批量删除不可恢复，请核对已勾选的表情条目。",
      confirmLabel: `确认删除 ${selectedIds.value.length} 张`,
      danger: true,
      highDanger: selectedIds.value.length >= 2,
    });
    if (!ok) return;
  }
  batchBusy.value = true;
  try {
    const body: Record<string, unknown> = {
      sticker_ids: selectedIds.value,
      action,
    };
    if (action === "update") {
      if (batchCategory.value) body.category = batchCategory.value;
      const addTags = parseList(batchAddTags.value);
      if (addTags.length) body.add_tags = addTags;
    }
    const res = await apiPost<{ affected?: number }>(`${props.apiPrefix}/stickers/batch`, body);
    void logAudit("visual", `batch_${action}_stickers`, { count: selectedIds.value.length });
    pushToast(
      action === "delete"
        ? `已批量删除 ${res?.affected ?? selectedIds.value.length} 张表情`
        : `已批量更新 ${res?.affected ?? selectedIds.value.length} 张表情`,
      "success",
    );
    selectedIds.value = [];
    batchCategory.value = "";
    batchAddTags.value = "";
    await loadStickers();
    emit("changed");
  } catch (err) {
    pushToast(`批量操作失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    batchBusy.value = false;
  }
}

async function openDuplicatesModal() {
  dupModalOpen.value = true;
  dupLoading.value = true;
  try {
    const res = await apiGet<{ clusters?: DuplicateCluster[] }>(
      `${props.apiPrefix}/stickers/duplicates`,
    );
    dupClusters.value = res?.clusters ?? [];
    const allIds = dupClusters.value.flatMap((c) => c.members.map((m) => m.sticker_id));
    void hydratePreviews(allIds);
  } catch (err) {
    pushToast(`扫描重复簇失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    dupLoading.value = false;
  }
}

async function mergeCluster(cluster: DuplicateCluster) {
  const removeIds = cluster.members
    .map((m) => m.sticker_id)
    .filter((id) => id !== cluster.keeper_id);
  if (!removeIds.length) return;
  const ok = await confirmAction({
    title: "合并视觉重复表情簇",
    target: `保留 ${cluster.keeper_id.slice(0, 12)} · 清理 ${removeIds.length} 张重复图`,
    message: `确定保留所选主图并将另外 ${removeIds.length} 张重复表情的标签合并后删除其文件吗？`,
    warning: "被合并的重复图片文件将被永久清理。",
    confirmLabel: "确认合并清理",
    danger: true,
    highDanger: removeIds.length >= 2,
  });
  if (!ok) return;
  try {
    await apiPost(`${props.apiPrefix}/stickers/duplicates/merge`, {
      keeper_id: cluster.keeper_id,
      remove_ids: removeIds,
      merge_tags: true,
      remove_file: true,
    });
    void logAudit("visual", "merge_duplicates", { keeper_id: cluster.keeper_id, removed: removeIds.length });
    pushToast(`已合并重复簇，保留 ${cluster.keeper_id}`, "success");
    await openDuplicatesModal();
    await loadStickers();
    emit("changed");
  } catch (err) {
    pushToast(`合并失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function reindexEmbeddings() {
  reindexing.value = true;
  try {
    const res = await apiPost<{ indexed?: number; targeted?: number }>(
      `${props.apiPrefix}/stickers/reindex`,
      { force: false, limit: 200 },
    );
    pushToast(`向量索引完成：成功 ${res?.indexed ?? 0} / ${res?.targeted ?? 0}`, "success");
    emit("changed");
  } catch (err) {
    pushToast(`重建索引失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    reindexing.value = false;
  }
}

async function submitBatchUpload() {
  if (uploadBusy.value) return;
  if (!uploadQueue.value.length) {
    pushToast("请先拖拽、选择或 Ctrl+V 粘贴图片到上传队列", "error");
    return;
  }
  uploadBusy.value = true;
  try {
    const sent = uploadQueue.value.slice();
    const res = await apiPost<{
      created_count?: number;
      duplicate_count?: number;
      items?: { index: number; ok: boolean; error?: string }[];
    }>(`${props.apiPrefix}/stickers/batch_upload`, {
      category: uploadForm.category,
      tags: parseList(uploadForm.tags),
      character: uploadForm.character.trim(),
      ...galleryScope(uploadForm),
      items: sent.map((q) => ({
        image_base64: q.image_base64,
        description: q.description.trim() || q.fileName,
      })),
    });
    void logAudit("visual", "batch_upload_stickers", { count: sent.length });
    const completed = new Set<string>();
    sent.forEach((item, index) => {
      const receipt = res?.items?.find((r) => r.index === index);
      if (receipt?.ok === true) completed.add(item.localId);
      else item.uploadError = receipt?.error || "未收到有效回执，请重试";
    });
    const failed = sent.length - completed.size;
    pushToast(
      `批量上传完成：新增 ${res?.created_count ?? 0} 张` +
        (res?.duplicate_count ? `，跳过重复 ${res.duplicate_count} 张` : "") +
        (failed ? `，${failed} 张未确认，请检查后重试` : ""),
      failed ? "error" : "success",
    );
    uploadQueue.value = uploadQueue.value.filter((item) => !completed.has(item.localId));
    if (!uploadQueue.value.length) {
      uploadForm.tags = "";
      uploadForm.origin_scope = "";
      uploadModalOpen.value = false;
    }
    if (completed.size) {
      await loadStickers(true);
      emit("changed");
    }
  } catch (err) {
    pushToast(`批量上传失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    uploadBusy.value = false;
  }
}

onMounted(() => {
  window.addEventListener("paste", onWindowPaste);
  void loadStickers(true);
});

onUnmounted(() => {
  window.removeEventListener("paste", onWindowPaste);
});
</script>

<template>
  <div class="stack">
    <section class="card stack">
      <!-- Top Search & Tools -->
      <div class="row-between">
        <form class="row" style="flex: 1" @submit.prevent="loadStickers(true)">
          <input
            v-model="searchQuery"
            type="text"
            class="input"
            style="flex: 1; max-width: 380px"
            placeholder="按标签、情绪或画面描述混合搜索..."
          />
          <button type="submit" class="btn btn-primary">
            <AppIcon name="search" :size="14" /> 检索
          </button>
          <button
            v-if="searchQuery || appliedQuery"
            type="button"
            class="btn"
            @click="
              searchQuery = '';
              loadStickers(true);
            "
          >
            清空
          </button>
        </form>

        <div class="row">
          <button class="btn btn-sm btn-primary" @click="uploadModalOpen = true">
            <AppIcon name="upload" :size="13" /> 批量上传 / Ctrl+V
            <span v-if="uploadQueue.length" class="badge" style="background: rgba(255,255,255,0.22); color: #fff">
              {{ uploadQueue.length }}
            </span>
          </button>
          <button class="btn btn-sm" @click="openDuplicatesModal">
            <AppIcon name="layers" :size="13" /> 重复对比合并
          </button>
          <button class="btn btn-sm" :disabled="reindexing" @click="reindexEmbeddings">
            <AppIcon name="sparkles" :size="13" /> {{ reindexing ? "索引中..." : "重建向量索引" }}
          </button>
        </div>
      </div>

      <!-- Category & Pagination -->
      <div class="row-between">
        <div class="chip-bar">
          <button
            class="chip"
            :class="{ active: activeCategory === '' && !favoriteOnly }"
            @click="
              activeCategory = '';
              favoriteOnly = false;
              loadStickers(true);
            "
          >
            全部
          </button>
          <button
            class="chip"
            :class="{ active: favoriteOnly }"
            @click="
              favoriteOnly = !favoriteOnly;
              loadStickers(true);
            "
          >
            <AppIcon name="star" :size="12" /> 仅收藏
          </button>
          <button
            v-for="cat in categories"
            :key="cat"
            class="chip"
            :class="{ active: activeCategory === cat }"
            @click="
              activeCategory = activeCategory === cat ? '' : cat;
              loadStickers(true);
            "
          >
            {{ cat }}
          </button>
        </div>

        <div class="row">
          <button
            class="btn btn-sm"
            :disabled="loading || pageOffset === 0"
            @click="loadStickers(false, Math.max(0, pageOffset - PAGE_SIZE))"
          >
            上一页
          </button>
          <span class="muted mono" style="font-size: 12px">
            <template v-if="stickers.length > 0">
              {{ pageOffset + 1 }}–{{ Math.min(pageOffset + stickers.length, totalStickers || stickers.length) }} /
              {{ totalStickers || stickers.length }}
            </template>
            <template v-else>0 / {{ totalStickers || 0 }}</template>
          </span>
          <button
            class="btn btn-sm"
            :disabled="loading || pageOffset + PAGE_SIZE >= totalStickers"
            @click="loadStickers(false, pageOffset + PAGE_SIZE)"
          >
            下一页
          </button>
        </div>
      </div>

      <!-- Batch Action Bar -->
      <div v-if="selectedIds.length" class="alert alert-info row-between">
        <div class="row">
          <strong>已选 {{ selectedIds.length }} 张表情</strong>
          <select v-model="batchCategory" class="select" style="width: 130px; padding: 5px 8px">
            <option value="">不改分类</option>
            <option v-for="cat in categories" :key="cat" :value="cat">{{ cat }}</option>
          </select>
          <input
            v-model="batchAddTags"
            class="input"
            style="width: 160px; padding: 5px 8px"
            placeholder="追加标签（逗号）"
          />
          <button class="btn btn-sm btn-primary" :disabled="batchBusy" @click="runBatch('update')">
            {{ batchBusy ? "处理中..." : "批量应用" }}
          </button>
          <button class="btn btn-sm btn-danger" :disabled="batchBusy" @click="runBatch('delete')">
            {{ batchBusy ? "处理中..." : "批量删除" }}
          </button>
        </div>
        <button class="btn btn-sm btn-ghost" @click="selectedIds = []">取消选择</button>
      </div>

      <!-- Borderless Curated Gallery Grid -->
      <div v-if="loading && !stickers.length" class="sticker-grid">
        <div v-for="n in 8" :key="n" class="skeleton" style="height: 220px" />
      </div>
      <div v-else-if="stickers.length" class="sticker-grid">
        <article v-for="stk in stickers" :key="stk.sticker_id" class="curated-card">
          <div class="curated-thumb-wrap">
            <div class="select-checkbox-overlay">
              <input
                type="checkbox"
                :checked="selectedIds.includes(stk.sticker_id)"
                @change="toggleSelect(stk.sticker_id)"
              />
            </div>

            <img
              v-if="previewCache[stk.sticker_id]"
              :src="previewCache[stk.sticker_id]"
              :alt="stk.description || stk.sticker_id"
              class="sticker-thumb-img"
              style="cursor: zoom-in; max-height: 100%; max-width: 100%"
              loading="lazy"
              @click="openLightbox(stk)"
            />
            <div v-else-if="previewLoading[stk.sticker_id]" class="skeleton" style="width: 96px; height: 96px" />
            <AppIcon v-else name="image" :size="28" style="opacity: 0.4" />

            <!-- Frosted hover action bar -->
            <div class="curated-overlay">
              <span style="font-size: 11.5px; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap">
                {{ stk.description || stk.overlay_text || stk.sticker_id.slice(0, 10) }}
              </span>
              <div class="row" style="gap: 4px; flex: none">
                <button class="icon-circle-btn" title="编辑元数据" @click="openEditDrawer(stk)">
                  <AppIcon name="sliders" :size="12" />
                </button>
                <button
                  class="icon-circle-btn"
                  :title="stk.is_favorite ? '取消收藏' : '收藏'"
                  :style="{ color: stk.is_favorite ? 'var(--ds-warning)' : undefined }"
                  @click="toggleFavorite(stk)"
                >
                  <AppIcon name="star" :size="12" />
                </button>
                <button
                  class="icon-circle-btn"
                  title="删除"
                  style="color: var(--ds-danger)"
                  @click="deleteSticker(stk.sticker_id)"
                >
                  <AppIcon name="trash" :size="12" />
                </button>
              </div>
            </div>
          </div>

          <div style="padding: 8px 10px; display: flex; align-items: center; justify-content: space-between; gap: 6px">
            <div class="row" style="gap: 4px; min-width: 0; overflow: hidden">
              <span v-if="stk.category" class="badge badge-info" style="font-size: 10px">{{ stk.category }}</span>
              <span v-for="t in (stk.tags || []).slice(0, 1)" :key="t" class="badge" style="font-size: 10px">{{ t }}</span>
            </div>
            <span v-if="stk.score != null" class="badge badge-accent mono" style="font-size: 10px">{{ stk.score.toFixed(2) }}</span>
            <span v-else class="muted mono" style="font-size: 10.5px">×{{ stk.use_count ?? 0 }}</span>
          </div>
        </article>
      </div>
      <div v-else class="empty-state">
        <AppIcon name="image" :size="24" />
        <span>暂未找到匹配的表情包。</span>
      </div>
    </section>

    <!-- Multi-File Drag-and-Drop & Clipboard Paste Upload Modal -->
    <BaseModal
      :open="uploadModalOpen"
      title="多图拖拽 & 剪贴板粘贴（Ctrl+V）上传队列"
      :subtitle="`支持一次拖入或按 Ctrl+V 粘贴最多 ${MAX_BATCH_UPLOAD} 张表情，统一分配分类与标签后批量入库`"
      width="780px"
      @close="uploadModalOpen = false"
    >
      <label
        class="dropzone"
        :class="{ dragging: uploadDragging }"
        @dragover.prevent="uploadDragging = true"
        @dragleave.prevent="uploadDragging = false"
        @drop.prevent="
          uploadDragging = false;
          enqueueFiles($event.dataTransfer?.files);
        "
      >
        <input
          type="file"
          accept="image/*"
          multiple
          style="display: none"
          @change="
            enqueueFiles(($event.target as HTMLInputElement).files);
            ($event.target as HTMLInputElement).value = '';
          "
        />
        <div class="stack" style="align-items: center; gap: 6px">
          <AppIcon name="upload" :size="24" style="color: var(--ds-accent)" />
          <strong style="font-size: 13.5px">拖拽多张图片到此处、点击选择，或直接按 Ctrl+V 粘贴截图</strong>
        </div>
      </label>

      <div v-if="uploadQueue.length" class="grid-4" style="gap: 10px">
        <article v-for="item in uploadQueue" :key="item.localId" class="card-subtle stack" style="gap: 6px; padding: 8px">
          <div style="position: relative; text-align: center">
            <img
              :src="item.previewUrl"
              :alt="item.fileName"
              style="width: 100%; height: 96px; object-fit: contain; border-radius: 6px; background: var(--ds-surface)"
            />
            <button
              type="button"
              class="icon-circle-btn"
              style="position: absolute; top: 4px; right: 4px; color: var(--ds-danger)"
              title="移出队列"
              @click="removeQueueItem(item.localId)"
            >
              <AppIcon name="trash" :size="12" />
            </button>
          </div>
          <input v-model="item.description" class="input" style="padding: 5px 8px; font-size: 12px" placeholder="画面描述（可选）" />
          <span v-if="item.uploadError" style="color: var(--ds-danger); overflow-wrap: anywhere">{{ item.uploadError }}</span>
        </article>
      </div>

      <div class="grid-4" style="gap: 8px">
        <select v-model="uploadForm.category" class="select">
          <option v-for="cat in categories" :key="cat" :value="cat">{{ cat }}</option>
        </select>
        <input v-model="uploadForm.tags" class="input" placeholder="统一标签（逗号分隔）" />
        <input v-model="uploadForm.character" class="input" placeholder="关联角色（可选）" />
        <select v-model="uploadForm.scope_mode" class="select">
          <option value="public">公共</option>
          <option value="group">群聊限定</option>
          <option value="reference">角色参考</option>
        </select>
      </div>
      <GalleryGroupField v-if="uploadForm.scope_mode === 'group'" v-model="uploadForm.origin_scope" />

      <template #footer>
        <button v-if="uploadQueue.length" type="button" class="btn btn-sm" @click="uploadQueue = []">清空队列</button>
        <button type="button" class="btn" @click="uploadModalOpen = false">关闭</button>
        <button type="button" class="btn btn-primary" :disabled="uploadBusy || !uploadQueue.length" @click="submitBatchUpload">
          <AppIcon name="upload" :size="14" />
          <span>{{ uploadBusy ? "上传中..." : `批量上传入库 (${uploadQueue.length})` }}</span>
        </button>
      </template>
    </BaseModal>

    <!-- Full-size Lightbox -->
    <ImageLightbox
      :open="lightbox.open"
      :src="lightbox.src"
      :title="lightbox.title"
      :caption="lightbox.caption"
      @close="lightbox.open = false"
    />

    <!-- Metadata Edit Drawer -->
    <BaseDrawer
      :open="editDrawerOpen"
      title="编辑表情元数据"
      :subtitle="editForm.sticker_id"
      @close="editDrawerOpen = false"
    >
      <div class="stack">
        <div v-if="previewCache[editForm.sticker_id]" style="text-align: center">
          <img
            :src="previewCache[editForm.sticker_id]"
            alt="缩略图"
            style="max-height: 150px; border-radius: 10px; object-fit: contain"
          />
        </div>
        <label class="field">
          <span class="field-label">画面描述</span>
          <input v-model="editForm.description" class="input" />
        </label>
        <label class="field">
          <span class="field-label">配文 / 气泡文字</span>
          <input v-model="editForm.overlay_text" class="input" />
        </label>
        <div class="grid-2">
          <label class="field">
            <span class="field-label">分类</span>
            <select v-model="editForm.category" class="select">
              <option v-for="cat in categories" :key="cat" :value="cat">{{ cat }}</option>
            </select>
          </label>
          <label class="field">
            <span class="field-label">可见范围</span>
            <select v-model="editForm.scope_mode" class="select">
              <option v-if="editingPending" value="pending">待审核</option>
              <option value="public">公共</option>
              <option value="group">群聊限定</option>
              <option value="reference">角色参考</option>
            </select>
          </label>
        </div>
        <GalleryGroupField v-if="editForm.scope_mode === 'group'" v-model="editForm.origin_scope" />
        <label class="field">
          <span class="field-label">标签（逗号分隔）</span>
          <input v-model="editForm.tags" class="input" />
        </label>
        <div class="grid-2">
          <label class="field">
            <span class="field-label">适用场景</span>
            <input v-model="editForm.scenes" class="input" placeholder="如 日常, 吐槽" />
          </label>
          <label class="field">
            <span class="field-label">情绪标签</span>
            <input v-model="editForm.emotions" class="input" placeholder="如 开心, 震惊" />
          </label>
        </div>
        <label class="field">
          <span class="field-label">关联角色</span>
          <input v-model="editForm.character" class="input" />
        </label>
        <label class="switch-row">
          <span style="font-size: 13px; font-weight: 600">加入收藏夹</span>
          <span class="switch-control">
            <input v-model="editForm.is_favorite" type="checkbox" />
            <span class="switch-track"><span class="switch-thumb" /></span>
          </span>
        </label>
      </div>
      <template #footer>
        <button class="btn" @click="editDrawerOpen = false">取消</button>
        <button class="btn btn-primary" :disabled="editSaving" @click="saveEditDrawer">
          {{ editSaving ? "保存中..." : "保存更改" }}
        </button>
      </template>
    </BaseDrawer>

    <!-- Side-by-Side Duplicate Cluster Visual Comparison Modal -->
    <BaseModal
      :open="dupModalOpen"
      title="视觉重复表情并排对比与合并"
      subtitle="对比缩略图、分辨率、文件体积与使用次数，点选要保留的主图后一键合并清理"
      width="860px"
      @close="dupModalOpen = false"
    >
      <div v-if="dupLoading" class="stack">
        <div v-for="n in 3" :key="n" class="skeleton" style="height: 140px" />
      </div>
      <div v-else-if="dupClusters.length" class="stack" style="gap: 14px">
        <article v-for="(cl, idx) in dupClusters" :key="cl.keeper_id || idx" class="card-subtle stack" style="gap: 10px">
          <div class="row-between">
            <div class="row">
              <strong>重复簇 #{{ idx + 1 }}（{{ cl.members.length }} 张相似图）</strong>
              <span class="badge badge-accent mono">保留：{{ cl.keeper_id.slice(0, 12) }}</span>
            </div>
            <button class="btn btn-sm btn-primary" @click="mergeCluster(cl)">保留所选主图并合并</button>
          </div>
          <div class="grid-3" style="gap: 10px">
            <label
              v-for="m in cl.members"
              :key="m.sticker_id"
              class="stack"
              style="gap: 6px; padding: 10px; border-radius: 10px; background: var(--ds-surface); border: 2px solid var(--ds-border); cursor: pointer"
              :style="{
                borderColor: m.sticker_id === cl.keeper_id ? 'var(--ds-accent)' : undefined,
                background: m.sticker_id === cl.keeper_id ? 'var(--ds-accent-soft)' : undefined,
              }"
            >
              <div class="row-between">
                <span class="row" style="gap: 5px; font-size: 12px; font-weight: 650">
                  <input
                    type="radio"
                    :name="`dup-keeper-${idx}`"
                    :checked="m.sticker_id === cl.keeper_id"
                    style="accent-color: var(--ds-accent)"
                    @change="cl.keeper_id = m.sticker_id"
                  />
                  <span>{{ m.sticker_id === cl.keeper_id ? "保留主图" : "将被合并" }}</span>
                </span>
                <span class="badge mono">×{{ m.use_count ?? 0 }}</span>
              </div>
              <div style="text-align: center; padding: 4px 0">
                <img
                  v-if="previewCache[m.sticker_id]"
                  :src="previewCache[m.sticker_id]"
                  :alt="m.description || m.sticker_id"
                  style="max-width: 100%; max-height: 110px; object-fit: contain; border-radius: 6px; cursor: zoom-in"
                  @click.prevent="openLightbox(m)"
                />
                <div v-else class="skeleton" style="height: 88px" />
              </div>
              <div style="font-size: 12px; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap">
                {{ m.description || m.overlay_text || m.sticker_id }}
              </div>
              <div class="row" style="gap: 5px; flex-wrap: wrap">
                <span v-if="m.width && m.height" class="badge mono" style="font-size: 10.5px">
                  {{ m.width }}×{{ m.height }}
                </span>
                <span v-if="m.file_size" class="badge mono" style="font-size: 10.5px">
                  {{ formatBytes(m.file_size) }}
                </span>
                <span v-if="m.category" class="badge badge-info" style="font-size: 10.5px">{{ m.category }}</span>
              </div>
            </label>
          </div>
        </article>
      </div>
      <div v-else class="empty-state">
        <AppIcon name="check-circle" :size="24" />
        <span>太棒了！当前表情库未发现视觉重复簇。</span>
      </div>
    </BaseModal>
  </div>
</template>
