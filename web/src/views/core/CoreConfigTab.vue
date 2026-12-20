<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref } from "vue";
import { apiGet, apiPost } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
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
  baseline.value = JSON.parse(JSON.stringify(merged));
  for (const [k, v] of Object.entries(JSON.parse(JSON.stringify(merged)))) {
    config[k] = v;
  }
}

async function load(skipConfirm = true) {
  if (!skipConfirm && unlocked.value && diffs.value.length > 0) {
    const ok = await confirmDiscardDirty("刷新核心配置");
    if (!ok) return;
  }
  loading.value = true;
  try {
    const [cfgRes, presetRes] = await Promise.all([
      apiGet<{ config?: Record<string, unknown>; warnings?: typeof warnings.value }>(`${props.apiPrefix}/config`),
      apiGet<{ items?: PresetItem[] }>(`${props.apiPrefix}/presets`).catch(() => ({ items: [] })),
      loadProviders(true),
    ]);
    applyBaselineToDraft(cfgRes?.config ?? {});
    unlocked.value = false;
    warnings.value = cfgRes?.warnings ?? [];
    presets.value = presetRes?.items ?? [];
  } catch (err) {
    pushToast(`加载核心配置失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    loading.value = false;
  }
}

function cancelEdit() {
  applyBaselineToDraft(baseline.value);
  unlocked.value = false;
}

async function saveConfig() {
  if (!diffs.value.length) {
    unlocked.value = false;
    return;
  }
  // High-danger check when disabling global scheduler or disabling shadow mode directly
  if (baseline.value.enable === true && config.enable === false) {
    const ok = await confirmAction({
      title: "关闭群间调度总开关",
      target: "chat_dynamics 全局调度",
      message: "关闭后，所有已接管群聊将立即停止主动参与与碎发聚合调度。",
      warning: "请确认是否确实需要暂停全部群聊调度。",
      confirmLabel: "确认关闭总开关",
      danger: true,
      highDanger: true,
    });
    if (!ok) return;
  } else if (baseline.value.shadow_mode === true && config.shadow_mode === false) {
    const ok = await confirmAction({
      title: "关闭影子模式并正式发言",
      target: "shadow_mode: 开启 → 关闭",
      message: "关闭影子模式后，Bot 将立即向已接管群聊真实发送回复。",
      confirmLabel: "确认保存并上线",
      danger: true,
      highDanger: true,
    });
    if (!ok) return;
  }

  saving.value = true;
  try {
    const changedCount = diffs.value.length;
    const summary = formatAuditDiffSummary(diffs.value);
    const patch: Record<string, unknown> = {};
    for (const d of diffs.value) {
      patch[d.key] = JSON.parse(JSON.stringify(config[d.key]));
    }
    const res = await apiPost<{ warnings?: typeof warnings.value }>(`${props.apiPrefix}/config`, {
      config: patch,
    });
    void logAudit("core", "update_config", { changed: summary });
    warnings.value = res?.warnings ?? [];
    pushToast(`已保存 ${changedCount} 项核心配置并重新锁定`, "success");
    await load(true);
    emit("saved");
  } catch (err) {
    pushToast(`保存失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    saving.value = false;
  }
}

async function applyPreset(preset: PresetItem) {
  const ok = await confirmAction({
    title: `应用一键场景预设：${preset.title}`,
    target: preset.preset_id,
    message: `${preset.description}。应用预设将覆盖对应调度参数并立即生效。`,
    confirmLabel: "确认应用预设",
    danger: false,
  });
  if (!ok) return;
  saving.value = true;
  try {
    await apiPost(`${props.apiPrefix}/preset/apply`, { preset_id: preset.preset_id });
    void logAudit("core", "apply_preset", { preset_id: preset.preset_id });
    pushToast(`已应用预设方案：${preset.title}`, "success");
    await load(true);
    emit("saved");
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
    pushToast("已导出核心配置与群策略 JSON 备份", "success");
  } catch (err) {
    pushToast(`导出失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function submitImportJson() {
  let rawParsed: unknown;
  try {
    rawParsed = JSON.parse(importJsonText.value);
  } catch {
    pushToast("JSON 格式无效，请检查内容", "error");
    return;
  }
  if (!rawParsed || typeof rawParsed !== "object" || Array.isArray(rawParsed)) {
    pushToast("导入内容必须为 JSON 对象（例如 {\"config\": {...}}）", "error");
    return;
  }
  const parsed = rawParsed as Record<string, unknown>;
  if (typeof parsed.plugin === "string" && parsed.plugin.trim() && parsed.plugin.trim() !== "core") {
    pushToast(`该备份属于「${parsed.plugin}」模块，不能导入到群间核心配置`, "error");
    return;
  }
  const cfgCandidate = parsed.config !== undefined ? parsed.config : parsed;
  if (!cfgCandidate || typeof cfgCandidate !== "object" || Array.isArray(cfgCandidate)) {
    pushToast("导入备份中的 config 字段必须为 JSON 对象", "error");
    return;
  }
  const ok = await confirmAction({
    title: "导入并覆盖核心配置",
    target: "CoreConfig + GroupProfiles",
    message: "此操作将使用粘贴的 JSON 备份覆盖当前核心配置及单群覆盖策略。",
    warning: "导入后将立即生效，建议先导出一份当前备份。",
    confirmLabel: "确认导入覆盖",
    danger: true,
    highDanger: true,
  });
  if (!ok) return;
  importing.value = true;
  try {
    await apiPost(`${props.apiPrefix}/config/import`, {
      config: cfgCandidate,
      group_profiles: parsed.group_profiles,
    });
    void logAudit("core", "import_config", { keys: Object.keys(cfgCandidate as Record<string, unknown>).length });
    importModalOpen.value = false;
    importJsonText.value = "";
    pushToast("已成功导入核心配置备份", "success");
    await load();
    emit("saved");
  } catch (err) {
    pushToast(`导入失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    importing.value = false;
  }
}

async function resetDefaults() {
  const ok = await confirmAction({
    title: "恢复全部核心默认配置",
    target: "全部核心配置（142 项）",
    message: "确定将对话调度核心的全部 142 项配置恢复为出厂默认值吗？所有自定义白/黑名单、防抖窗口、提示词与模型绑定将被重置（单群覆盖策略保留）。",
    warning: "此操作不可撤销，请确保已导出备份。",
    confirmLabel: "确认恢复默认",
    danger: true,
    highDanger: true,
  });
  if (!ok) return;
  saving.value = true;
  try {
    await apiPost(`${props.apiPrefix}/config/reset`, { include_profiles: false });
    void logAudit("core", "reset_config", { include_profiles: false });
    pushToast("已恢复核心默认配置并重新锁定", "success");
    await load(true);
    emit("saved");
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
          :disabled="saving"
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
          <button type="button" class="btn btn-sm" @click="importModalOpen = true">
            <AppIcon name="upload" :size="13" /> 导入备份
          </button>
          <button type="button" class="btn btn-sm btn-danger" :disabled="!unlocked || saving" @click="resetDefaults">
            <AppIcon name="undo" :size="13" /> 恢复默认
          </button>
          <button type="button" class="btn btn-sm" :disabled="loading" @click="load(false)">
            <AppIcon name="refresh" :size="13" /> 重新读取
          </button>
        </div>
      </div>

      <SafetyLockBar
        :unlocked="unlocked"
        :diffs="diffs"
        :saving="saving"
        @unlock="unlocked = true"
        @cancel="cancelEdit"
        @save="saveConfig"
      />

      <fieldset :disabled="!unlocked" class="safety-fieldset">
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
      @close="importModalOpen = false"
    >
      <textarea
        v-model="importJsonText"
        class="textarea mono"
        rows="10"
        placeholder='{"version":"2.0","config":{...},"group_profiles":{...}}'
      />
      <template #footer>
        <button class="btn" @click="importModalOpen = false">取消</button>
        <button class="btn btn-primary" :disabled="importing || !importJsonText.trim()" @click="submitImportJson">
          {{ importing ? "导入中..." : "下一步：校验并导入" }}
        </button>
      </template>
    </BaseModal>
  </div>
</template>
