<script setup lang="ts">
import { ref } from "vue";
import AppIcon from "@/components/AppIcon.vue";
import type { ConfigDiffEntry } from "@/composables/useSafety";

defineProps<{
  unlocked: boolean;
  diffs: ConfigDiffEntry[];
  saving?: boolean;
  disabled?: boolean;
  title?: string;
  lockedHint?: string;
  hideSave?: boolean;
}>();

const emit = defineEmits<{
  unlock: [];
  cancel: [];
  save: [];
}>();

const showDiff = ref(true);
</script>

<template>
  <div class="safety-lock-wrap stack" style="gap: 10px">
    <div class="safety-lock-bar" :class="unlocked ? 'is-unlocked' : 'is-locked'">
      <div class="row" style="gap: 10px; min-width: 0; flex: 1">
        <span class="safety-lock-icon">
          <AppIcon :name="unlocked ? 'unlock' : 'lock'" :size="15" />
        </span>
        <div style="min-width: 0">
          <div class="row" style="gap: 8px">
            <strong style="font-size: 13.5px">
              {{ unlocked ? "编辑已解锁 · 请确认后保存" : title || "防误触已锁定" }}
            </strong>
            <span class="badge" :class="unlocked ? 'badge-warn' : 'badge-accent'">
              {{ unlocked ? (diffs.length ? `待保存 ${diffs.length} 项变更` : "等待修改") : "只读保护" }}
            </span>
          </div>
          <div class="muted" style="font-size: 12px; margin-top: 2px">
            {{
              unlocked
                ? "保存或取消后将自动恢复只读锁定，防止浏览时误触开关或数值。"
                : lockedHint || "当前配置项已禁用防误触，点击右侧「解锁编辑」后方可修改。"
            }}
          </div>
        </div>
      </div>

      <div class="row" style="flex-shrink: 0">
        <button v-if="!unlocked" type="button" class="btn btn-sm btn-primary" :disabled="disabled" @click="emit('unlock')">
          <AppIcon name="unlock" :size="13" />
          <span>解锁编辑</span>
        </button>
        <template v-else>
          <button
            v-if="diffs.length > 0"
            type="button"
            class="btn btn-sm btn-ghost"
            @click="showDiff = !showDiff"
          >
            {{ showDiff ? "收起对比" : `变更对比 (${diffs.length})` }}
          </button>
          <button type="button" class="btn btn-sm" :disabled="disabled || saving" @click="emit('cancel')">
            <AppIcon name="undo" :size="13" />
            <span>{{ diffs.length > 0 ? "撤销并锁定" : "重新锁定" }}</span>
          </button>
          <button
            v-if="!hideSave"
            type="button"
            class="btn btn-sm btn-primary"
            :disabled="disabled || saving || diffs.length === 0"
            @click="emit('save')"
          >
            <AppIcon name="lock" :size="13" />
            <span>{{ saving ? "保存中..." : "保存并重新锁定" }}</span>
          </button>
        </template>
      </div>
    </div>

    <!-- Dirty Diff Preview Strip -->
    <div v-if="unlocked && diffs.length > 0 && showDiff" class="dirty-diff-panel">
      <div class="row-between" style="margin-bottom: 6px">
        <strong style="font-size: 12.5px">变更对比预览（旧值 → 新值）</strong>
        <span class="badge badge-warn">共 {{ diffs.length }} 项未保存</span>
      </div>
      <div class="dirty-diff-list">
        <div v-for="d in diffs" :key="d.key" class="dirty-diff-row">
          <span class="dirty-diff-key">{{ d.label }}</span>
          <span class="dirty-diff-before mono">{{ d.before }}</span>
          <span class="muted">→</span>
          <span class="dirty-diff-after mono">{{ d.after }}</span>
        </div>
      </div>
    </div>
  </div>
</template>
