<script setup lang="ts">
import { computed, onMounted, reactive, ref } from "vue";
import { apiGet, apiPost } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import { logAudit } from "@/composables/useSafety";
import {
  getImageProviderPreset,
  IMAGE_PROVIDER_PRESETS,
  resolveImageModelForProvider,
} from "@/composables/visualProtocols";
import AppIcon from "@/components/AppIcon.vue";
import ImageLightbox from "@/components/ImageLightbox.vue";
import { openSettings } from "@/composables/consoleNavigation";
import { checkLabel, type CharacterCheck, type CheckCapability } from "./characterCheck";

interface CharacterProfile {
  key: string;
  name: string;
  appearance?: string;
  style?: string;
  references?: string[];
  isolate_references?: boolean;
  reference_stickers?: Array<{ sticker_id: string; description?: string }>;
}

interface ImageJob {
  job_id: string;
  mode: string;
  status: string;
  prompt: string;
  character_key?: string;
  provider_id?: string;
  aspect_ratio?: string;
  resolution?: string;
  output_paths?: string[];
  check_result?: CharacterCheck | null;
  retryable?: boolean;
  retry_reason?: string;
  error?: string;
}

interface MediaPref {
  scope_key: string;
  persona_id?: string;
  frequency: string;
  allow_stickers?: boolean;
  allow_generation?: boolean;
  auto_collect?: boolean;
  cooldown_seconds?: number;
  preferred_character?: string;
}

const props = defineProps<{
  apiPrefix: string;
  mode: "characters" | "studio";
}>();

const emit = defineEmits<{ changed: [] }>();

const loading = ref(false);
const characters = ref<CharacterProfile[]>([]);
const jobs = ref<ImageJob[]>([]);
const jobPreviews = reactive<Record<string, string>>({});
const prefs = ref<MediaPref[]>([]);
const lightbox = reactive({ open: false, src: "", title: "" });

// Character forms
const charForm = reactive({
  key: "",
  name: "",
  appearance: "",
  style: "",
  references: "",
  isolate_references: false,
});
const attachForm = reactive({ key: "", sticker_id: "" });
const checkForm = reactive({ key: "", job_id: "", sticker_id: "", prompt: "" });
const checkResult = ref<CharacterCheck | null>(null);
const checkCapability = ref<CheckCapability | null>(null);
const checkUnsupported = computed(() => checkCapability.value?.state === "unsupported");

// Generation form
const genForm = reactive({
  mode: "generate",
  prompt: "",
  character_key: "",
  reference_ids: "",
  aspect_ratio: "1:1",
  resolution: "1K",
  provider: "",
  model: "",
  run_character_check: false,
});

// Media Preference form
const prefForm = reactive({
  scope_key: "",
  persona_id: "",
  frequency: "auto",
  allow_stickers: true,
  allow_generation: true,
  auto_collect: false,
  cooldown_seconds: 120,
  preferred_character: "",
});

const JOB_STATUS_LABELS: Record<string, string> = {
  queued: "排队中",
  running: "生成中",
  completed: "已完成",
  failed: "失败",
};

const selectedGenPreset = computed(() => getImageProviderPreset(genForm.provider));

function jobProviderLabel(providerId?: string): string {
  if (!providerId) return "builtin";
  const cleaned = providerId.replace(/^builtin:/i, "");
  const preset = getImageProviderPreset(cleaned);
  return preset ? preset.shortLabel : providerId;
}

function parseList(raw: string): string[] {
  return raw.split(/[,，]+/).map((s) => s.trim()).filter(Boolean);
}

async function loadCharacters() {
  loading.value = true;
  try {
    const res = await apiGet<{ items?: CharacterProfile[] }>(`${props.apiPrefix}/characters`);
    characters.value = res?.items ?? [];
    if (!attachForm.key && characters.value.length) attachForm.key = characters.value[0].key;
    if (!checkForm.key && characters.value.length) checkForm.key = characters.value[0].key;
  } catch (err) {
    pushToast(`加载角色档案失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    loading.value = false;
  }
}

async function saveCharacter() {
  if (!charForm.key.trim() || !charForm.name.trim()) return;
  try {
    await apiPost(`${props.apiPrefix}/characters`, {
      key: charForm.key.trim(),
      name: charForm.name.trim(),
      appearance: charForm.appearance.trim(),
      style: charForm.style.trim(),
      references: parseList(charForm.references),
      isolate_references: charForm.isolate_references,
    });
    charForm.key = "";
    charForm.name = "";
    charForm.appearance = "";
    charForm.style = "";
    charForm.references = "";
    pushToast("已保存角色档案", "success");
    await loadCharacters();
    emit("changed");
  } catch (err) {
    pushToast(`保存失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function deleteCharacter(key: string) {
  const ok = await confirmAction({
    title: "删除角色参考档案",
    target: key,
    message: `确定删除角色档案「${key}」吗？只有原先公开且已解除全部隔离的图片会恢复公开。无法确认原范围的图片会继续隔离。`,
    confirmLabel: "确认删除",
    danger: true,
  });
  if (!ok) return;
  try {
    await apiPost(`${props.apiPrefix}/characters/delete`, { key, restore_references: true });
    void logAudit("visual", "delete_character", { key });
    pushToast(`已删除角色档案 ${key}`, "success");
    await loadCharacters();
    emit("changed");
  } catch (err) {
    pushToast(`删除失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function mutateCharRef(key: string, action: "attach" | "detach", stickerId: string) {
  if (!key || !stickerId.trim()) return;
  try {
    await apiPost(`${props.apiPrefix}/characters/references`, {
      key,
      action,
      sticker_ids: [stickerId.trim()],
    });
    attachForm.sticker_id = "";
    pushToast(action === "attach" ? "已绑定参考表情" : "已解绑参考表情", "success");
    await loadCharacters();
  } catch (err) {
    pushToast(`操作失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

const checkingConsistency = ref(false);
const generating = ref(false);
const retryingJobId = ref("");
const savingJobId = ref("");
const savingPref = ref(false);

function onGenProviderChange() {
  genForm.model = resolveImageModelForProvider(genForm.provider, genForm.model);
}

async function runConsistencyCheck() {
  if (!checkForm.key || checkingConsistency.value || checkUnsupported.value) return;
  checkingConsistency.value = true;
  checkResult.value = null;
  try {
    const res = await apiPost<{ check_result?: CharacterCheck }>(
      `${props.apiPrefix}/characters/check`,
      {
        key: checkForm.key,
        job_id: checkForm.job_id.trim() || undefined,
        sticker_id: checkForm.sticker_id.trim() || undefined,
        prompt: checkForm.prompt.trim() || undefined,
      },
    );
    checkResult.value = res?.check_result ?? null;
    const label = checkLabel(checkResult.value);
    pushToast(label, label === "角色核对通过" ? "success" : "info");
  } catch (err) {
    pushToast(`检测失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    checkingConsistency.value = false;
  }
}

async function loadCheckCapability() {
  try {
    const res = await apiGet<{ character_check?: CheckCapability }>(`${props.apiPrefix}/config`);
    checkCapability.value = res?.character_check ?? null;
    if (checkUnsupported.value) genForm.run_character_check = false;
  } catch {
    checkCapability.value = null;
    pushToast("无法读取角色核对配置，请刷新后再试。", "error");
  }
}

async function loadStudioData() {
  loading.value = true;
  const failed: string[] = [];
  const safe = <T,>(label: string, p: Promise<T>, fallback: T) =>
    p.catch((err) => {
      failed.push(`${label}(${err instanceof Error ? err.message : String(err)})`);
      return fallback;
    });
  try {
    const [charRes, jobRes, prefRes] = await Promise.all([
      safe("角色档案", apiGet<{ items?: CharacterProfile[] }>(`${props.apiPrefix}/characters`), { items: [] }),
      safe("生图任务", apiGet<{ items?: ImageJob[] }>(`${props.apiPrefix}/jobs`, { limit: 20 }), { items: [] }),
      safe("媒体偏好", apiGet<{ items?: MediaPref[] }>(`${props.apiPrefix}/preferences`), { items: [] }),
      loadCheckCapability(),
    ]);
    characters.value = charRes?.items ?? [];
    jobs.value = jobRes?.items ?? [];
    prefs.value = prefRes?.items ?? [];
    if (failed.length) {
      pushToast(`部分工坊数据加载失败：${failed[0]}${failed.length > 1 ? ` 等 ${failed.length} 项` : ""}`, "error");
    }
    for (const j of jobs.value.slice(0, 8)) {
      if (j.status === "completed" && !jobPreviews[j.job_id]) {
        void loadJobPreview(j.job_id);
      }
    }
  } finally {
    loading.value = false;
  }
}

async function loadJobPreview(jobId: string) {
  try {
    const res = await apiGet<{ mime_type?: string; data_base64?: string }>(
      `${props.apiPrefix}/jobs/preview`,
      { job_id: jobId, index: 0 },
    );
    if (res?.data_base64) {
      jobPreviews[jobId] = `data:${res.mime_type || "image/png"};base64,${res.data_base64}`;
    }
  } catch {
    // ignore missing file
  }
}

async function submitGenJob() {
  if (!genForm.prompt.trim() || generating.value) return;
  generating.value = true;
  try {
    const effectiveModel =
      genForm.model.trim() || (genForm.provider ? getImageProviderPreset(genForm.provider)?.defaultModel : "") || undefined;
    const res = await apiPost<{ job?: ImageJob }>(`${props.apiPrefix}/generate`, {
      mode: genForm.mode,
      prompt: genForm.prompt.trim(),
      character_key: genForm.character_key || undefined,
      reference_ids: parseList(genForm.reference_ids),
      aspect_ratio: genForm.aspect_ratio,
      resolution: genForm.resolution,
      provider: genForm.provider.trim() || undefined,
      model: effectiveModel,
      run_character_check: genForm.run_character_check,
    });
    if (res.job) {
      jobs.value.unshift(res.job);
      if (res.job.status === "completed") {
        void loadJobPreview(res.job.job_id);
      }
    }
    genForm.prompt = "";
    pushToast(
      res.job?.status === "completed"
        ? "多模态生图完成，已加载预览"
        : res.job?.status === "failed"
          ? `生图任务失败：${res.job.error || "请检查接口配置"}`
          : "已提交多模态生图任务",
      res.job?.status === "failed" ? "error" : "success",
    );
    emit("changed");
  } catch (err) {
    pushToast(`生图失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    generating.value = false;
  }
}

async function retryJob(jobId: string) {
  if (retryingJobId.value) return;
  retryingJobId.value = jobId;
  try {
    await apiPost(`${props.apiPrefix}/jobs/retry`, { job_id: jobId, background: false });
    delete jobPreviews[jobId];
    pushToast("已重新执行生图任务", "success");
    await loadStudioData();
  } catch (err) {
    pushToast(`重试失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    retryingJobId.value = "";
  }
}

async function deleteJob(jobId: string) {
  const ok = await confirmAction({
    title: "删除生图任务记录",
    target: jobId,
    message: "确定删除这条生图任务记录吗？",
    confirmLabel: "确认删除",
    danger: true,
  });
  if (!ok) return;
  try {
    await apiPost(`${props.apiPrefix}/jobs/delete`, { job_id: jobId, remove_files: false });
    void logAudit("visual", "delete_image_job", { job_id: jobId });
    pushToast("已删除任务记录", "success");
    await loadStudioData();
  } catch (err) {
    pushToast(`删除失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function saveJobToStickers(job: ImageJob) {
  if (savingJobId.value) return;
  savingJobId.value = job.job_id;
  try {
    await apiPost(`${props.apiPrefix}/jobs/save`, {
      job_id: job.job_id,
      index: 0,
      description: job.prompt.slice(0, 60),
      character: job.character_key || "",
    });
    pushToast("已将生成图片收藏到表情包库", "success");
    emit("changed");
  } catch (err) {
    pushToast(`收藏失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    savingJobId.value = "";
  }
}

async function savePreference() {
  if (!prefForm.scope_key.trim() || savingPref.value) return;
  savingPref.value = true;
  try {
    await apiPost(`${props.apiPrefix}/preferences`, {
      ...prefForm,
      scope_key: prefForm.scope_key.trim(),
      persona_id: prefForm.persona_id.trim(),
    });
    pushToast("已保存群聊媒体偏好策略", "success");
    await loadStudioData();
  } catch (err) {
    pushToast(`保存策略失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    savingPref.value = false;
  }
}

async function deletePreference(p: MediaPref) {
  const ok = await confirmAction({
    title: "删除媒体偏好策略",
    target: p.scope_key,
    message: `确定删除 ${p.scope_key} 的媒体偏好策略吗？`,
    confirmLabel: "确认删除",
    danger: true,
  });
  if (!ok) return;
  try {
    await apiPost(`${props.apiPrefix}/preferences/delete`, {
      scope_key: p.scope_key,
      persona_id: p.persona_id || "",
    });
    void logAudit("visual", "delete_media_pref", { scope_key: p.scope_key });
    pushToast("已删除媒体策略", "success");
    await loadStudioData();
  } catch (err) {
    pushToast(`删除失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

onMounted(() => {
  if (props.mode === "characters") {
    void loadCharacters();
    void loadCheckCapability();
  } else void loadStudioData();
});
</script>

<template>
  <!-- Mode A: Character Profiles + Ref Attachment + VLM Consistency Tester -->
  <div v-if="mode === 'characters'" class="stack">
    <section class="card stack">
      <div class="card-header" style="margin-bottom: 0">
        <div>
          <h3 class="card-title">角色参考图档案（{{ characters.length }}）</h3>
          <p class="card-desc">管理角色外貌设定、参考表情绑定与参考隔离策略。</p>
        </div>
      </div>
      <div v-if="characters.length" class="grid-2">
        <article v-for="ch in characters" :key="ch.key" class="card-subtle stack" style="gap: 8px">
          <div class="row-between">
            <div class="row">
              <span class="avatar-sm">{{ (ch.name || ch.key || "?").slice(0, 1) }}</span>
              <div>
                <strong>{{ ch.name }}</strong>
                <div class="mono muted" style="font-size: 11px">{{ ch.key }}</div>
              </div>
            </div>
            <div class="row">
              <span v-if="ch.isolate_references" class="badge badge-warn">隔离参考</span>
              <button class="btn btn-sm btn-danger" @click="deleteCharacter(ch.key)">删除</button>
            </div>
          </div>
          <p v-if="ch.appearance" class="muted" style="margin: 0; font-size: 12.5px">{{ ch.appearance }}</p>
          <div class="row">
            <span v-if="ch.style" class="badge badge-terracotta">{{ ch.style }}</span>
            <span
              v-for="refId in ch.references || []"
              :key="refId"
              class="badge mono"
              style="cursor: pointer"
              title="点击解绑"
              @click="mutateCharRef(ch.key, 'detach', refId)"
            >
              {{ refId.slice(0, 10) }} ×
            </span>
          </div>
        </article>
      </div>
      <div v-else class="empty-state">暂无角色参考档案。</div>
    </section>

    <div class="grid-2" style="align-items: start">
      <section class="card stack">
        <h3 class="card-title">新增 / 更新角色档案</h3>
        <form class="stack" @submit.prevent="saveCharacter">
          <div class="grid-2">
            <input v-model="charForm.key" class="input" placeholder="角色键（如 anan）" required />
            <input v-model="charForm.name" class="input" placeholder="显示名称" required />
          </div>
          <textarea v-model="charForm.appearance" class="textarea" style="min-height: 68px" placeholder="外貌特征描述" />
          <div class="grid-2">
            <input v-model="charForm.style" class="input" placeholder="画风偏好" />
            <input v-model="charForm.references" class="input" placeholder="参考表情 ID（逗号分隔）" />
          </div>
          <label class="switch-row">
            <span style="font-size: 13px">隔离参考图（不参与普通群聊发表情搜索）</span>
            <span class="switch-control">
              <input v-model="charForm.isolate_references" type="checkbox" />
              <span class="switch-track"><span class="switch-thumb" /></span>
            </span>
          </label>
          <button type="submit" class="btn btn-primary">保存角色档案</button>
        </form>
      </section>

      <section class="card stack">
        <h3 class="card-title">绑定参考表情 &amp; VLM 一致性检测</h3>
        <div class="row">
          <select v-model="attachForm.key" class="select" style="width: 140px">
            <option v-for="c in characters" :key="c.key" :value="c.key">{{ c.name }}</option>
          </select>
          <input v-model="attachForm.sticker_id" class="input" style="flex: 1" placeholder="表情 sticker_id" />
          <button class="btn btn-sm btn-primary" @click="mutateCharRef(attachForm.key, 'attach', attachForm.sticker_id)">
            绑定
          </button>
        </div>

        <form class="stack" style="padding-top: 10px; border-top: 1px solid var(--ds-border)" @submit.prevent="runConsistencyCheck">
          <span class="field-label">角色外貌一致性测试</span>
          <p v-if="checkUnsupported" role="status" class="card-desc">{{ checkCapability?.message }}</p>
          <div class="grid-2">
            <select v-model="checkForm.key" class="select">
              <option v-for="c in characters" :key="c.key" :value="c.key">{{ c.name }}</option>
            </select>
            <input v-model="checkForm.job_id" class="input" placeholder="待检测 job_id（或填下方 sticker_id）" />
          </div>
          <input v-model="checkForm.sticker_id" class="input" placeholder="或填写 sticker_id" />
          <button type="submit" class="btn" :disabled="checkingConsistency || !checkForm.key || checkUnsupported">
            {{ checkingConsistency ? "VLM 检测中..." : "执行 VLM 一致性检测" }}
          </button>
        </form>
        <p v-if="checkResult" role="status">{{ checkLabel(checkResult) }}</p>
        <pre v-if="checkResult" class="diff-pane is-after" style="margin: 0">{{ JSON.stringify(checkResult, null, 2) }}</pre>
      </section>
    </div>
  </div>

  <!-- Mode B: Generation Studio, Job Gallery, Media Policies & Visual Config -->
  <div v-else class="stack">
    <div class="grid-2" style="align-items: start">
      <section class="card stack">
        <h3 class="card-title">多模态生图与图像编辑</h3>
        <form class="stack" @submit.prevent="submitGenJob">
          <div class="grid-2">
            <label class="field">
              <span class="field-label">创作模式</span>
              <select v-model="genForm.mode" class="select">
                <option value="generate">文生图</option>
                <option value="edit">图像编辑</option>
              </select>
            </label>
            <label class="field">
              <span class="field-label">绑定角色参考</span>
              <select v-model="genForm.character_key" class="select">
                <option value="">不绑定角色</option>
                <option v-for="c in characters" :key="c.key" :value="c.key">{{ c.name }}</option>
              </select>
            </label>
          </div>
          <div class="grid-3">
            <label class="field">
              <span class="field-label">画面比例</span>
              <select v-model="genForm.aspect_ratio" class="select">
                <option value="1:1">1:1</option>
                <option value="16:9">16:9</option>
                <option value="9:16">9:16</option>
                <option value="4:3">4:3</option>
                <option value="3:4">3:4</option>
                <option value="3:2">3:2</option>
                <option value="2:3">2:3</option>
                <option value="4:5">4:5</option>
                <option value="5:4">5:4</option>
              </select>
            </label>
            <label class="field">
              <span class="field-label">分辨率</span>
              <select v-model="genForm.resolution" class="select">
                <option value="1K">1K</option>
                <option value="2K">2K</option>
                <option value="4K">4K</option>
              </select>
            </label>
            <label class="field">
              <span class="field-label">参考表情 ID</span>
              <input v-model="genForm.reference_ids" class="input" placeholder="可选，逗号分隔" />
            </label>
          </div>
          <div class="grid-2">
            <label class="field">
              <span class="field-label">生图协议（单次覆盖）</span>
              <select v-model="genForm.provider" class="select" @change="onGenProviderChange">
                <option value="">跟随全局配置（默认）</option>
                <option v-for="p in IMAGE_PROVIDER_PRESETS" :key="p.id" :value="p.id">
                  {{ p.label }}
                </option>
              </select>
            </label>
            <label class="field">
              <span class="field-label">模型名称覆盖（可选）</span>
              <input
                v-model="genForm.model"
                class="input mono"
                :placeholder="
                  selectedGenPreset?.modelExamples
                    ? `如 ${selectedGenPreset.modelExamples}`
                    : '留空使用全局默认模型'
                "
              />
            </label>
          </div>
          <div v-if="selectedGenPreset" class="muted" style="font-size: 11.5px; margin-top: -4px">
            {{ selectedGenPreset.hint }}
            <template v-if="selectedGenPreset.defaultBase"> · 默认端点 <span class="mono">{{ selectedGenPreset.defaultBase }}</span></template>
            · 注意：单次协议覆盖仍复用全局配置的 API Key 与 Base URL，切换厂商前请在插件设置中核对凭据。
          </div>
          <label class="field">
            <span class="field-label">提示词 / 编辑说明</span>
            <textarea v-model="genForm.prompt" class="textarea" required />
          </label>
          <label class="switch-row">
            <span style="font-size: 13px">生成后自动执行角色一致性检测</span>
            <span class="switch-control">
              <input v-model="genForm.run_character_check" type="checkbox" :disabled="checkUnsupported" />
              <span class="switch-track"><span class="switch-thumb" /></span>
            </span>
          </label>
          <p v-if="checkUnsupported" role="status" class="card-desc">角色未核对。{{ checkCapability?.message }}</p>
          <button type="submit" class="btn btn-primary" :disabled="generating">
            <AppIcon name="wand" :size="14" />
            <span>{{ generating ? "正在同步生成图片（请勿重复点击）..." : "提交生成任务" }}</span>
          </button>
        </form>
      </section>

      <section class="card stack">
        <div class="row-between">
          <h3 class="card-title">生图任务画廊（{{ jobs.length }}）</h3>
          <button class="btn btn-sm" @click="loadStudioData">刷新</button>
        </div>
        <div v-if="jobs.length" class="stack" style="gap: 10px; max-height: 520px; overflow-y: auto">
          <article v-for="j in jobs" :key="j.job_id" class="card-subtle stack" style="gap: 8px">
            <div class="row-between">
              <div class="row">
                <span class="badge badge-info">{{ j.mode === "edit" ? "编辑" : "生图" }}</span>
                <span class="badge mono">{{ jobProviderLabel(j.provider_id) }}</span>
                <span
                  class="badge"
                  :class="j.status === 'completed' ? 'badge-accent' : j.status === 'failed' ? 'badge-danger' : 'badge-warn'"
                >
                  {{ JOB_STATUS_LABELS[j.status] || j.status }}
                </span>
              </div>
              <div class="row">
                <button
                  v-if="j.status === 'completed'"
                  class="btn btn-sm"
                  :disabled="savingJobId === j.job_id"
                  @click="saveJobToStickers(j)"
                >
                  {{ savingJobId === j.job_id ? "收藏中..." : "存为表情" }}
                </button>
                <button
                  class="btn btn-sm"
                  :disabled="Boolean(retryingJobId) || j.retryable === false || !['completed', 'failed'].includes(j.status)"
                  :title="j.retry_reason"
                  @click="retryJob(j.job_id)"
                >
                  {{ retryingJobId === j.job_id ? "重试中..." : "重试" }}
                </button>
                <button
                  class="btn btn-sm btn-danger"
                  :disabled="!['completed', 'failed'].includes(j.status)"
                  @click="deleteJob(j.job_id)"
                >删除</button>
              </div>
            </div>
            <img
              v-if="jobPreviews[j.job_id]"
              :src="jobPreviews[j.job_id]"
              alt="生图结果"
              style="max-height: 180px; width: 100%; object-fit: contain; border-radius: 8px; cursor: zoom-in; background: var(--ds-surface)"
              @click="
                lightbox.src = jobPreviews[j.job_id];
                lightbox.title = j.prompt.slice(0, 40);
                lightbox.open = true;
              "
            />
            <p style="margin: 0; font-size: 12.5px">{{ j.prompt }}</p>
            <p v-if="j.status === 'completed' && (j.character_key || j.check_result)" class="card-desc">
              {{ checkLabel(j.check_result) }}
            </p>
            <p v-if="j.retryable === false" class="card-desc">{{ j.retry_reason || "此任务无法重试，请重新提交。" }}</p>
            <div v-if="j.error" style="color: var(--ds-danger); font-size: 11.5px">{{ j.error }}</div>
          </article>
        </div>
        <div v-else class="empty-state">暂无生图任务。</div>
      </section>
    </div>

    <!-- Media Preferences & Visual Global Config -->
    <div class="grid-2" style="align-items: start">
      <section class="card stack">
        <h3 class="card-title">群聊 / 人设媒体偏好策略（{{ prefs.length }}）</h3>
        <div v-if="prefs.length" class="stack" style="gap: 8px">
          <div v-for="p in prefs" :key="`${p.scope_key}:${p.persona_id}`" class="card-subtle row-between">
            <div>
              <strong class="mono">{{ p.scope_key }}</strong>
              <span class="badge badge-info" style="margin-left: 6px">{{ p.frequency }}</span>
              <span class="muted" style="font-size: 11.5px; margin-left: 6px">冷却 {{ p.cooldown_seconds ?? 120 }}s</span>
            </div>
            <button class="btn btn-sm btn-danger" @click="deletePreference(p)">删除</button>
          </div>
        </div>
        <form class="stack" @submit.prevent="savePreference">
          <div class="grid-3">
            <input v-model="prefForm.scope_key" class="input" placeholder="会话/群 scope_key" required />
            <select v-model="prefForm.frequency" class="select">
              <option value="auto">自动</option>
              <option value="less">较少</option>
              <option value="more">较多</option>
              <option value="off">关闭</option>
            </select>
            <input v-model.number="prefForm.cooldown_seconds" type="number" step="any" min="0" class="input" placeholder="冷却秒" />
          </div>
          <div class="row" style="gap: 14px">
            <label class="checkbox-row"><input v-model="prefForm.allow_stickers" type="checkbox" /> <span>允许表情</span></label>
            <label class="checkbox-row"><input v-model="prefForm.allow_generation" type="checkbox" /> <span>允许生图</span></label>
            <label class="checkbox-row"><input v-model="prefForm.auto_collect" type="checkbox" /> <span>自动偷图</span></label>
          </div>
          <button type="submit" class="btn btn-primary btn-sm" :disabled="savingPref">
            {{ savingPref ? "保存中..." : "保存媒体策略" }}
          </button>
        </form>
      </section>

      <section class="card stack">
        <h3 class="card-title">视觉默认值</h3>
        <p class="card-desc">在插件设置中管理生图接口、表情收集和发送限制。这里的媒体偏好只针对指定会话或人设。</p>
        <button class="btn" @click="openSettings('visual')">前往插件设置 ↗</button>
      </section>
    </div>

    <ImageLightbox :open="lightbox.open" :src="lightbox.src" :title="lightbox.title" @close="lightbox.open = false" />
  </div>
</template>
