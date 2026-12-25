<script setup lang="ts">
import { ref } from "vue";
import { pushToast, useDynamics } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import { logAudit } from "@/composables/useSafety";
import type { SlotSnapshot } from "@/types/sdk";
import AppIcon from "@/components/AppIcon.vue";
import SafetyLockBar from "@/components/SafetyLockBar.vue";
import CommandsDirectoryCard from "@/components/CommandsDirectoryCard.vue";

const { plugins, slots, loading, refreshAll, updateSlot } = useDynamics();
const updatingSlot = ref<string>("");
const slotsUnlocked = ref(false);

function isSelected(slot: SlotSnapshot, providerId: string): boolean {
  if (Array.isArray(slot.active)) {
    return slot.active.includes(providerId);
  }
  return slot.active === providerId;
}

async function selectSingle(slot: SlotSnapshot, providerId: string) {
  if (!slotsUnlocked.value || slot.active === providerId) return;
  const ok = await confirmAction({
    title: "确认切换策略槽位",
    target: `${slot.title} (${slot.slot_id})`,
    message: `确定将策略槽位从「${String(slot.active)}」切换为「${providerId}」吗？`,
    warning: "切换后将立即影响对应模块的运行时行为；如外部实现异常，熔断器会自动降级回内置。",
    confirmLabel: "确认切换",
    danger: false,
  });
  if (!ok) {
    await refreshAll(false);
    return;
  }
  updatingSlot.value = slot.slot_id;
  try {
    await updateSlot(slot.slot_id, providerId);
    void logAudit("slots", "switch_slot", { slot_id: slot.slot_id, active: providerId });
  } catch (err) {
    pushToast(
      `更新槽位 ${slot.slot_id} 失败：${err instanceof Error ? err.message : String(err)}`,
      "error",
    );
  } finally {
    updatingSlot.value = "";
  }
}

async function toggleMulti(slot: SlotSnapshot, providerId: string, checked: boolean) {
  if (!slotsUnlocked.value) return;
  const current = Array.isArray(slot.active) ? [...slot.active] : [];
  const next = checked
    ? Array.from(new Set([...current, providerId]))
    : current.filter((p) => p !== providerId);
  const ok = await confirmAction({
    title: "确认调整多选策略槽位",
    target: `${slot.title} (${slot.slot_id})`,
    message: `确定${checked ? "启用" : "停用"}提供方「${providerId}」吗？`,
    confirmLabel: "确认更新",
    danger: false,
  });
  if (!ok) {
    await refreshAll(false);
    return;
  }
  updatingSlot.value = slot.slot_id;
  try {
    await updateSlot(slot.slot_id, next);
    void logAudit("slots", "switch_slot", { slot_id: slot.slot_id, active: next });
  } catch (err) {
    pushToast(
      `更新槽位 ${slot.slot_id} 失败：${err instanceof Error ? err.message : String(err)}`,
      "error",
    );
  } finally {
    updatingSlot.value = "";
  }
}

async function resetToBuiltin(slot: SlotSnapshot) {
  if (!slotsUnlocked.value) return;
  const ok = await confirmAction({
    title: "恢复槽位默认内置实现",
    target: `${slot.title} (${slot.slot_id})`,
    message: "此操作会将该策略槽位恢复为 builtin 内置策略，取消所有第三方提供方覆盖。",
    confirmLabel: "确认恢复内置",
    danger: true,
  });
  if (!ok) return;
  updatingSlot.value = slot.slot_id;
  try {
    if (slot.mode === "single") {
      await updateSlot(slot.slot_id, "builtin");
      void logAudit("slots", "reset_slot", { slot_id: slot.slot_id, active: "builtin" });
    } else {
      const builtins = slot.candidates.filter((c) => c.is_builtin).map((c) => c.provider_id);
      await updateSlot(slot.slot_id, builtins);
      void logAudit("slots", "reset_slot", { slot_id: slot.slot_id, active: builtins });
    }
  } catch (err) {
    pushToast(
      `恢复内置失败 (${slot.slot_id})：${err instanceof Error ? err.message : String(err)}`,
      "error",
    );
  } finally {
    updatingSlot.value = "";
  }
}
</script>

<template>
  <div class="stack">
    <div class="row-between">
      <div>
        <div class="row">
          <h2 class="section-heading">扩展与策略槽位治理</h2>
          <span class="badge badge-accent">
            <AppIcon name="shield" :size="12" /> 显式启用保护
          </span>
        </div>
        <p class="card-desc">
          第三方插件安装后不会自动覆盖 <code>builtin</code> 内置策略，需在此手动勾选启用；任何外部实现发生异常或超时时，熔断器会自动降级回退。
        </p>
      </div>
      <button class="btn" :disabled="loading" @click="refreshAll(false)">
        <AppIcon name="refresh" :size="14" />
        <span>刷新状态</span>
      </button>
    </div>

    <!-- Installed Extensions Grid -->
    <section class="stack">
      <div class="row-between">
        <h3 class="card-title">已加载扩展模块（{{ plugins.length }}）</h3>
        <span class="muted" style="font-size: 12px">通过共享 SDK v2 枢纽统一注册</span>
      </div>

      <div v-if="plugins.length" class="grid-2">
        <article v-for="p in plugins" :key="p.plugin_id" class="card card-interactive stack" style="gap: 10px">
          <div class="row-between" style="align-items: flex-start">
            <div class="row" style="min-width: 0">
              <span class="kpi-icon" :class="p.official ? '' : 'kpi-icon-info'">
                <AppIcon :name="p.official ? 'layers' : 'puzzle'" :size="17" />
              </span>
              <div style="min-width: 0">
                <div class="row">
                  <strong style="font-size: 14.5px">{{ p.title }}</strong>
                  <span class="badge" :class="p.official ? 'badge-accent' : 'badge-info'">
                    {{ p.official ? "官方" : "第三方" }}
                  </span>
                  <span class="badge mono">v{{ p.version }}</span>
                </div>
                <div class="muted" style="font-size: 12px; margin-top: 2px">
                  {{ p.description || p.plugin_id }}
                </div>
              </div>
            </div>
            <span class="badge" :class="p.healthy ? 'badge-accent' : 'badge-danger'">
              <span class="dot" /> {{ p.healthy ? "正常" : "异常" }}
            </span>
          </div>

          <div class="row-between" style="padding-top: 8px; border-top: 1px solid var(--ds-border)">
            <span class="mono muted" style="font-size: 11.5px">{{ p.api_prefix || "无独立前缀" }}</span>
            <div class="row">
              <span v-for="sp in p.slots_provided" :key="sp" class="badge mono">{{ sp }}</span>
              <span v-if="!p.slots_provided.length" class="muted" style="font-size: 11.5px">未注册槽位</span>
            </div>
          </div>
        </article>
      </div>
      <div v-else class="empty-state">
        <AppIcon name="puzzle" :size="24" />
        <span>暂未发现已注册的扩展插件。</span>
      </div>
    </section>

    <!-- 6 Official Swappable Strategy Slots -->
    <section class="stack">
      <div class="row-between">
        <h3 class="card-title">核心可替换策略槽位（6 个官方槽位）</h3>
        <span class="muted" style="font-size: 12px">解锁编辑后可切换生效实现，每次切换均需二次确认。</span>
      </div>

      <SafetyLockBar
        :unlocked="slotsUnlocked"
        :diffs="[]"
        :hide-save="true"
        title="策略槽位防误触已锁定"
        locked-hint="策略槽位切换即时生效，已默认锁定防误触；点击「解锁编辑」后可安全切换或恢复内置。"
        @unlock="slotsUnlocked = true"
        @cancel="slotsUnlocked = false"
      />

      <fieldset :disabled="!slotsUnlocked" class="safety-fieldset">
      <div class="grid-2">
        <article v-for="slot in slots" :key="slot.slot_id" class="card stack" style="gap: 12px">
          <div class="row-between" style="align-items: flex-start">
            <div>
              <div class="row">
                <h4 class="card-title">{{ slot.title }}</h4>
                <span class="badge mono">{{ slot.slot_id }}</span>
                <span class="badge" :class="slot.mode === 'multi' ? 'badge-info' : 'badge-terracotta'">
                  {{ slot.mode === "multi" ? "多选叠加" : "单选切换" }}
                </span>
              </div>
              <p class="card-desc">{{ slot.description }}</p>
              <p v-if="slot.pending?.length" class="alert alert-warn" role="status">
                等待加载 {{ slot.pending.join('、') }}。{{ slot.mode === 'single' ? '当前回退至内置策略。' : '当前仅启用已加载的提供方。' }}
              </p>
            </div>
            <button
              class="btn btn-sm"
              :disabled="updatingSlot === slot.slot_id"
              @click="resetToBuiltin(slot)"
            >
              <AppIcon name="undo" :size="13" />
              <span>恢复内置</span>
            </button>
          </div>

          <div
            v-for="cand in slot.candidates.filter((c) => c.circuit_open || c.error_count > 0)"
            :key="`alert-${cand.provider_id}`"
            class="alert"
            :class="cand.circuit_open ? 'alert-danger' : 'alert-warn'"
          >
            <AppIcon name="alert" :size="16" style="flex: none; margin-top: 2px" />
            <div>
              <div style="font-weight: 650">
                {{ cand.circuit_open ? "熔断器已打开（已自动回退内置）" : "检测到提供方调用错误" }} —
                <span class="mono">{{ cand.provider_id }}</span>
                （累计 {{ cand.error_count }} 次）
              </div>
              <div style="font-size: 12px; margin-top: 2px">
                {{ cand.last_error || "已自动降级回退至 builtin 内置实现。" }}
              </div>
            </div>
          </div>

          <div v-if="slot.candidates.length" class="stack" style="gap: 8px">
            <label
              v-for="cand in slot.candidates"
              :key="cand.provider_id"
              class="slot-option"
              :class="{ selected: isSelected(slot, cand.provider_id) }"
            >
              <input
                v-if="slot.mode === 'single'"
                type="radio"
                :name="`slot-${slot.slot_id}`"
                :checked="isSelected(slot, cand.provider_id)"
                :disabled="updatingSlot === slot.slot_id"
                @change="selectSingle(slot, cand.provider_id)"
              />
              <input
                v-else
                type="checkbox"
                :checked="isSelected(slot, cand.provider_id)"
                :disabled="updatingSlot === slot.slot_id"
                @change="toggleMulti(slot, cand.provider_id, ($event.target as HTMLInputElement).checked)"
              />
              <div style="flex: 1; min-width: 0">
                <div class="row-between">
                  <span style="font-weight: 650">{{ cand.label }}</span>
                  <div class="row">
                    <span class="badge" :class="cand.is_builtin ? 'badge-accent' : 'badge-info'">
                      {{ cand.is_builtin ? "内置" : cand.plugin_id }}
                    </span>
                    <span v-if="cand.circuit_open" class="badge badge-danger">已熔断</span>
                    <span v-else-if="!cand.healthy" class="badge badge-warn">错误 {{ cand.error_count }}</span>
                  </div>
                </div>
                <div class="muted" style="font-size: 12px; margin-top: 2px">
                  <span class="mono">{{ cand.provider_id }}</span>
                  <span v-if="cand.description"> · {{ cand.description }}</span>
                </div>
              </div>
            </label>
          </div>
          <div v-else class="empty-state">
            <span>槽位 <span class="mono">{{ slot.slot_id }}</span> 暂无已注册实现。</span>
          </div>
        </article>
      </div>
      </fieldset>
    </section>

    <!-- Registered Chat Commands & LLM Tools Directory -->
    <CommandsDirectoryCard />
  </div>
</template>

<style scoped>
.slot-option {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 11px 13px;
  border-radius: var(--ds-radius-sm);
  border: 1.5px solid var(--ds-border);
  background: var(--ds-surface-subtle);
  cursor: pointer;
  transition: border-color 140ms ease, background 140ms ease, box-shadow 140ms ease;
}

.slot-option:hover {
  background: var(--ds-hover);
  border-color: var(--ds-strong);
}

.slot-option.selected {
  background: var(--ds-accent-soft);
  border-color: var(--ds-accent);
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--ds-accent) 10%, transparent);
}

.slot-option input {
  margin-top: 3px;
  accent-color: var(--ds-accent);
}
</style>


