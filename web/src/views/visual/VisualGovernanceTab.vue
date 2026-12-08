<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref } from "vue";
import { apiGet, apiPost } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import {
  computeConfigDiff,
  confirmDiscardDirty,
  logAudit,
  registerDirtyGuard,
  unregisterDirtyGuard,
} from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import BaseDrawer from "@/components/BaseDrawer.vue";
import BaseModal from "@/components/BaseModal.vue";
import SafetyLockBar from "@/components/SafetyLockBar.vue";

interface PromptTemplate {
  template_id: string;
  name: string;
  category?: string;
  prompt: string;
  negative_prompt?: string;
  aspect_ratio?: string;
  resolution?: string;
  tags?: string[];
  is_builtin?: boolean;
  use_count?: number;
  updated_at?: number;
}

interface RateLimitCfg {
  enabled: boolean;
  period_seconds: number;
  max_requests: number;
}

interface QuotaRule {
  rule_id: string;
  scope_type: "global" | "group" | "user" | string;
  scope_id: string;
  daily_limit: number;
  period_seconds: number;
  max_requests: number;
  enabled: boolean;
  note?: string;
  updated_at?: number;
}

interface LimitsPayload {
  group_limit_mode: "none" | "whitelist" | "blacklist";
  group_limit_list: string[];
  global_rate_limit: RateLimitCfg;
  default_rate_limit: RateLimitCfg;
  rules: QuotaRule[];
  usage: {
    today_total: number;
    recent_window_total: number;
    today_by_scope: Array<{ scope_type: string; scope_id: string; count: number; last_used_at?: number }>;
  };
}

const props = defineProps<{
  apiPrefix: string;
  initialSection?: "templates" | "limits";
}>();

const emit = defineEmits<{ changed: [] }>();

const section = ref<"templates" | "limits">(props.initialSection || "templates");
const loading = ref(false);

// ---------- Templates state ----------
const templates = ref<PromptTemplate[]>([]);
const tplQuery = ref("");
const tplCategory = ref("");
const tplDrawerOpen = ref(false);
const tplSaving = ref(false);
const tplForm = reactive({
  template_id: "",
  name: "",
  category: "general",
  prompt: "",
  negative_prompt: "",
  aspect_ratio: "1:1",
  resolution: "1K",
  tagsText: "",
});

// Template render preview modal
const renderModalOpen = ref(false);
const renderTarget = ref<PromptTemplate | null>(null);
const renderUserPrompt = ref("穿着毛衣在窗边喝热可可的小猫");
const renderBusy = ref(false);
const renderResult = ref<{ prompt?: string; negative_prompt?: string; aspect_ratio?: string; resolution?: string } | null>(null);

// ---------- Limits state ----------
const limitsData = ref<LimitsPayload | null>(null);
const policyUnlocked = ref(false);
const policySaving = ref(false);
const policyBaseline = ref<Record<string, unknown>>({});
const policyDraft = reactive({
  group_limit_mode: "none" as "none" | "whitelist" | "blacklist",
  group_limit_list: [] as string[],
  global_enabled: false,
  global_period: 60,
  global_max: 20,
  default_enabled: false,
  default_period: 60,
  default_max: 5,
});
const groupChipInput = ref("");

const ruleDrawerOpen = ref(false);
const ruleSaving = ref(false);
const ruleForm = reactive({
  rule_id: "",
  scope_type: "group" as "global" | "group" | "user",
  scope_id: "",
  daily_limit: 20,
  period_seconds: 60,
  max_requests: 3,
  enabled: true,
  note: "",
});

const POLICY_LABELS: Record<string, string> = {
  group_limit_mode: "群名单模式",
  group_limit_list: "群名单列表",
  global_enabled: "全局限流开关",
  global_period: "全局窗口(秒)",
  global_max: "全局最大次数",
  default_enabled: "单会话默认限流",
  default_period: "默认窗口(秒)",
  default_max: "默认最大次数",
};

const SCOPE_LABELS: Record<string, string> = {
  global: "全局",
  group: "群聊",
  user: "用户",
};

const policyDiffs = computed(() => computeConfigDiff(policyBaseline.value, policyDraft, POLICY_LABELS));
const tplCategories = computed(() =>
  Array.from(new Set(templates.value.map((t) => t.category).filter((c): c is string => Boolean(c)))),
);

function parseTags(raw: string): string[] {
  return raw.split(/[,，]+/).map((s) => s.trim()).filter(Boolean);
}

async function loadTemplates() {
  loading.value = true;
  try {
    const res = await apiGet<{ items?: PromptTemplate[] }>(`${props.apiPrefix}/templates`, {
      q: tplQuery.value.trim() || undefined,
      category: tplCategory.value || undefined,
    });
    templates.value = res?.items ?? [];
  } catch (err) {
    pushToast(`加载提示词模板失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    loading.value = false;
  }
}

function openTplDrawer(t?: PromptTemplate) {
  tplForm.template_id = t?.template_id || "";
  tplForm.name = t?.name || "";
  tplForm.category = t?.category || "general";
  tplForm.prompt = t?.prompt || "{prompt}";
  tplForm.negative_prompt = t?.negative_prompt || "";
  tplForm.aspect_ratio = t?.aspect_ratio || "1:1";
  tplForm.resolution = t?.resolution || "1K";
  tplForm.tagsText = (t?.tags || []).join(", ");
  tplDrawerOpen.value = true;
}

async function saveTemplate() {
  if (!tplForm.name.trim() || !tplForm.prompt.trim()) {
    pushToast("请填写模板名称和提示词正文", "error");
    return;
  }
  tplSaving.value = true;
  try {
    await apiPost(`${props.apiPrefix}/templates`, {
      action: "upsert",
      template_id: tplForm.template_id || undefined,
      name: tplForm.name.trim(),
      category: tplForm.category.trim() || "general",
      prompt: tplForm.prompt.trim(),
      negative_prompt: tplForm.negative_prompt.trim(),
      aspect_ratio: tplForm.aspect_ratio,
      resolution: tplForm.resolution,
      tags: parseTags(tplForm.tagsText),
    });
    void logAudit("visual", "upsert_template", { name: tplForm.name.trim() });
    tplDrawerOpen.value = false;
    pushToast("提示词模板已保存", "success");
    await loadTemplates();
    emit("changed");
  } catch (err) {
    pushToast(`保存模板失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    tplSaving.value = false;
  }
}

async function deleteTemplate(t: PromptTemplate) {
  const ok = await confirmAction({
    title: "删除提示词模板",
    target: `${t.name} (${t.template_id})`,
    message: `确定永久删除模板「${t.name}」吗？`,
    confirmLabel: "确认删除",
    danger: true,
  });
  if (!ok) return;
  try {
    await apiPost(`${props.apiPrefix}/templates`, { action: "delete", template_id: t.template_id });
    void logAudit("visual", "delete_template", { template_id: t.template_id });
    pushToast(`已删除模板「${t.name}」`, "success");
    await loadTemplates();
    emit("changed");
  } catch (err) {
    pushToast(`删除模板失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

function openRenderModal(t: PromptTemplate) {
  renderTarget.value = t;
  renderResult.value = null;
  renderModalOpen.value = true;
  void runTemplateRender();
}

async function runTemplateRender() {
  if (!renderTarget.value) return;
  renderBusy.value = true;
  try {
    const res = await apiPost<{ rendered?: typeof renderResult.value }>(`${props.apiPrefix}/templates`, {
      action: "render",
      template_id: renderTarget.value.template_id,
      user_prompt: renderUserPrompt.value.trim(),
    });
    renderResult.value = res?.rendered ?? null;
  } catch (err) {
    pushToast(`渲染预览失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    renderBusy.value = false;
  }
}

function syncPolicyFromLimits(d: LimitsPayload) {
  const snap = {
    group_limit_mode: d.group_limit_mode || "none",
    group_limit_list: [...(d.group_limit_list || [])],
    global_enabled: Boolean(d.global_rate_limit?.enabled),
    global_period: Number(d.global_rate_limit?.period_seconds ?? 60),
    global_max: Number(d.global_rate_limit?.max_requests ?? 20),
    default_enabled: Boolean(d.default_rate_limit?.enabled),
    default_period: Number(d.default_rate_limit?.period_seconds ?? 60),
    default_max: Number(d.default_rate_limit?.max_requests ?? 5),
  };
  policyBaseline.value = JSON.parse(JSON.stringify(snap));
  Object.assign(policyDraft, JSON.parse(JSON.stringify(snap)));
}

async function loadLimits() {
  loading.value = true;
  try {
    const res = await apiGet<LimitsPayload>(`${props.apiPrefix}/limits`);
    limitsData.value = res;
    syncPolicyFromLimits(res);
    policyUnlocked.value = false;
  } catch (err) {
    pushToast(`加载限流配额失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    loading.value = false;
  }
}

function cancelPolicy() {
  Object.assign(policyDraft, JSON.parse(JSON.stringify(policyBaseline.value)));
  policyUnlocked.value = false;
}

function addGroupChip() {
  const clean = groupChipInput.value.trim();
  if (!clean) return;
  if (!policyDraft.group_limit_list.includes(clean)) {
    policyDraft.group_limit_list = [...policyDraft.group_limit_list, clean];
  }
  groupChipInput.value = "";
}

function removeGroupChip(g: string) {
  policyDraft.group_limit_list = policyDraft.group_limit_list.filter((x) => x !== g);
}

async function savePolicy() {
  policySaving.value = true;
  try {
    const res = await apiPost<LimitsPayload>(`${props.apiPrefix}/limits`, {
      action: "update_policy",
      group_limit_mode: policyDraft.group_limit_mode,
      group_limit_list: policyDraft.group_limit_list,
      global_rate_limit: {
        enabled: policyDraft.global_enabled,
        period_seconds: Number(policyDraft.global_period),
        max_requests: Number(policyDraft.global_max),
      },
      default_rate_limit: {
        enabled: policyDraft.default_enabled,
        period_seconds: Number(policyDraft.default_period),
        max_requests: Number(policyDraft.default_max),
      },
    });
    void logAudit("visual", "update_quota_policy", { changed: policyDiffs.value.length });
    limitsData.value = res;
    syncPolicyFromLimits(res);
    policyUnlocked.value = false;
    pushToast("全局限流与群名单策略已保存并重新锁定", "success");
  } catch (err) {
    pushToast(`保存限流策略失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    policySaving.value = false;
  }
}

function openRuleDrawer(r?: QuotaRule) {
  ruleForm.rule_id = r?.rule_id || "";
  ruleForm.scope_type = (r?.scope_type as "global" | "group" | "user") || "group";
  ruleForm.scope_id = r?.scope_id || "";
  ruleForm.daily_limit = r?.daily_limit ?? 20;
  ruleForm.period_seconds = r?.period_seconds ?? 60;
  ruleForm.max_requests = r?.max_requests ?? 3;
  ruleForm.enabled = r?.enabled !== false;
  ruleForm.note = r?.note || "";
  ruleDrawerOpen.value = true;
}

async function saveRule() {
  if (ruleForm.scope_type !== "global" && !ruleForm.scope_id.trim()) {
    pushToast("非全局配额规则必须填写目标群号或用户 ID（scope_id）", "error");
    return;
  }
  ruleSaving.value = true;
  try {
    const res = await apiPost<LimitsPayload>(`${props.apiPrefix}/limits`, {
      action: "upsert_rule",
      rule_id: ruleForm.rule_id || undefined,
      scope_type: ruleForm.scope_type,
      scope_id: ruleForm.scope_id.trim(),
      daily_limit: Number(ruleForm.daily_limit),
      period_seconds: Number(ruleForm.period_seconds),
      max_requests: Number(ruleForm.max_requests),
      enabled: ruleForm.enabled,
      note: ruleForm.note.trim(),
    });
    void logAudit("visual", "upsert_quota_rule", { scope: `${ruleForm.scope_type}:${ruleForm.scope_id}` });
    limitsData.value = res;
    ruleDrawerOpen.value = false;
    pushToast("配额规则已保存", "success");
    emit("changed");
  } catch (err) {
    pushToast(`保存规则失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    ruleSaving.value = false;
  }
}

async function deleteRule(r: QuotaRule) {
  const ok = await confirmAction({
    title: "删除配额限流规则",
    target: `${SCOPE_LABELS[r.scope_type] || r.scope_type} · ${r.scope_id || "全局"}`,
    message: "确定删除这条生图配额规则吗？",
    confirmLabel: "确认删除",
    danger: true,
  });
  if (!ok) return;
  try {
    const res = await apiPost<LimitsPayload>(`${props.apiPrefix}/limits`, {
      action: "delete_rule",
      rule_id: r.rule_id,
    });
    void logAudit("visual", "delete_quota_rule", { rule_id: r.rule_id });
    limitsData.value = res;
    pushToast("已删除配额规则", "success");
    emit("changed");
  } catch (err) {
    pushToast(`删除规则失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function resetUsage(scopeId?: string) {
  const ok = await confirmAction({
    title: scopeId ? `重置 ${scopeId} 生图用量计数` : "重置全部生图配额用量计数",
    target: scopeId || "全部群聊与用户",
    message: "确定清空当前周期内的生图调用计数吗？清空后受限对象将立即恢复额度。",
    confirmLabel: "确认重置用量",
    danger: true,
    highDanger: !scopeId,
  });
  if (!ok) return;
  try {
    const res = await apiPost<LimitsPayload>(`${props.apiPrefix}/limits`, {
      action: "reset_usage",
      scope_id: scopeId || undefined,
    });
    void logAudit("visual", "reset_quota_usage", { scope_id: scopeId || "all" });
    limitsData.value = res;
    pushToast("生图用量计数已重置", "success");
  } catch (err) {
    pushToast(`重置用量失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

const GOVERNANCE_GUARD_ID = "visual-governance-limits";

async function selectSection(next: "templates" | "limits") {
  if (next === section.value) return;
  const ok = await confirmDiscardDirty("切换治理区块");
  if (!ok) return;
  if (section.value === "limits" && policyUnlocked.value) {
    cancelPolicy();
  }
  section.value = next;
}

onMounted(async () => {
  registerDirtyGuard(GOVERNANCE_GUARD_ID, () => policyUnlocked.value && policyDiffs.value.length > 0);
  await Promise.all([loadTemplates(), loadLimits()]);
});

onUnmounted(() => {
  unregisterDirtyGuard(GOVERNANCE_GUARD_ID);
});
</script>

<template>
  <div class="stack">
    <div class="row-between" style="flex-wrap: wrap; gap: 10px">
      <div class="chip-bar">
        <button class="chip" :class="{ active: section === 'templates' }" @click="selectSection('templates')">
          <AppIcon name="wand" :size="13" />
          <span>提示词模板库（{{ templates.length }}）</span>
        </button>
        <button class="chip" :class="{ active: section === 'limits' }" @click="selectSection('limits')">
          <AppIcon name="shield" :size="13" />
          <span>配额与限流治理（{{ limitsData?.rules?.length ?? 0 }}）</span>
        </button>
      </div>
      <div class="row">
        <button v-if="section === 'templates'" type="button" class="btn btn-sm btn-primary" @click="openTplDrawer()">
          <AppIcon name="sparkles" :size="13" /> 新建提示词模板
        </button>
        <button v-else type="button" class="btn btn-sm btn-primary" @click="openRuleDrawer()">
          <AppIcon name="sparkles" :size="13" /> 新增配额规则
        </button>
      </div>
    </div>

    <!-- 1. Prompt Templates Library -->
    <section v-if="section === 'templates'" class="card stack">
      <div class="row-between" style="flex-wrap: wrap; gap: 10px">
        <div>
          <div class="eyebrow">PROMPT TEMPLATES LIBRARY</div>
          <h3 class="card-title" style="margin-top: 2px">多模态生图提示词模板库</h3>
          <p class="card-desc">管理可复用的画风、四宫格表情、明信片与头像模板；支持 <code>{prompt}</code> 占位符与一键渲染预览。</p>
        </div>
        <form class="row" @submit.prevent="loadTemplates">
          <input v-model="tplQuery" class="input" style="width: 190px; padding: 6px 10px" placeholder="搜索模板名称/标签..." />
          <select v-model="tplCategory" class="select" style="width: 120px; padding: 6px 10px" @change="loadTemplates">
            <option value="">全部分类</option>
            <option v-for="c in tplCategories" :key="c" :value="c">{{ c }}</option>
          </select>
          <button type="submit" class="btn btn-sm">筛选</button>
        </form>
      </div>

      <div v-if="templates.length" class="grid-2" style="gap: 12px">
        <article v-for="t in templates" :key="t.template_id" class="card-subtle stack" style="gap: 8px">
          <div class="row-between" style="align-items: flex-start; gap: 8px">
            <div class="row" style="flex-wrap: wrap; gap: 6px">
              <strong style="font-size: 14.5px">{{ t.name }}</strong>
              <span class="badge" :class="t.is_builtin ? 'badge-accent' : 'badge-info'">
                {{ t.is_builtin ? "内置精选" : "自定义" }}
              </span>
              <span v-if="t.category" class="badge">{{ t.category }}</span>
              <span class="badge mono">{{ t.aspect_ratio || "1:1" }} · {{ t.resolution || "1K" }}</span>
              <span class="badge mono muted">使用 ×{{ t.use_count ?? 0 }}</span>
            </div>
            <div class="row" style="flex-shrink: 0">
              <button type="button" class="btn btn-sm" @click="openRenderModal(t)">试渲染</button>
              <button type="button" class="btn btn-sm" @click="openTplDrawer(t)">编辑</button>
              <button
                v-if="!t.is_builtin"
                type="button"
                class="btn btn-sm btn-danger"
                @click="deleteTemplate(t)"
              >
                <AppIcon name="trash" :size="12" />
              </button>
            </div>
          </div>

          <pre
            class="mono muted"
            style="margin: 0; font-size: 11.5px; white-space: pre-wrap; background: var(--ds-surface); padding: 8px 10px; border-radius: var(--ds-radius-xs); border: 1px solid var(--ds-border)"
          >{{ t.prompt }}</pre>

          <div v-if="t.tags?.length" class="row" style="gap: 5px; flex-wrap: wrap">
            <span v-for="tag in t.tags" :key="tag" class="badge">{{ tag }}</span>
          </div>
        </article>
      </div>
      <div v-else class="empty-state">
        <AppIcon name="wand" :size="24" />
        <span>当前筛选下暂无提示词模板。</span>
      </div>
    </section>

    <!-- 2. Quota & Rate Limits Governance -->
    <div v-else class="stack">
      <!-- Live Usage Summary Strip -->
      <div class="kpi-strip">
        <div class="kpi-cell">
          <div class="kpi-cell-label"><span>今日总生图次数</span><AppIcon name="wand" :size="14" /></div>
          <div class="kpi-cell-value">{{ limitsData?.usage?.today_total ?? 0 }}</div>
          <div class="kpi-cell-sub">实时拦截超额请求</div>
        </div>
        <div class="kpi-cell">
          <div class="kpi-cell-label"><span>当前窗口调用</span><AppIcon name="clock" :size="14" /></div>
          <div class="kpi-cell-value">{{ limitsData?.usage?.recent_window_total ?? 0 }}</div>
          <div class="kpi-cell-sub">滑动时间窗口统计</div>
        </div>
        <div class="kpi-cell">
          <div class="kpi-cell-label"><span>生效配额规则</span><AppIcon name="shield" :size="14" /></div>
          <div class="kpi-cell-value">{{ limitsData?.rules?.filter((r) => r.enabled).length ?? 0 }}</div>
          <div class="kpi-cell-sub">总规则 {{ limitsData?.rules?.length ?? 0 }} 条</div>
        </div>
        <div class="kpi-cell">
          <div class="kpi-cell-label"><span>群名单模式</span><AppIcon name="users" :size="14" /></div>
          <div class="kpi-cell-value" style="font-size: 18px">{{ limitsData?.group_limit_mode || "none" }}</div>
          <div class="kpi-cell-sub">全局速率与黑白名单访问控制</div>
        </div>
      </div>

      <!-- Safety-Locked Global Rate Limit & Group Whitelist/Blacklist Policy -->
      <section class="card stack">
        <div class="row-between" style="flex-wrap: wrap; gap: 8px">
          <div>
            <div class="eyebrow">GLOBAL RATE LIMIT &amp; ACCESS POLICY</div>
            <h3 class="card-title" style="margin-top: 2px">全局速率限制与群黑白名单策略</h3>
          </div>
          <button type="button" class="btn btn-sm btn-danger" @click="resetUsage()">
            <AppIcon name="undo" :size="13" /> 清空全部用量计数
          </button>
        </div>

        <SafetyLockBar
          :unlocked="policyUnlocked"
          :diffs="policyDiffs"
          :saving="policySaving"
          @unlock="policyUnlocked = true"
          @cancel="cancelPolicy"
          @save="savePolicy"
        />

        <fieldset :disabled="!policyUnlocked" class="safety-fieldset">
          <div class="stack" style="gap: 12px">
            <div class="grid-2">
              <label class="field">
                <span class="field-label">生图群权限名单模式</span>
                <select v-model="policyDraft.group_limit_mode" class="select">
                  <option value="none">不限制（none）</option>
                  <option value="whitelist">仅允许白名单群（whitelist）</option>
                  <option value="blacklist">禁止黑名单群（blacklist）</option>
                </select>
              </label>

              <div class="field">
                <span class="field-label">名单群号列表（{{ policyDraft.group_limit_list.length }}）</span>
                <div class="row">
                  <input
                    v-model="groupChipInput"
                    class="input mono"
                    placeholder="输入群号添加..."
                    @keydown.enter.prevent="addGroupChip"
                  />
                  <button type="button" class="btn btn-sm" @click="addGroupChip">添加</button>
                </div>
                <div v-if="policyDraft.group_limit_list.length" class="row" style="flex-wrap: wrap; gap: 5px; margin-top: 4px">
                  <span v-for="g in policyDraft.group_limit_list" :key="g" class="badge badge-info mono">
                    {{ g }}
                    <button type="button" class="tag-chip-remove" @click="removeGroupChip(g)">×</button>
                  </span>
                </div>
              </div>
            </div>

            <div class="grid-2">
              <div class="card-subtle stack" style="gap: 8px">
                <label class="switch-row" style="border: 0; padding: 0; background: transparent">
                  <span class="field-label">全局速率限制</span>
                  <span class="switch-control">
                    <input v-model="policyDraft.global_enabled" type="checkbox" />
                    <span class="switch-track"><span class="switch-thumb" /></span>
                  </span>
                </label>
                <div class="grid-2">
                  <label class="field">
                    <span class="field-hint">时间窗口（秒）</span>
                    <input v-model.number="policyDraft.global_period" type="number" step="1" min="1" class="input" />
                  </label>
                  <label class="field">
                    <span class="field-hint">最大生图次数</span>
                    <input v-model.number="policyDraft.global_max" type="number" step="1" min="1" class="input" />
                  </label>
                </div>
              </div>

              <div class="card-subtle stack" style="gap: 8px">
                <label class="switch-row" style="border: 0; padding: 0; background: transparent">
                  <span class="field-label">单会话默认速率限制</span>
                  <span class="switch-control">
                    <input v-model="policyDraft.default_enabled" type="checkbox" />
                    <span class="switch-track"><span class="switch-thumb" /></span>
                  </span>
                </label>
                <div class="grid-2">
                  <label class="field">
                    <span class="field-hint">时间窗口（秒）</span>
                    <input v-model.number="policyDraft.default_period" type="number" step="1" min="1" class="input" />
                  </label>
                  <label class="field">
                    <span class="field-hint">最大生图次数</span>
                    <input v-model.number="policyDraft.default_max" type="number" step="1" min="1" class="input" />
                  </label>
                </div>
              </div>
            </div>
          </div>
        </fieldset>
      </section>

      <!-- Per-Group / Per-User Quota Rules + Today's Usage -->
      <div class="grid-2" style="align-items: start">
        <section class="card stack">
          <div class="row-between">
            <h3 class="card-title">精细化配额规则（{{ limitsData?.rules?.length ?? 0 }}）</h3>
          </div>
          <div v-if="limitsData?.rules?.length" class="stack" style="gap: 8px">
            <article v-for="r in limitsData.rules" :key="r.rule_id" class="card-subtle row-between" style="flex-wrap: wrap; gap: 8px">
              <div>
                <div class="row" style="gap: 6px">
                  <span class="badge badge-info">{{ SCOPE_LABELS[r.scope_type] || r.scope_type }}</span>
                  <strong class="mono">{{ r.scope_id || "全局默认" }}</strong>
                  <span class="badge" :class="r.enabled ? 'badge-accent' : 'badge-warn'">
                    {{ r.enabled ? "启用" : "停用" }}
                  </span>
                </div>
                <div class="mono muted" style="font-size: 11.5px; margin-top: 4px">
                  每日上限 {{ r.daily_limit }} 次 · 窗口 {{ r.max_requests }} 次 / {{ r.period_seconds }}s
                  <template v-if="r.note"> · {{ r.note }}</template>
                </div>
              </div>
              <div class="row">
                <button type="button" class="btn btn-sm" @click="openRuleDrawer(r)">编辑</button>
                <button type="button" class="btn btn-sm btn-danger" @click="deleteRule(r)">
                  <AppIcon name="trash" :size="12" />
                </button>
              </div>
            </article>
          </div>
          <div v-else class="empty-state">暂未配置分群或分用户配额规则。</div>
        </section>

        <section class="card stack">
          <h3 class="card-title">今日实时用量明细</h3>
          <div v-if="limitsData?.usage?.today_by_scope?.length" class="stack" style="gap: 8px">
            <article
              v-for="(u, idx) in limitsData.usage.today_by_scope"
              :key="idx"
              class="card-subtle row-between"
            >
              <div class="row" style="gap: 6px">
                <span class="badge">{{ SCOPE_LABELS[u.scope_type] || u.scope_type }}</span>
                <strong class="mono">{{ u.scope_id }}</strong>
              </div>
              <div class="row">
                <span class="badge badge-terracotta mono">今日 {{ u.count }} 次</span>
                <button type="button" class="btn btn-sm btn-ghost" @click="resetUsage(u.scope_id)">清零</button>
              </div>
            </article>
          </div>
          <div v-else class="empty-state">今日暂无生图配额消耗记录。</div>
        </section>
      </div>
    </div>

    <!-- Template Editor Drawer -->
    <BaseDrawer
      :open="tplDrawerOpen"
      :title="tplForm.template_id ? '编辑提示词模板' : '新建提示词模板'"
      subtitle="在提示词中使用 {prompt} 占位符注入用户描述。"
      @close="tplDrawerOpen = false"
    >
      <div class="stack" style="gap: 12px">
        <div class="grid-2">
          <label class="field">
            <span class="field-label">模板名称</span>
            <input v-model="tplForm.name" class="input" placeholder="如：水彩明信片风格" />
          </label>
          <label class="field">
            <span class="field-label">分类</span>
            <input v-model="tplForm.category" class="input" placeholder="general / sticker / portrait" />
          </label>
        </div>
        <div class="grid-2">
          <label class="field">
            <span class="field-label">默认画幅</span>
            <select v-model="tplForm.aspect_ratio" class="select">
              <option value="1:1">1:1 方图</option>
              <option value="16:9">16:9 横屏</option>
              <option value="9:16">9:16 竖屏</option>
              <option value="4:3">4:3 风景</option>
              <option value="3:4">3:4 肖像</option>
              <option value="3:2">3:2 相机横幅</option>
              <option value="2:3">2:3 海报竖幅</option>
              <option value="4:5">4:5 社媒竖图</option>
              <option value="5:4">5:4 画幅横图</option>
            </select>
          </label>
          <label class="field">
            <span class="field-label">默认分辨率</span>
            <select v-model="tplForm.resolution" class="select">
              <option value="1K">1K</option>
              <option value="2K">2K</option>
              <option value="4K">4K</option>
            </select>
          </label>
        </div>
        <label class="field">
          <span class="field-label">提示词模板（含 {prompt}）</span>
          <textarea v-model="tplForm.prompt" class="textarea mono" rows="5" />
        </label>
        <label class="field">
          <span class="field-label">负向提示词（可选）</span>
          <input v-model="tplForm.negative_prompt" class="input" />
        </label>
        <label class="field">
          <span class="field-label">标签（逗号分隔）</span>
          <input v-model="tplForm.tagsText" class="input" />
        </label>
      </div>
      <template #footer>
        <button type="button" class="btn" @click="tplDrawerOpen = false">取消</button>
        <button type="button" class="btn btn-primary" :disabled="tplSaving" @click="saveTemplate">
          {{ tplSaving ? "保存中..." : "保存模板" }}
        </button>
      </template>
    </BaseDrawer>

    <!-- Template Render Preview Modal -->
    <BaseModal
      :open="renderModalOpen"
      :title="`模板渲染预览：${renderTarget?.name || ''}`"
      @close="renderModalOpen = false"
    >
      <div class="stack" style="gap: 10px">
        <form class="row" @submit.prevent="runTemplateRender">
          <input v-model="renderUserPrompt" class="input" style="flex: 1" placeholder="输入测试画面描述..." />
          <button type="submit" class="btn btn-sm btn-primary" :disabled="renderBusy">重新渲染</button>
        </form>
        <div v-if="renderResult" class="stack" style="gap: 8px">
          <div class="row">
            <span class="badge badge-accent mono">{{ renderResult.aspect_ratio }}</span>
            <span class="badge badge-info mono">{{ renderResult.resolution }}</span>
          </div>
          <pre class="diff-pane is-after" style="margin: 0">{{ renderResult.prompt }}</pre>
          <div v-if="renderResult.negative_prompt" class="muted mono" style="font-size: 11.5px">
            Negative: {{ renderResult.negative_prompt }}
          </div>
        </div>
      </div>
    </BaseModal>

    <!-- Quota Rule Drawer -->
    <BaseDrawer
      :open="ruleDrawerOpen"
      :title="ruleForm.rule_id ? '编辑配额规则' : '新增配额规则'"
      @close="ruleDrawerOpen = false"
    >
      <div class="stack" style="gap: 12px">
        <div class="grid-2">
          <label class="field">
            <span class="field-label">作用范围</span>
            <select v-model="ruleForm.scope_type" class="select">
              <option value="group">指定群聊 (group)</option>
              <option value="user">指定用户 (user)</option>
              <option value="global">全局 (global)</option>
            </select>
          </label>
          <label class="field">
            <span class="field-label">目标群号 / 用户 ID</span>
            <input v-model="ruleForm.scope_id" class="input mono" placeholder="global 时可留空" />
          </label>
        </div>
        <div class="grid-3">
          <label class="field">
            <span class="field-label">每日上限</span>
            <input v-model.number="ruleForm.daily_limit" type="number" step="1" min="0" class="input" />
          </label>
          <label class="field">
            <span class="field-label">窗口秒数</span>
            <input v-model.number="ruleForm.period_seconds" type="number" step="1" min="1" class="input" />
          </label>
          <label class="field">
            <span class="field-label">窗口最大次</span>
            <input v-model.number="ruleForm.max_requests" type="number" step="1" min="1" class="input" />
          </label>
        </div>
        <label class="field">
          <span class="field-label">规则备注</span>
          <input v-model="ruleForm.note" class="input" placeholder="如：核心画图群放宽额度" />
        </label>
        <label class="switch-row">
          <span style="font-size: 13px; font-weight: 600">启用此规则</span>
          <span class="switch-control">
            <input v-model="ruleForm.enabled" type="checkbox" />
            <span class="switch-track"><span class="switch-thumb" /></span>
          </span>
        </label>
      </div>
      <template #footer>
        <button type="button" class="btn" @click="ruleDrawerOpen = false">取消</button>
        <button type="button" class="btn btn-primary" :disabled="ruleSaving" @click="saveRule">
          {{ ruleSaving ? "保存中..." : "保存规则" }}
        </button>
      </template>
    </BaseDrawer>
  </div>
</template>
