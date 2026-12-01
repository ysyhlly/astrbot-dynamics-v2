<script setup lang="ts">
import { onMounted, onUnmounted } from "vue";
import AppIcon from "@/components/AppIcon.vue";

const props = defineProps<{
  open: boolean;
  src: string;
  title?: string;
  caption?: string;
}>();

const emit = defineEmits<{ close: [] }>();

function onKeydown(e: KeyboardEvent) {
  if (props.open && e.key === "Escape") emit("close");
}

onMounted(() => window.addEventListener("keydown", onKeydown));
onUnmounted(() => window.removeEventListener("keydown", onKeydown));
</script>

<template>
  <Teleport to="body">
    <div v-if="open" class="overlay-backdrop" role="dialog" aria-modal="true" @click.self="emit('close')">
      <div class="lightbox-panel">
        <div class="row-between" style="width: 100%">
          <div>
            <strong style="color: #ffffff; font-size: 15px">{{ title || "图片预览" }}</strong>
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
