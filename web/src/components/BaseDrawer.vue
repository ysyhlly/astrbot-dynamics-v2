<script setup lang="ts">
import { nextTick, onUnmounted, ref, watch } from "vue";
import AppIcon from "@/components/AppIcon.vue";
import { switchingMode } from "@/api/client";
import { createOverlayId, popOverlay, pushOverlay } from "@/composables/useOverlay";

const props = defineProps<{
  open: boolean;
  title: string;
  subtitle?: string;
  width?: string;
}>();

const emit = defineEmits<{ close: [] }>();
const overlayId = createOverlayId("drawer");
const titleId = `${overlayId}-title`;
const panelRef = ref<HTMLElement | null>(null);

watch(
  () => props.open,
  async (val) => {
    if (val) {
      pushOverlay(overlayId, () => emit("close"));
      await nextTick();
      panelRef.value?.focus();
    } else {
      popOverlay(overlayId);
    }
  },
  { immediate: true },
);

onUnmounted(() => popOverlay(overlayId));
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open"
      class="overlay-backdrop overlay-drawer"
      :inert="switchingMode || undefined"
      role="dialog"
      aria-modal="true"
      :aria-labelledby="titleId"
      @click.self="emit('close')"
    >
      <aside ref="panelRef" class="drawer-panel" tabindex="-1" :style="{ maxWidth: width || '520px' }">
        <header class="modal-header">
          <div style="min-width: 0">
            <h3 :id="titleId" class="card-title" style="font-size: 16.5px">{{ title }}</h3>
            <p v-if="subtitle" class="card-desc">{{ subtitle }}</p>
          </div>
          <button type="button" class="btn btn-sm btn-ghost" aria-label="关闭" @click="emit('close')">
            <AppIcon name="x-circle" :size="18" />
          </button>
        </header>
        <div class="modal-body">
          <slot />
        </div>
        <footer v-if="$slots.footer" class="modal-footer">
          <slot name="footer" />
        </footer>
      </aside>
    </div>
  </Teleport>
</template>
