<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from "vue";
import AppIcon from "@/components/AppIcon.vue";
import { createOverlayId, popOverlay, pushOverlay } from "@/composables/useOverlay";

export interface PaletteCommand {
  id: string;
  label: string;
  category: string;
  hint?: string;
  icon?: string;
  keywords?: string;
  run: () => void;
}

const props = defineProps<{
  open: boolean;
  commands: PaletteCommand[];
}>();

const emit = defineEmits<{ close: [] }>();
const overlayId = createOverlayId("palette");
const listboxId = `${overlayId}-list`;

const query = ref("");
const activeIdx = ref(0);
const inputRef = ref<HTMLInputElement | null>(null);

const filtered = computed(() => {
  const q = query.value.trim().toLowerCase();
  if (!q) return props.commands;
  return props.commands.filter((c) => {
    const hay = `${c.label} ${c.category} ${c.hint || ""} ${c.keywords || ""}`.toLowerCase();
    return hay.includes(q);
  });
});

watch(
  () => props.open,
  async (val) => {
    if (val) {
      pushOverlay(overlayId, () => emit("close"));
      query.value = "";
      activeIdx.value = 0;
      await nextTick();
      inputRef.value?.focus();
    } else {
      popOverlay(overlayId);
    }
  },
  { immediate: true },
);

watch(filtered, () => {
  activeIdx.value = 0;
});

watch(activeIdx, async (idx) => {
  if (!props.open) return;
  await nextTick();
  document.getElementById(`${overlayId}-opt-${idx}`)?.scrollIntoView({ block: "nearest" });
});

function execute(cmd: PaletteCommand | undefined) {
  if (!cmd) return;
  emit("close");
  cmd.run();
}

function onKeydown(e: KeyboardEvent) {
  if (!props.open) return;
  if (e.isComposing || e.keyCode === 229) return;
  if (e.key === "ArrowDown") {
    e.preventDefault();
    if (filtered.value.length) activeIdx.value = (activeIdx.value + 1) % filtered.value.length;
  } else if (e.key === "ArrowUp") {
    e.preventDefault();
    if (filtered.value.length) {
      activeIdx.value = (activeIdx.value - 1 + filtered.value.length) % filtered.value.length;
    }
  } else if (e.key === "Enter") {
    e.preventDefault();
    execute(filtered.value[activeIdx.value]);
  }
}

onMounted(() => window.addEventListener("keydown", onKeydown));
onUnmounted(() => {
  window.removeEventListener("keydown", onKeydown);
  popOverlay(overlayId);
});
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open"
      class="overlay-backdrop palette-backdrop"
      role="dialog"
      aria-modal="true"
      aria-label="快捷命令面板"
      @click.self="emit('close')"
    >
      <div class="palette-panel">
        <div class="palette-search">
          <AppIcon name="search" :size="16" style="color: var(--ds-muted); flex: none" />
          <input
            ref="inputRef"
            v-model="query"
            type="text"
            class="palette-input"
            role="combobox"
            aria-expanded="true"
            :aria-controls="listboxId"
            :aria-activedescendant="filtered[activeIdx] ? `${overlayId}-opt-${activeIdx}` : undefined"
            placeholder="搜索模块、快捷操作、主题切换或审计日志..."
          />
          <kbd class="kbd-hint">ESC</kbd>
        </div>

        <div :id="listboxId" class="palette-list" role="listbox" aria-label="快捷命令列表">
          <button
            v-for="(cmd, idx) in filtered"
            :id="`${overlayId}-opt-${idx}`"
            :key="cmd.id"
            type="button"
            role="option"
            :aria-selected="idx === activeIdx"
            class="palette-item"
            :class="{ active: idx === activeIdx }"
            @mouseenter="activeIdx = idx"
            @click="execute(cmd)"
          >
            <AppIcon :name="cmd.icon || 'command'" :size="15" style="flex: none; color: var(--ds-accent)" />
            <div style="flex: 1; min-width: 0; text-align: left">
              <div style="font-weight: 600; font-size: 13.5px">{{ cmd.label }}</div>
              <div v-if="cmd.hint" class="muted" style="font-size: 11.5px">{{ cmd.hint }}</div>
            </div>
            <span class="badge">{{ cmd.category }}</span>
          </button>

          <div v-if="!filtered.length" class="empty-state" style="padding: 28px 16px">
            <span>没有匹配的快捷命令或页面。</span>
          </div>
        </div>

        <div class="palette-footer">
          <span class="muted" style="font-size: 11.5px">↑↓ 选择 · Enter 跳转 · Esc 关闭</span>
          <span class="muted mono" style="font-size: 11px">{{ filtered.length }} 项</span>
        </div>
      </div>
    </div>
  </Teleport>
</template>
