<script setup lang="ts">
import { computed, nextTick, onUnmounted, ref, watch } from "vue";
import { confirmState, resolveConfirm } from "@/composables/useConfirm";
import { createOverlayId, popOverlay, pushOverlay } from "@/composables/useOverlay";
import AppIcon from "@/components/AppIcon.vue";
import { switchingMode } from "@/api/client";

const overlayId = createOverlayId("confirm");
const titleId = `${overlayId}-title`;
const panelRef = ref<HTMLElement | null>(null);
const checked = ref(false);
const remaining = ref(0);
let timerId: number | null = null;

function clearTimer() {
  if (timerId !== null) {
    window.clearInterval(timerId);
    timerId = null;
  }
}

watch(
  () => confirmState.open,
  async (isOpen) => {
    clearTimer();
    checked.value = false;
    if (isOpen) {
      pushOverlay(overlayId, () => resolveConfirm(false));
      if (confirmState.highDanger) {
        remaining.value = Math.max(0, confirmState.countdownSeconds);
        if (remaining.value > 0) {
          timerId = window.setInterval(() => {
            remaining.value = Math.max(0, remaining.value - 1);
            if (remaining.value <= 0) clearTimer();
          }, 1000);
        }
      } else {
        remaining.value = 0;
      }
      await nextTick();
      panelRef.value?.focus();
    } else {
      remaining.value = 0;
      popOverlay(overlayId);
    }
  },
  { immediate: true },
);

const canConfirm = computed(() => {
  if (!confirmState.highDanger) return true;
  return remaining.value <= 0 && checked.value;
});

onUnmounted(() => {
  clearTimer();
  popOverlay(overlayId);
});
</script>

<template>
  <Teleport to="body">
    <div
      v-if="confirmState.open"
      class="overlay-backdrop confirm-backdrop"
      :inert="switchingMode || undefined"
      role="alertdialog"
      aria-modal="true"
      :aria-labelledby="titleId"
      @click.self="resolveConfirm(false)"
    >
      <div ref="panelRef" class="modal-panel confirm-panel" tabindex="-1">
        <header class="modal-header">
          <div class="row" style="gap: 10px; min-width: 0">
            <span class="kpi-icon" :class="confirmState.danger ? 'kpi-icon-danger' : 'kpi-icon-warn'">
              <AppIcon :name="confirmState.danger ? 'alert' : 'shield'" :size="18" />
            </span>
            <div style="min-width: 0">
              <h3 :id="titleId" class="card-title" style="font-size: 16px">{{ confirmState.title }}</h3>
              <p v-if="confirmState.target" class="card-desc mono" style="margin-top: 2px">
                影响对象：{{ confirmState.target }}
              </p>
            </div>
          </div>
          <button type="button" class="btn btn-sm btn-ghost" aria-label="关闭" @click="resolveConfirm(false)">
            <AppIcon name="x-circle" :size="18" />
          </button>
        </header>

        <div class="modal-body" style="gap: 12px">
          <p style="margin: 0; line-height: 1.65; font-size: 13.5px; white-space: pre-line; overflow-wrap: anywhere">{{ confirmState.message }}</p>

          <div v-if="confirmState.warning" class="alert" :class="confirmState.danger ? 'alert-danger' : 'alert-warn'">
            <AppIcon name="alert" :size="16" style="flex: none; margin-top: 2px" />
            <span>{{ confirmState.warning }}</span>
          </div>

          <label v-if="confirmState.highDanger" class="confirm-danger-check">
            <input v-model="checked" type="checkbox" />
            <span>我已知晓影响范围，确认执行此高危操作</span>
          </label>
        </div>

        <footer class="modal-footer">
          <button type="button" class="btn" @click="resolveConfirm(false)">
            {{ confirmState.cancelLabel }}
          </button>
          <button
            type="button"
            class="btn"
            :class="confirmState.danger ? 'btn-danger-solid' : 'btn-primary'"
            :disabled="!canConfirm"
            @click="resolveConfirm(true)"
          >
            <AppIcon :name="confirmState.danger ? 'alert' : 'check'" :size="14" />
            <span>
              {{ confirmState.confirmLabel }}
              <template v-if="confirmState.highDanger && remaining > 0">（{{ remaining }}s）</template>
            </span>
          </button>
        </footer>
      </div>
    </div>
  </Teleport>
</template>
