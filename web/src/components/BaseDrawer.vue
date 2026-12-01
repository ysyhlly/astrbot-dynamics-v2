<script setup lang="ts">
import { onMounted, onUnmounted } from "vue";
import AppIcon from "@/components/AppIcon.vue";

const props = defineProps<{
  open: boolean;
  title: string;
  subtitle?: string;
  width?: string;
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
    <div v-if="open" class="overlay-backdrop overlay-drawer" role="dialog" aria-modal="true" @click.self="emit('close')">
      <aside class="drawer-panel" :style="{ maxWidth: width || '520px' }">
        <header class="modal-header">
          <div style="min-width: 0">
            <h3 class="card-title" style="font-size: 16.5px">{{ title }}</h3>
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
