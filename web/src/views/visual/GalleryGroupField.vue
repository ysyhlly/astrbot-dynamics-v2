<script setup lang="ts">
import { onMounted, ref, useId } from "vue";
import { apiGet } from "@/api/client";
import { galleryGroupOptions, type GallerySession } from "./galleryScope";

const target = defineModel<string>({ required: true });
const listId = useId();
const groups = ref<string[]>([]);

onMounted(async () => {
  try {
    const res = await apiGet<{ items?: GallerySession[] }>("/api/dynamics/core/sessions");
    groups.value = galleryGroupOptions(res?.items ?? []);
  } catch {
    // Manual entry remains available on hosts without Core session suggestions.
  }
});
</script>

<template>
  <label class="field">
    <span class="field-label">目标群（必填）</span>
    <input
      v-model="target"
      :list="listId"
      class="input mono"
      required
      autocomplete="off"
      placeholder="选择群聊或填写 实例:GroupMessage:群号"
    />
    <datalist :id="listId">
      <option v-for="group in groups" :key="group" :value="group" />
    </datalist>
    <span class="muted">仅填群号会匹配所有实例下的同号群。需要限定实例时，请选择完整群标识。</span>
  </label>
</template>
