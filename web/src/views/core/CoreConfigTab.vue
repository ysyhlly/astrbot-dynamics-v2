<script setup lang="ts">
import { computed, onMounted, onScopeDispose, onUnmounted, reactive, ref } from "vue";
import { apiGet, apiPost, toPlainCloneable } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmCoreChange } from "./confirmCoreChange";
import { isRecord, parseBackup, type SlotSelections } from "./coreBackup";
import { useCoreBackup } from "./useCoreBackup";
import {
  computeConfigDiff,
  confirmDiscardDirty,
  downloadTextFile,
  formatAuditDiffSummary,
  logAudit,
  registerDirtyGuard,
  stripConfigMetaKeys,
  unregisterDirtyGuard,
} from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import BaseModal from "@/components/BaseModal.vue";
import SafetyLockBar from "@/components/SafetyLockBar.vue";
import ProviderSelectInput from "@/components/ProviderSelectInput.vue";
import { loadProviders } from "@/composables/useProviders";

interface PresetItem {
  preset_id: string;
  title: string;
  description: string;
  config: Record<string, unknown>;
}

const props = defineProps<{
  apiPrefix: string;
  trackedGroups?: string[];
}>();
const emit = defineEmits<{ saved: [] }>();

const loading = ref(false);
const saving = ref(false);
const unlocked = ref(false);
const presets = ref<PresetItem[]>([]);
const warnings = ref<Array<{ code?: string; level?: string; message?: string }>>([]);
const lifetime = new AbortController();
const { signal } = lifetime;
onScopeDispose(() => lifetime.abort());
const verificationPending = ref(false);
const readFailed = ref(false);
const { slotReport, slotVerified, importBackup, checkImportedSlots, reloadSlotReport } = useCoreBackup(signal);

interface ConfigResponse {
  config?: Record<string, unknown>;
  warnings?: typeof warnings.value;
  slot_selections?: SlotSelections;
}

const FIELD_LABELS: Record<string, string> = {
  enable: "启用群间调度",
  takeover_all: "接管全部群聊",
  takeover_groups: "接管群白名单",
  exclude_groups: "排除群黑名单",
  private_chat_enabled: "启用私聊调度",
  shadow_mode: "影子模式",
  bot_names: "机器人昵称别名",
  presence_knob: "存在感档位",
  participation_backend: "参与决策后端",
  decision_provider: "决策模型 Provider",
  routing_backend: "对话归属后端",
  rerank_provider: "Rerank Provider",
  reply_provider: "主回复 Provider",
  debounce_seconds: "碎发防抖窗口(秒)",
  max_concurrent_agents: "最大并发 Agent",
};

const defaultState = (): Record<string, unknown> => ({
  enable: true,
  takeover_all: false,
  takeover_groups: [] as string[],
  exclude_groups: [] as string[],
  private_chat_enabled: false,
  shadow_mode: false,
  bot_names: [] as string[],
  presence_knob: "sensible",
  participation_backend: "jev",
  decision_provider: "",
  routing_backend: "rerank",
  rerank_provider: "",
  reply_provider: "",
  debounce_seconds: 2.5,
  max_concurrent_agents: 2,
});

const baseline = ref<Record<string, unknown>>(defaultState());
const config = reactive<Record<string, unknown>>(defaultState());
const chipInputs = reactive({ takeover: "", exclude: "", botName: "" });

// Import JSON modal
const importModalOpen = ref(false);
const importJsonText = ref("");
const importing = ref(false);
const busy = computed(() => saving.value || loading.value || importing.value);
const blocked = computed(() => busy.value || readFailed.value || verificationPending.value);

const PRESENCE_OPTIONS = [
  { value: "ghost", title: "安静", icon: "moon", desc: "少插话，仅点名时回应" },
  { value: "sensible", title: "懂事", icon: "sparkles", desc: "看场合自然融入（推荐）" },
  { value: "lively", title: "健谈", icon: "flame", desc: "积极参与讨论活跃气氛" },
] as const;

const diffs = computed(() => computeConfigDiff(baseline.value, config, FIELD_LABELS));

function asStrArray(val: unknown): string[] {
  return Array.isArray(val) ? val.map((x) => String(x)).filter(Boolean) : [];
}

function addChip(field: "takeover_groups" | "exclude_groups" | "bot_names", value: string) {
  const clean = value.trim();
  if (!clean) return;
  const arr = asStrArray(config[field]);
  if (!arr.includes(clean)) {
    config[field] = [...arr, clean];
  }
}

function removeChip(field: "takeover_groups" | "exclude_groups" | "bot_names", value: string) {
  config[field] = asStrArray(config[field]).filter((item) => item !== value);
}

const CORE_CONFIG_GUARD_ID = "core-config-tab";

function applyBaselineToDraft(incoming: Record<string, unknown>) {
  const { config: stripped } = stripConfigMetaKeys(incoming);
  const merged = { ...defaultState(), ...stripped };
  merged.takeover_groups = asStrArray(merged.takeover_groups);
  merged.exclude_groups = asStrArray(merged.exclude_groups);
  merged.bot_names = asStrArray(merged.bot_names);
  baseline.value = toPlainCloneable(merged);
  for (const k of Object.keys(config)) if (!(k in merged)) delete config[k];
  Object.assign(config, toPlainCloneable(merged));
}

async function load(skipConfirm = true, readback = false): Promise<boolean> {
  if (signal.aborted || (!readback && busy.value)) return false;
  if (!skipConfirm && unlocked.value && diffs.value.length > 0) {
    if (!await confirmDiscardDirty("刷新核心配置") || signal.aborted) return false;
  }
  loading.value = true;
  try {
    const [cfgRes, presetRes] = await Promise.all([
      apiGet<ConfigResponse>(`${props.apiPrefix}/config`),
      apiGet<{ items?: PresetItem[] }>(`${props.apiPrefix}/presets`).catch(() => ({ items: [] })),
      loadProviders(true),
    ]);
    if (signal.aborted) return false;
    if (!isRecord(cfgRes?.config)) throw Error("未收到有效的核心配置");
    applyBaselineToDraft(cfgRes.config);
    unlocked.value = false;
    verificationPending.value = readFailed.value = false;
    warnings.value = cfgRes.warnings ?? [];
    presets.value = presetRes?.items ?? [];
    if (!readback) await reloadSlotReport(props.apiPrefix);
    return true;
  } catch (err) {
    if (signal.aborted) return false;
    if (!readback) {
      readFailed.value = !unlocked.value;
      pushToast(`加载核心配置失败：${err instanceof Error ? err.message : String(err)}`, "error");
    }
    return false;
  } finally {
    loading.value = false;
  }
}

function cancelEdit() {
  if (busy.value) return;
  applyBaselineToDraft(baseline.value);
  unlocked.value = false;
}

// POST already acknowledged the write. Freeze its result before the independent
// GET so that a failed refresh can only be retried as a read.
async function finishWrite(result: ConfigResponse, label: string, checkSlots = false) {
  if (signal.aborted) return;
  applyBaselineToDraft(isRecord(result?.config) ? { ...baseline.value, ...result.config } : baseline.value);
  warnings.value = result?.warnings ?? [];
  unlocked.value = false;
  const [verified] = await Promise.all([
    load(true, true),
    checkSlots ? checkImportedSlots(result?.slot_selections) : undefined,
  ]);
  if (signal.aborted) return;
  verificationPending.value = !verified;
  if (!verified) pushToast(`${label}，回读失败，当前配置待核实。请重新读取，无需再次提交。`, "error");
  else if (checkSlots && !slotVerified.value) pushToast("已提交导入，策略槽位待核实，请重新读取。", "error");
  else pushToast(`${label}并重新锁定`, "success");
  emit("saved");
}

async function saveConfig() {
  if (blocked.value || !unlocked.value) return;
  if (!diffs.value.length) {
    unlocked.value = false;
    return;
  }
  const patch = toPlainCloneable(Object.fromEntries(diffs.value.map(d => [d.key, config[d.key]])));
  const summary = formatAuditDiffSummary(diffs.value);
  saving.value = true;
  try {
    const ok = await confirmCoreChange({
      prefix: props.apiPrefix, before: baseline.value, patch, trackedGroups: props.trackedGroups, signal,
    });
    if (!ok || signal.aborted) return;
    const result = await apiPost<ConfigResponse>(`${props.apiPrefix}/config`, { config: patch });
    if (signal.aborted) return;
    void logAudit("core", "update_config", { changed: summary });
    await finishWrite(result, `已保存 ${Object.keys(patch).length} 项核心配置`);
  } catch (err) {
    pushToast(`保存失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    saving.value = false;
  }
}

async function applyPreset(preset: PresetItem) {
  if (blocked.value) return;
  saving.value = true;
  try {
    const ok = await confirmCoreChange({
      prefix: props.apiPrefix, before: baseline.value, patch: preset.config, trackedGroups: props.trackedGroups, signal,
      action: {
        title: `应用一键场景预设：${preset.title}`,
        target: preset.preset_id,
        message: `${preset.description}。预设会立即生效，并重新读取配置。${diffs.value.length ? "将丢弃未保存的草稿。" : ""}`,
        confirmLabel: "确认应用预设",
        danger: false,
      },
    });
    if (!ok || signal.aborted) return;
    const result = await apiPost<ConfigResponse>(`${props.apiPrefix}/preset/apply`, { preset_id: preset.preset_id });
    if (signal.aborted) return;
    void logAudit("core", "apply_preset", { preset_id: preset.preset_id });
    await finishWrite(result, `已应用预设方案「${preset.title}」`);
  } catch (err) {
    pushToast(`应用预设失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    saving.value = false;
  }
}

async function exportConfigJson() {
  try {
    const res = await apiGet<Record<string, unknown>>(`${props.apiPrefix}/config/export`);
    const stamp = new Date().toISOString().slice(0, 10);
    downloadTextFile(
      `dynamics-core-config-${stamp}.json`,
      JSON.stringify(res, null, 2),
      "application/json;charset=utf-8",
    );
    pushToast("已导出核心配置、群覆盖与策略槽位 JSON 备份", "success");
  } catch (err) {
    pushToast(`导出失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function submitImportJson() {
  if (blocked.value) return;
  importing.value = true;
  try {
    const backup = parseBackup(importJsonText.value);
    const result = await importBackup(
      props.apiPrefix, backup, baseline.value, diffs.value.length ? "将丢弃未保存的草稿。" : "", props.trackedGroups,
    );
    if (!result || signal.aborted) return;
    void logAudit("core", "import_config", {
      keys: Object.keys(backup.config ?? {}).length, slots: Object.keys(backup.slot_selections ?? {}).length,
    });
    importModalOpen.value = false;
    importJsonText.value = "";
    await finishWrite(result, "已导入核心配置备份", true);
  } catch (err) {
    pushToast(`导入失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    importing.value = false;
  }
}

async function resetDefaults() {
  if (blocked.value || !unlocked.value) return;
  saving.value = true;
  try {
    const ok = await confirmCoreChange({
      prefix: props.apiPrefix, before: baseline.value, patch: defaultState(), trackedGroups: props.trackedGroups, signal,
      action: {
        title: "恢复全部核心默认配置",
        target: "全部核心配置",
        message: "确定将全部核心配置恢复为出厂默认值吗？自定义白名单、排除群、防抖窗口、提示词与模型绑定将被重置，单群覆盖策略保留。",
        warning: "此操作不可撤销，请确保已导出备份。",
        confirmLabel: "确认恢复默认",
        danger: true,
        highDanger: true,
      },
    });
    if (!ok || signal.aborted) return;
    const result = await apiPost<ConfigResponse>(`${props.apiPrefix}/config/reset`, { include_profiles: false });
    if (signal.aborted) return;
    void logAudit("core", "reset_config", { include_profiles: false });
    await finishWrite(result, "已恢复核心默认配置");
  } catch (err) {
    pushToast(`重置失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    saving.value = false;
  }
}

onMounted(() => {
  registerDirtyGuard(CORE_CONFIG_GUARD_ID, () => unlocked.value && diffs.value.length > 0);
  void load(true);
});

onUnmounted(() => {
  unregisterDirtyGuard(CORE_CONFIG_GUARD_ID);
});
</script>

<template>
  <div class="stack">
    <!-- Presets Strip -->
    <section v-if="presets.length" class="card stack">
      <div class="card-header" style="margin-bottom: 0">
        <div>
          <h3 class="card-title">一键场景预设</h3>
          <p class="card-desc">快速切换安静旁听、日常均衡、活跃群聊或影子演练参数组合（点击前需二次确认）。</p>
        </div>
      </div>
      <div class="grid-4">
        <button
          v-for="p in presets"
          :key="p.preset_id"
          type="button"
          class="seg-card"
          :disabled="blocked"
          @click="applyPreset(p)"
        >
          <strong style="font-size: 13.5px">{{ p.title }}</strong>
          <span class="muted" style="font-size: 11.5px; line-height: 1.45">{{ p.description }}</span>
        </button>
      </div>
    </section>

    <div v-if="warnings.length" class="stack" style="gap: 6px">
      <div v-for="(w, idx) in warnings" :key="idx" class="alert alert-warn">
        <AppIcon name="alert" :size="15" />
        <span>{{ w.message || w.code }}</span>
      </div>
    </div>

    <!-- Full 15-Key Config Form with Anti-Misclick Safety Lock -->
    <section class="card stack">
      <div class="card-header" style="margin-bottom: 0; flex-wrap: wrap; gap: 8px">
        <div>
          <h3 class="card-title">核心调度常用配置（15 项核心参数）</h3>
          <p class="card-desc">
            已启用防误触编辑锁；如需调整全部 142+ 项进阶参数请前往左侧「控制台配置」。注意：「恢复默认」将重置全部核心参数。
          </p>
        </div>
        <div class="row" style="flex-wrap: wrap">
          <button type="button" class="btn btn-sm" @click="exportConfigJson">
            <AppIcon name="download" :size="13" /> 导出 JSON
          </button>
          <button type="button" class="btn btn-sm" :disabled="blocked" @click="importModalOpen = true">
            <AppIcon name="upload" :size="13" /> 导入备份
          </button>
          <button type="button" class="btn btn-sm btn-danger" :disabled="!unlocked || blocked" @click="resetDefaults">
            <AppIcon name="undo" :size="13" /> 恢复默认
          </button>
          <button type="button" class="btn btn-sm" :disabled="busy" @click="load(false)">
            <AppIcon name="refresh" :size="13" /> 重新读取
          </button>
        </div>
      </div>

      <div v-if="verificationPending || readFailed" class="alert alert-warn" role="alert">
        {{ verificationPending ? "写入已完成，回读失败，当前配置待核实。请重新读取，无需重复提交。" : "配置读取失败，请重新读取后再编辑。" }}
      </div>
      <div v-if="slotReport.length" class="stack" role="status" style="gap: 4px; overflow-wrap: anywhere">
        <strong>策略槽位导入核对</strong>
        <span v-for="line in slotReport" :key="line">{{ line }}</span>
        <span v-if="!slotVerified">请重新读取，核对已保存的选择和当前生效项。</span>
      </div>
      <SafetyLockBar
        :unlocked="unlocked"
        :diffs="diffs"
        :saving="busy"
        :disabled="blocked"
        :locked-hint="verificationPending || readFailed ? '请先重新读取并核实配置。' : undefined"
        @unlock="!blocked && (unlocked = true)"
        @cancel="cancelEdit"
        @save="saveConfig"
      />

      <fieldset :disabled="!unlocked || blocked" class="safety-fieldset">
        <form class="stack" @submit.prevent="saveConfig">
          <div class="field">
            <span class="field-label">存在感档位</span>
            <div class="seg-grid-3">
              <button
                v-for="opt in PRESENCE_OPTIONS"
                :key="opt.value"
                type="button"
                class="seg-card"
                :class="{ active: config.presence_knob === opt.value }"
                @click="config.presence_knob = opt.value"
              >
                <div class="row-between">
                  <strong>{{ opt.title }}</strong>
                  <AppIcon :name="opt.icon" :size="15" />
                </div>
                <span class="muted" style="font-size: 11.5px">{{ opt.desc }}</span>
              </button>
            </div>
          </div>

          <div class="grid-4">
            <label class="field">
              <span class="field-label">参与决策后端</span>
              <select v-model="config.participation_backend" class="select">
                <option value="jev">Jev 原生抉择</option>
                <option value="llm">LLM 智能仲裁</option>
              </select>
            </label>
            <label class="field">
              <span class="field-label">对话归属后端</span>
              <select v-model="config.routing_backend" class="select">
                <option value="rerank">Rerank 重排模型</option>
                <option value="llm">LLM 归属判断</option>
              </select>
            </label>
            <label class="field">
              <span class="field-label">碎发防抖窗口（秒）</span>
              <input
                v-model.number="config.debounce_seconds"
                type="number"
                step="any"
                min="0.1"
                max="15"
                class="input"
              />
            </label>
            <label class="field">
              <span class="field-label">最大并发 Agent 数</span>
              <input
                v-model.number="config.max_concurrent_agents"
                type="number"
                step="1"
                min="1"
                max="16"
                class="input"
              />
            </label>
          </div>

          <div class="grid-3">
            <div class="field">
              <label class="field-label">主回复模型 Provider ID</label>
              <ProviderSelectInput
                :model-value="config.reply_provider"
                pool="chat"
                placeholder="留空跟随 AstrBot 默认"
                @update:model-value="(v) => (config.reply_provider = v)"
              />
            </div>
            <div class="field">
              <label class="field-label">决策模型 Provider ID</label>
              <ProviderSelectInput
                :model-value="config.decision_provider"
                pool="decision"
                placeholder="留空复用默认模型"
                @update:model-value="(v) => (config.decision_provider = v)"
              />
            </div>
            <div class="field">
              <label class="field-label">Rerank 模型 Provider ID</label>
              <ProviderSelectInput
                :model-value="config.rerank_provider"
                pool="rerank"
                placeholder="留空使用默认重排"
                @update:model-value="(v) => (config.rerank_provider = v)"
              />
            </div>
          </div>

          <p class="ds-meta">用 A:GroupMessage:* 设置实例范围，用 A:GroupMessage:123 指定群，完整会话 UMO 可细分到群内个人。裸群号适用于所有实例。任一黑名单命中均优先。</p>
          <div class="grid-3">
            <div class="card-subtle stack" style="gap: 8px">
              <span class="field-label">接管群白名单（{{ asStrArray(config.takeover_groups).length }}）</span>
              <div class="row" style="flex-wrap: wrap; gap: 5px">
                <span v-for="g in asStrArray(config.takeover_groups)" :key="g" class="badge badge-accent mono">
                  {{ g }}
                  <button type="button" class="tag-chip-remove" @click="removeChip('takeover_groups', g)">×</button>
                </span>
                <span v-if="!asStrArray(config.takeover_groups).length" class="muted" style="font-size: 11.5px">未添加</span>
              </div>
              <div class="row">
                <input
                  v-model="chipInputs.takeover"
                  class="input mono"
                  placeholder="输入 UMO 或群号"
                  @keydown.enter.prevent="
                    addChip('takeover_groups', chipInputs.takeover);
                    chipInputs.takeover = '';
                  "
                />
                <button
                  type="button"
                  class="btn btn-sm"
                  @click="
                    addChip('takeover_groups', chipInputs.takeover);
                    chipInputs.takeover = '';
                  "
                >
                  添加
                </button>
              </div>
              <div v-if="trackedGroups?.length" class="row" style="flex-wrap: wrap; gap: 4px">
                <span class="muted" style="font-size: 11px">快捷加入：</span>
                <button
                  v-for="tg in trackedGroups.filter((x) => !asStrArray(config.takeover_groups).includes(x)).slice(0, 4)"
                  :key="tg"
                  type="button"
                  class="chip mono"
                  style="padding: 2px 7px; font-size: 11px"
                  @click="addChip('takeover_groups', tg)"
                >
                  + {{ tg }}
                </button>
              </div>
            </div>

            <div class="card-subtle stack" style="gap: 8px">
              <span class="field-label">排除群黑名单（{{ asStrArray(config.exclude_groups).length }}）</span>
              <div class="row" style="flex-wrap: wrap; gap: 5px">
                <span v-for="g in asStrArray(config.exclude_groups)" :key="g" class="badge badge-danger mono">
                  {{ g }}
                  <button type="button" class="tag-chip-remove" @click="removeChip('exclude_groups', g)">×</button>
                </span>
                <span v-if="!asStrArray(config.exclude_groups).length" class="muted" style="font-size: 11.5px">未添加</span>
              </div>
              <div class="row">
                <input
                  v-model="chipInputs.exclude"
                  class="input mono"
                  placeholder="输入 UMO 或群号"
                  @keydown.enter.prevent="
                    addChip('exclude_groups', chipInputs.exclude);
                    chipInputs.exclude = '';
                  "
                />
                <button
                  type="button"
                  class="btn btn-sm"
                  @click="
                    addChip('exclude_groups', chipInputs.exclude);
                    chipInputs.exclude = '';
                  "
                >
                  添加
                </button>
              </div>
              <div v-if="trackedGroups?.length" class="row" style="flex-wrap: wrap; gap: 4px">
                <span class="muted" style="font-size: 11px">快捷排除：</span>
                <button
                  v-for="tg in trackedGroups.filter((x) => !asStrArray(config.exclude_groups).includes(x)).slice(0, 4)"
                  :key="tg"
                  type="button"
                  class="chip mono"
                  style="padding: 2px 7px; font-size: 11px"
                  @click="addChip('exclude_groups', tg)"
                >
                  + {{ tg }}
                </button>
              </div>
            </div>

            <div class="card-subtle stack" style="gap: 8px">
              <span class="field-label">机器人昵称别名（{{ asStrArray(config.bot_names).length }}）</span>
              <div class="row" style="flex-wrap: wrap; gap: 5px">
                <span v-for="n in asStrArray(config.bot_names)" :key="n" class="badge badge-info">
                  {{ n }}
                  <button type="button" class="tag-chip-remove" @click="removeChip('bot_names', n)">×</button>
                </span>
                <span v-if="!asStrArray(config.bot_names).length" class="muted" style="font-size: 11.5px">未设置别名</span>
              </div>
              <div class="row">
                <input
                  v-model="chipInputs.botName"
                  class="input"
                  placeholder="如 安安、夏目安安"
                  @keydown.enter.prevent="
                    addChip('bot_names', chipInputs.botName);
                    chipInputs.botName = '';
                  "
                />
                <button
                  type="button"
                  class="btn btn-sm"
                  @click="
                    addChip('bot_names', chipInputs.botName);
                    chipInputs.botName = '';
                  "
                >
                  添加
                </button>
              </div>
            </div>
          </div>

          <div class="grid-2" style="gap: 10px">
            <label class="switch-row">
              <div>
                <div style="font-weight: 600; font-size: 13px">启用群间调度</div>
                <div class="muted" style="font-size: 11px">核心总开关（关闭需二次高危确认）</div>
              </div>
              <span class="switch-control">
                <input v-model="config.enable" type="checkbox" />
                <span class="switch-track"><span class="switch-thumb" /></span>
              </span>
            </label>
            <label class="switch-row">
              <div>
                <div style="font-weight: 600; font-size: 13px">影子模式</div>
                <div class="muted" style="font-size: 11px">仅决策与记录日志，不实际发送消息</div>
              </div>
              <span class="switch-control">
                <input v-model="config.shadow_mode" type="checkbox" />
                <span class="switch-track"><span class="switch-thumb" /></span>
              </span>
            </label>
            <label class="switch-row">
              <div>
                <div style="font-weight: 600; font-size: 13px">接管全部群聊</div>
                <div class="muted" style="font-size: 11px">对未在黑名单的所有群聊自动生效</div>
              </div>
              <span class="switch-control">
                <input v-model="config.takeover_all" type="checkbox" />
                <span class="switch-track"><span class="switch-thumb" /></span>
              </span>
            </label>
            <label class="switch-row">
              <div>
                <div style="font-weight: 600; font-size: 13px">启用私聊调度</div>
                <div class="muted" style="font-size: 11px">私聊同样启用碎发聚合与自然节奏</div>
              </div>
              <span class="switch-control">
                <input v-model="config.private_chat_enabled" type="checkbox" />
                <span class="switch-track"><span class="switch-thumb" /></span>
              </span>
            </label>
          </div>
        </form>
      </fieldset>
    </section>

    <!-- Import JSON Modal -->
    <BaseModal
      :open="importModalOpen"
      title="导入核心配置 JSON 备份"
      subtitle="粘贴通过「导出 JSON」生成的备份内容，导入前需高危确认。"
      @close="!importing && (importModalOpen = false)"
    >
      <textarea
        v-model="importJsonText"
        :disabled="importing"
        class="textarea mono"
        rows="10"
        placeholder='{"version":"2.0","config":{...},"group_profiles":{...},"slot_selections":{...}}'
      />
      <template #footer>
        <button class="btn" :disabled="importing" @click="importModalOpen = false">取消</button>
        <button class="btn btn-primary" :disabled="importing || !importJsonText.trim()" @click="submitImportJson">
          {{ importing ? "导入中..." : "下一步：校验并导入" }}
        </button>
      </template>
    </BaseModal>
  </div>
</template>
