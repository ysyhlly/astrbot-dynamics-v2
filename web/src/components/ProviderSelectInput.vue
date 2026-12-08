<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import {
  buildProviderGroups,
  loadProviders,
  useProviders,
  type ProviderPool,
} from "@/composables/useProviders";

const props = defineProps<{
  modelValue: unknown;
  pool: ProviderPool;
  placeholder?: string;
  disabled?: boolean;
}>();

const emit = defineEmits<{
  "update:modelValue": [value: string];
}>();

const { catalog, providersLoading, providersError } = useProviders();
const manualMode = ref(false);

const strValue = computed(() => (props.modelValue == null ? "" : String(props.modelValue)));

const resolved = computed(() => buildProviderGroups(props.pool, catalog, strValue.value));

function onSelectChange(ev: Event) {
  emit("update:modelValue", (ev.target as HTMLSelectElement).value);
}

function onInputChange(ev: Event) {
  emit("update:modelValue", (ev.target as HTMLInputElement).value);
}

onMounted(() => {
  void loadProviders();
});
</script>

<template>
  <div class="provider-select-wrap">
    <div class="provider-select-row">
      <select
        v-if="!manualMode"
        class="select provider-select-control"
        :value="strValue"
        :disabled="disabled"
        @change="onSelectChange"
      >
        <option value="">（跟随宿主默认 / 不指定）</option>
        <option v-if="strValue.trim() && !resolved.hasCurrentInList" :value="strValue">
          {{ strValue }}（当前已配 · 未在宿主列表）
        </option>
        <optgroup v-for="grp in resolved.groups" :key="grp.label" :label="grp.label">
          <option v-for="opt in grp.options" :key="opt.id" :value="opt.id">
            {{ opt.text }}
          </option>
        </optgroup>
      </select>
      <input
        v-else
        type="text"
        class="input mono provider-select-control"
        :value="strValue"
        :disabled="disabled"
        :placeholder="placeholder || '输入自定义 Provider ID（留空跟随默认）'"
        @input="onInputChange"
      />
      <button
        type="button"
        class="btn btn-sm provider-mode-btn"
        :disabled="disabled"
        :title="manualMode ? '切换回宿主模型下拉列表' : '切换为手动填写 Provider ID'"
        @click="manualMode = !manualMode"
      >
        {{ manualMode ? "列表" : "手填" }}
      </button>
    </div>
    <div v-if="providersError" class="provider-error-row">
      <span class="muted" style="color: var(--ds-danger); font-size: 11px">
        宿主模型列表拉取失败（可切换手填）：{{ providersError }}
      </span>
      <button
        type="button"
        class="btn btn-sm btn-ghost"
        style="padding: 1px 6px; font-size: 11px"
        :disabled="providersLoading"
        @click="loadProviders(true)"
      >
        重试
      </button>
    </div>
  </div>
</template>

<style scoped>
.provider-select-wrap {
  display: flex;
  flex-direction: column;
  gap: 4px;
  width: 100%;
}

.provider-select-row {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
}

.provider-error-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
}

.provider-select-control {
  flex: 1;
  min-width: 0;
}

.provider-mode-btn {
  flex-shrink: 0;
  padding: 6px 9px;
  font-size: 11.5px;
}
</style>
