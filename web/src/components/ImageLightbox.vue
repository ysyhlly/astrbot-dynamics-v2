<script setup lang="ts">
import { nextTick, onUnmounted, ref, watch } from "vue";
import AppIcon from "@/components/AppIcon.vue";
import { createOverlayId, popOverlay, pushOverlay } from "@/composables/useOverlay";

const props = defineProps<{
  open: boolean;
  src: string;
  title?: string;
  caption?: string;
}>();

const emit = defineEmits<{ close: [] }>();
const overlayId = createOverlayId("lightbox");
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
      class="overlay-backdrop"
      role="dialog"
      aria-modal="true"
      :aria-labelledby="titleId"
      @click.self="emit('close')"
    >
      <div ref="panelRef" class="lightbox-panel" tabindex="-1">
        <div class="row-between" style="width: 100%">
          <div>
            <strong :id="titleId" style="color: #ffffff; font-size: 15px">{{ title || "图片预览" }}</strong>
            <div v-if="caption" style="color: rgba(255, 255, 255, 0.78); font-size: 12px">{{ caption }}</div>
          </div>
          <button type="button" class="btn btn-sm" @click="emit('close')">
            <AppIcon name="x-circle" :size="15" /> 关闭
          </button>
        </div>
        <img v-if="src" :src="src" :alt="title || '预览图'" class="lightbox-img" />
        <div v-if="$slots.actions" class="row" style="justify-content: center">
          <slot name="actions" />
        </div>
      </div>
    </div>
  </Teleport>
</template>
