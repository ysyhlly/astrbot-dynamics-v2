<script setup lang="ts">
import { onMounted, reactive, ref } from "vue";
import { apiGet, apiPost } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import AppIcon from "@/components/AppIcon.vue";
import { commitSplitPieces, type SplitCommitResponse, type SplitPiece } from "./splitCommit";

const props = defineProps<{
  apiPrefix: string;
  categories: string[];
}>();

const emit = defineEmits<{ saved: [] }>();

const dragging = ref(false);
const splitting = ref(false);
const committing = ref(false);
const pieces = ref<SplitPiece[]>([]);

const form = reactive({
  image_base64: "",
  preview_url: "",
  file_name: "",
  mode: "auto",
  rows: 3,
  cols: 3,
  transparent: true,
  tolerance: 24,
  padding: 4,
  category: "general",
  character: "",
  tags: "",
});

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

async function applyFile(file?: File) {
  if (!file || committing.value || splitting.value) return;
  const { dataUrl, base64 } = await readFileAsDataUrl(file);
  if (committing.value || splitting.value) return;
  form.file_name = file.name;
  form.preview_url = dataUrl;
  form.image_base64 = base64;
  pieces.value = [];
}

function onFileInputChange(ev: Event) {
  const input = ev.target as HTMLInputElement;
  const file = input.files?.[0];
  void applyFile(file);
  // Reset input value so re-selecting the same filename triggers change
  input.value = "";
}

function selectAllPieces(checked: boolean) {
  for (const p of pieces.value) {
    if (!p.committed) p.selected = checked;
  }
}

async function runSplit() {
  if (splitting.value || committing.value) return;
  if (!form.image_base64) {
    pushToast("请先选择或拖拽表情合集大图", "error");
    return;
  }
  splitting.value = true;
  try {
    const res = await apiPost<{ count?: number; items?: SplitPiece[] }>(
      `${props.apiPrefix}/stickers/split`,
      {
        image_base64: form.image_base64,
        mode: form.mode,
        rows: form.mode === "grid" ? form.rows : undefined,
        cols: form.mode === "grid" ? form.cols : undefined,
        transparent: form.transparent,
        tolerance: form.tolerance,
        padding: form.padding,
        save_to_library: false,
        include_preview_base64: true,
      },
    );
    pieces.value = (res?.items ?? []).map((p) => ({
      ...p,
      selected: true,
      description: `切片 #${p.index + 1}`,
    }));
    pushToast(`预览切分完成，共切出 ${pieces.value.length} 张切片，请勾选需要入库的图片`, "success");
  } catch (err) {
    pushToast(`切图失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    splitting.value = false;
  }
}

async function commitSelected() {
  if (committing.value || splitting.value) return;
  if (!pieces.value.some((p) => p.selected && !p.committed)) {
    pushToast("请至少勾选 1 张尚未入库的切片", "error");
    return;
  }
  committing.value = true;
  try {
    const metadata = {
      category: form.category,
      character: form.character.trim(),
      tags: form.tags.split(/[,，]+/).map((s) => s.trim()).filter(Boolean),
    };
    const { saved, failed, duplicates } = await commitSplitPieces(pieces.value, (items) =>
      apiPost<SplitCommitResponse>(`${props.apiPrefix}/stickers/split/commit`, { ...metadata, items }),
    );
    const summary = `新增 ${saved - duplicates} 张` + (duplicates ? `，已存在 ${duplicates} 张` : "");
    pushToast(failed ? `${summary}，${failed} 张未确认，保留勾选可重试` : summary, failed ? "error" : "success");
    if (saved) emit("saved");
  } catch (err) {
    pushToast(`入库失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    committing.value = false;
  }
}

onMounted(async () => {
  try {
    const res = await apiGet<{ config?: Record<string, unknown>; split_transparent_default?: boolean }>(
      `${props.apiPrefix}/config`,
    );
    const cfg = res?.config && typeof res.config === "object" ? res.config : res;
    if (cfg && typeof cfg.split_transparent_default === "boolean") {
      form.transparent = cfg.split_transparent_default;
    }
  } catch {
    // non-fatal: keep backend-aligned default (true)
  }
});
</script>

<template>
  <section class="card stack">
    <div class="card-header" style="margin-bottom: 0">
      <div>
        <h3 class="card-title">交互式智能表情切图工具</h3>
        <p class="card-desc">支持网格/轮廓切分预览、容差与留白调节，以及按切片勾选选择性入库。</p>
      </div>
    </div>

    <form class="stack" @submit.prevent="runSplit">
      <div class="grid-2">
        <label
          class="dropzone"
          :class="{ dragging }"
          @dragover.prevent="dragging = true"
          @dragleave.prevent="dragging = false"
          @drop.prevent="
            dragging = false;
            applyFile($event.dataTransfer?.files?.[0]);
          "
        >
          <input type="file" accept="image/*" style="display: none" :disabled="committing || splitting" @change="onFileInputChange" />
          <img
            v-if="form.preview_url"
            :src="form.preview_url"
            alt="合集大图"
            style="max-height: 180px; max-width: 100%; border-radius: 8px; object-fit: contain"
          />
          <div v-else class="stack" style="align-items: center; gap: 6px">
            <AppIcon name="scissors" :size="28" style="color: var(--ds-accent)" />
            <strong>拖拽表情合集大图到此处，或点击选择</strong>
            <span class="muted" style="font-size: 12px">支持九宫格、贴纸合集、透明底 PNG</span>
          </div>
          <div v-if="form.file_name" class="mono muted" style="font-size: 11px; margin-top: 6px">
            {{ form.file_name }}
          </div>
        </label>

        <div class="stack">
          <label class="field">
            <span class="field-label">切分算法模式</span>
            <select v-model="form.mode" class="select">
              <option value="auto">自动检测（推荐）</option>
              <option value="grid">均匀网格切分</option>
              <option value="contour">自适应轮廓切分</option>
            </select>
          </label>

          <div v-if="form.mode === 'grid'" class="grid-2">
            <label class="field">
              <span class="field-label">行数</span>
              <input v-model.number="form.rows" type="number" step="1" min="1" max="12" class="input" />
            </label>
            <label class="field">
              <span class="field-label">列数</span>
              <input v-model.number="form.cols" type="number" step="1" min="1" max="12" class="input" />
            </label>
          </div>

          <div class="grid-2">
            <label class="field">
              <span class="field-label">背景容差（tolerance）</span>
              <input v-model.number="form.tolerance" type="number" step="1" min="0" max="120" class="input" />
            </label>
            <label class="field">
              <span class="field-label">边缘留白（padding px）</span>
              <input v-model.number="form.padding" type="number" step="1" min="0" max="64" class="input" />
            </label>
          </div>

          <label class="switch-row">
            <span style="font-size: 13px; font-weight: 550">自动去除纯色背景（透明 PNG）</span>
            <span class="switch-control">
              <input v-model="form.transparent" type="checkbox" />
              <span class="switch-track"><span class="switch-thumb" /></span>
            </span>
          </label>
        </div>
      </div>

      <div class="row">
        <button type="submit" class="btn btn-primary" :disabled="splitting || committing">
          <AppIcon name="scissors" :size="14" />
          <span>{{ splitting ? "切分预览中..." : "生成切片预览" }}</span>
        </button>
      </div>
    </form>

    <!-- Selective Save Piece Grid -->
    <template v-if="pieces.length">
      <div class="card-subtle row-between" style="flex-wrap: wrap; gap: 8px">
        <div class="row" style="flex-wrap: wrap; gap: 6px">
          <strong>预览结果（已勾选 {{ pieces.filter((p) => p.selected && !p.committed).length }} / {{ pieces.length }}）</strong>
          <button type="button" class="btn btn-sm" :disabled="committing" @click="selectAllPieces(true)">全选</button>
          <button type="button" class="btn btn-sm" :disabled="committing" @click="selectAllPieces(false)">全不选</button>
          <select v-model="form.category" :disabled="committing" class="select" style="width: 120px; padding: 5px 8px">
            <option v-for="cat in categories" :key="cat" :value="cat">{{ cat }}</option>
          </select>
          <input v-model="form.tags" :disabled="committing" class="input" style="width: 160px; padding: 5px 8px" placeholder="统一标签（逗号）" />
          <input v-model="form.character" :disabled="committing" class="input" style="width: 120px; padding: 5px 8px" placeholder="关联角色" />
        </div>
        <button
          class="btn btn-primary btn-sm"
          :disabled="committing || splitting || !pieces.some((p) => p.selected && !p.committed)"
          @click="commitSelected"
        >
          <AppIcon name="check" :size="13" />
          <span>{{ committing ? "保存中..." : "将选中切片入库" }}</span>
        </button>
      </div>

      <div class="sticker-grid">
        <article
          v-for="p in pieces"
          :key="p.index"
          class="sticker-card"
          :style="p.committed ? 'padding: 10px; gap: 8px; opacity: 0.65' : 'padding: 10px; gap: 8px'"
        >
          <div class="sticker-thumb-box" style="height: 118px">
            <div class="select-checkbox-overlay">
              <input v-model="p.selected" type="checkbox" :disabled="committing || Boolean(p.committed)" />
            </div>
            <img
              v-if="p.preview_base64"
              :src="`data:image/png;base64,${p.preview_base64}`"
              :alt="`切片 ${p.index}`"
              class="sticker-thumb-img"
            />
          </div>
          <input v-model="p.description" class="input" style="padding: 5px 8px; font-size: 12px" :disabled="committing || Boolean(p.committed)" />
          <div class="mono muted" style="font-size: 10.5px; text-align: center">
            #{{ p.index + 1 }} · {{ p.width }}×{{ p.height }}
            <span v-if="p.committed" class="badge badge-accent" style="margin-left: 4px; font-size: 10px">已入库</span>
            <div v-else-if="p.saveError" style="color: var(--ds-danger); overflow-wrap: anywhere">{{ p.saveError }}</div>
          </div>
        </article>
      </div>
    </template>
  </section>
</template>
