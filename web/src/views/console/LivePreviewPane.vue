<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { apiGet, apiPost, unwrapWorld } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { getImageProviderPreset } from "@/composables/visualProtocols";
import AppIcon from "@/components/AppIcon.vue";

const props = defineProps<{
  activePlugin: "core" | "memory" | "world" | "visual" | "steam" | "game_wiki";
  apiPrefix: string;
  draftConfig: Record<string, unknown>;
  baselineConfig: Record<string, unknown>;
  diffsCount: number;
}>();

function num(keys: string[], fallback: number): number {
  for (const k of keys) {
    const v = props.draftConfig[k];
    if (v !== undefined && v !== null && v !== "" && Number.isFinite(Number(v))) {
      return Number(v);
    }
  }
  return fallback;
}

function str(keys: string[], fallback: string): string {
  for (const k of keys) {
    const v = props.draftConfig[k];
    if (v !== undefined && v !== null && String(v).trim() !== "") return String(v);
  }
  return fallback;
}

function bool(keys: string[], fallback: boolean): boolean {
  for (const k of keys) {
    const v = props.draftConfig[k];
    if (typeof v === "boolean") return v;
  }
  return fallback;
}

// ---------- 1. CORE LIVE PREVIEW ----------
const coreDebounce = computed(() => Math.max(0.1, num(["debounce_seconds"], 2.5)));
const corePresence = computed(() => str(["presence_knob"], "sensible"));
const coreShadow = computed(() => bool(["shadow_mode"], false));
const coreBaseProb = computed(() => {
  const knob = corePresence.value;
  if (knob === "ghost") return 26;
  if (knob === "lively") return 76;
  return 52;
});
const coreSegDelay = computed(() =>
  num(["inter_burst_interval", "segment_delay_seconds", "reply_segment_delay", "typing_delay_seconds"], 1.2),
);
const coreMaxAgents = computed(() => num(["max_concurrent_agents"], 2));

interface ReplaySide {
  decision?: { should_reply?: boolean; join_probability?: number; reason?: string };
  shadow_blocked?: boolean;
  debounce_ms?: number;
  timeline?: Array<{ text: string; delay_ms: number; typing_ms: number }>;
  total_ms?: number;
}

const replayText = ref("今晚大家要不要一起打局游戏？");
const replayBusy = ref(false);
const replayResult = ref<{
  current?: ReplaySide;
  draft?: ReplaySide;
  changed?: boolean;
} | null>(null);

async function runCoreReplay() {
  replayBusy.value = true;
  try {
    const res = await apiPost<typeof replayResult.value>(`${props.apiPrefix}/replay`, {
      text: replayText.value.trim() || "有人在吗？",
      draft_config: props.draftConfig,
      sample_reply: "好呀，正好刚忙完！\n等我两分钟上线拉你~",
    });
    replayResult.value = res ?? null;
  } catch (err) {
    pushToast(`A/B 回放预览失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    replayBusy.value = false;
  }
}

// ---------- 2. MEMORY LIVE PREVIEW ----------
const memBm25 = computed(() => Math.max(0, num(["bm25_weight"], 0.5)));
const memVector = computed(() =>
  bool(["enable_vectors"], true) ? Math.max(0, num(["vector_weight"], Math.max(0, 1 - memBm25.value))) : 0,
);
const memTemporal = computed(() => Math.max(0, num(["temporal_weight", "agreement_bonus"], 0.15)));
const memWeightSum = computed(() => Math.max(0.01, memBm25.value + memVector.value + memTemporal.value));
const memTopK = computed(() => Math.max(1, Math.round(num(["recall_top_k"], 8))));
const memEstTokens = computed(() => memTopK.value * 48);

const memQuery = ref("群友偏好");
const memUmo = ref("");
const memAvailableUmos = ref<string[]>([]);
const memPreviewBusy = ref(false);
const memPreviewRan = ref(false);
const memPreviewHits = ref<Array<{ content: string; score: number }>>([]);
const memPreviewTokens = ref<number | null>(null);

async function loadMemoryUmos() {
  if (props.activePlugin !== "memory") return;
  try {
    const res = await apiGet<{ umos?: string[]; sessions?: Array<{ umo?: string }> }>(
      `${props.apiPrefix}/stats`,
    );
    const list: string[] = [];
    for (const u of res?.umos ?? []) {
      if (u && !list.includes(u)) list.push(u);
    }
    for (const s of res?.sessions ?? []) {
      if (s?.umo && !list.includes(s.umo)) list.push(s.umo);
    }
    memAvailableUmos.value = list;
    if (!memUmo.value.trim() && list.length > 0) {
      memUmo.value = list[0];
    }
  } catch {
    // non-fatal: backend also supports auto-UMO fallback when left blank
  }
}

watch(
  () => props.activePlugin,
  (next) => {
    if (next === "memory") void loadMemoryUmos();
  },
);
onMounted(() => {
  if (props.activePlugin === "memory") void loadMemoryUmos();
});

async function runMemoryPreview() {
  if (!memQuery.value.trim()) return;
  memPreviewBusy.value = true;
  try {
    const res = await apiPost<{ hits?: Array<{ content: string; score: number }>; est_tokens?: number }>(
      `${props.apiPrefix}/recall`,
      {
        umo: memUmo.value.trim() || undefined,
        query: memQuery.value.trim(),
        top_k: memTopK.value,
        bm25_weight: memBm25.value,
        use_vector: bool(["enable_vectors"], true),
        use_rerank: bool(["enable_rerank"], true),
        draft_config: props.draftConfig,
      },
    );
    memPreviewHits.value = (res?.hits ?? []).slice(0, 4);
    memPreviewTokens.value = res?.est_tokens ?? null;
    memPreviewRan.value = true;
  } catch (err) {
    memPreviewRan.value = false;
    pushToast(`召回预览失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    memPreviewBusy.value = false;
  }
}

// ---------- 3. WORLD LIVE PREVIEW ----------
const worldQuietRange = computed(() => {
  const raw = str(["quiet_hours", "sleep_hours", "persona_quiet_hours"], "00:00-08:00");
  const m = /(\d{1,2}):\d{2}\s*-\s*(\d{1,2}):\d{2}/.exec(raw);
  if (!m) return { start: 0, end: 8, label: raw };
  return { start: Number(m[1]) % 24, end: Number(m[2]) % 24, label: raw };
});

const worldIdleReadingEnabled = computed(() => bool(["enable_idle_reading"], true));
const worldDailyReadLimit = computed(() =>
  Math.max(0, Math.round(num(["horizons_daily_read_limit"], 4))),
);

const worldHours = computed(() => {
  const { start, end } = worldQuietRange.value;
  const awakeHours: number[] = [];
  for (let h = 0; h < 24; h += 1) {
    const isSleep = start <= end ? h >= start && h < end : h >= start || h < end;
    if (!isSleep) awakeHours.push(h);
  }
  const readingSet = new Set<number>();
  if (worldIdleReadingEnabled.value && worldDailyReadLimit.value > 0 && awakeHours.length > 0) {
    const count = Math.min(worldDailyReadLimit.value, awakeHours.length);
    const step = awakeHours.length / count;
    for (let i = 0; i < count; i += 1) {
      const idx = Math.min(awakeHours.length - 1, Math.floor((i + 0.5) * step));
      readingSet.add(awakeHours[idx]);
    }
  }
  return Array.from({ length: 24 }, (_, h) => {
    const isSleep = start <= end ? h >= start && h < end : h >= start || h < end;
    const isReading = !isSleep && readingSet.has(h);
    return { hour: h, mode: isSleep ? "sleep" : isReading ? "reading" : "awake" };
  });
});

const worldBudgetChars = computed(() =>
  Math.max(200, Math.round(num(["worldbook_max_chars", "worldbook_budget_chars", "max_worldbook_chars"], 6000))),
);
const worldBudgetPct = computed(() => Math.min(100, Math.round((worldBudgetChars.value / 8000) * 100)));
const worldTriggerText = ref("今天去小屋看书");
const worldTriggerBusy = ref(false);
const worldTriggerError = ref("");
const worldTriggerSummary = ref<{
  matched: number;
  usedChars?: number;
  maxChars?: number;
  budgetPct?: number;
} | null>(null);

async function runWorldTriggerPreview() {
  if (!worldTriggerText.value.trim()) return;
  worldTriggerBusy.value = true;
  worldTriggerError.value = "";
  try {
    const raw = await apiPost(`${props.apiPrefix}/worldbooks`, {
      action: "preview",
      text: worldTriggerText.value.trim(),
      draft_config: props.draftConfig,
    });
    const data = unwrapWorld<{
      matched_uids?: string[];
      used_chars?: number;
      max_chars?: number;
      budget_pct?: number;
    }>(raw);
    worldTriggerSummary.value = {
      matched: data.matched_uids?.length ?? 0,
      usedChars: data.used_chars,
      maxChars: data.max_chars,
      budgetPct: data.budget_pct,
    };
  } catch (err) {
    worldTriggerSummary.value = null;
    worldTriggerError.value = err instanceof Error ? err.message : String(err || "世界书预览失败");
    pushToast(`世界书触发预览失败：${worldTriggerError.value}`, "error");
  } finally {
    worldTriggerBusy.value = false;
  }
}

// ---------- 4. VISUAL LIVE PREVIEW ----------
const visualProvider = computed(() => str(["image_provider"], "google"));
const visualProviderPreset = computed(() => getImageProviderPreset(visualProvider.value));
const visualModel = computed(() => str(["image_model"], visualProviderPreset.value?.defaultModel || ""));
const visualAspect = computed(() => str(["default_aspect_ratio", "image_aspect_ratio", "aspect_ratio"], "1:1"));
const visualAspectBox = computed(() => {
  const map: Record<string, { w: number; h: number }> = {
    "1:1": { w: 72, h: 72 },
    "16:9": { w: 104, h: 58 },
    "9:16": { w: 50, h: 88 },
    "4:3": { w: 88, h: 66 },
    "3:4": { w: 62, h: 82 },
    "3:2": { w: 96, h: 64 },
    "2:3": { w: 58, h: 86 },
    "4:5": { w: 64, h: 80 },
    "5:4": { w: 84, h: 68 },
  };
  return map[visualAspect.value] || { w: 72, h: 72 };
});
const visualCooldown = computed(() =>
  Math.max(0, num(["less_interval_seconds", "repeat_window_seconds", "sticker_cooldown_seconds"], 90)),
);
const visualDedupThreshold = computed(() =>
  Math.min(32, Math.max(0, num(["phash_hamming_threshold", "similar_distance", "dedup_threshold"], 16))),
);

// ---------- 5. STEAM MONITOR LIVE PREVIEW ----------
const steamEnabled = computed(() => bool(["enabled", "enable"], true));
const steamPollInterval = computed(() =>
  Math.max(15, Math.round(num(["poll_interval_seconds", "poll_interval", "check_interval"], 60))),
);
const steamDebounce = computed(() =>
  Math.max(0, Math.round(num(["exit_debounce_seconds", "debounce_seconds", "end_debounce_seconds"], 180))),
);
const steamNotifyStart = computed(() =>
  bool(["enable_game_start_notify", "notify_game_start", "notify_on_start"], true),
);
const steamNotifyEnd = computed(() =>
  bool(["enable_game_end_notify", "notify_game_end", "notify_on_end"], true),
);
const steamNotifyAch = computed(() =>
  bool(["enable_achievement_poll", "notify_achievements", "enable_achievement_notify"], false),
);
const steamInjectCtx = computed(() => bool(["enable_context_injection", "inject_reply_context"], true));

// ---------- 6. GAME WIKI LIVE PREVIEW ----------
const wikiMaxChars = computed(() =>
  Math.max(1500, Math.min(20000, Math.round(num(["default_max_chars"], 6000)))),
);
const wikiPageTtl = computed(() => Math.max(1, Math.round(num(["page_cache_ttl_hours"], 24))));
const wikiSearchTtl = computed(() => Math.max(1, Math.round(num(["search_cache_ttl_hours"], 6))));
const wikiCodexTtl = computed(() => Math.max(1, Math.round(num(["codex_cache_ttl_hours"], 12))));
const wikiEnFallback = computed(() => bool(["enable_english_fallback"], true));
const wikiBuiltinGames = computed(() => bool(["enable_builtin_games"], true));
const wikiLiquipedia = computed(() => bool(["enable_esports_liquipedia"], true));
const wikiProxy = computed(() => str(["proxy_url"], ""));
const wikiCustomSummary = computed(() => {
  const raw = str(["custom_wikis_json"], "[]");
  try {
    const parsed = JSON.parse(raw);
    if (Array.isArray(parsed)) {
      return { valid: true, count: parsed.length };
    }
    return { valid: false, count: 0 };
  } catch {
    return { valid: false, count: 0 };
  }
});
</script>

<template>
  <aside class="card console-pane-sticky stack" style="gap: 14px">
    <div class="row-between">
      <div>
        <div class="eyebrow">LIVE EFFECT PREVIEW</div>
        <h3 class="card-title" style="margin-top: 2px">实时效果预览</h3>
      </div>
      <span class="badge" :class="diffsCount > 0 ? 'badge-warn' : 'badge-accent'">
        {{ diffsCount > 0 ? `草稿 ${diffsCount} 项` : "同步线上" }}
      </span>
    </div>

    <!-- CORE PREVIEW -->
    <template v-if="activePlugin === 'core'">
      <div class="card-subtle stack" style="gap: 10px">
        <div class="row-between">
          <span class="field-label">群聊节奏与分段气泡模拟</span>
          <span class="badge" :class="coreShadow ? 'badge-warn' : 'badge-accent'">
            {{ coreShadow ? "影子模式" : "正式发言" }}
          </span>
        </div>

        <div class="timeline" style="padding-left: 16px; gap: 10px">
          <div class="timeline-item" style="padding: 8px 10px">
            <span class="timeline-dot" />
            <div class="row-between">
              <strong style="font-size: 12px">1. 碎发聚合等待</strong>
              <span class="badge mono">{{ coreDebounce.toFixed(1) }}s</span>
            </div>
            <div class="muted" style="font-size: 11px; margin-top: 2px">
              合并同群短时间连发消息 · 并发池 {{ coreMaxAgents }}
            </div>
          </div>

          <div class="timeline-item" style="padding: 8px 10px">
            <span class="timeline-dot" />
            <div class="row-between">
              <strong style="font-size: 12px">2. 参与意愿判定</strong>
              <span class="badge badge-info mono">~{{ coreBaseProb }}%</span>
            </div>
            <div class="progress-track" style="margin-top: 5px">
              <div class="progress-fill" :style="{ width: `${coreBaseProb}%` }" />
            </div>
          </div>

          <div class="timeline-item" style="padding: 8px 10px">
            <span class="timeline-dot is-diary" />
            <div class="row-between">
              <strong style="font-size: 12px">3. 第 1 段回复气泡</strong>
              <span class="muted mono" style="font-size: 10.5px">+{{ Math.round(coreDebounce * 1000) }}ms</span>
            </div>
            <div class="muted" style="font-size: 11.5px; margin-top: 2px">「好呀，正好刚忙完！」</div>
          </div>

          <div class="timeline-item" style="padding: 8px 10px">
            <span class="timeline-dot is-diary" />
            <div class="row-between">
              <strong style="font-size: 12px">4. 第 2 段拟人追发</strong>
              <span class="muted mono" style="font-size: 10.5px">+{{ Math.round(coreSegDelay * 1000) }}ms</span>
            </div>
            <div class="muted" style="font-size: 11.5px; margin-top: 2px">「等我两分钟上线拉你~」</div>
          </div>
        </div>
      </div>

      <div class="card-subtle stack" style="gap: 8px">
        <span class="field-label">草稿 vs 线上 A/B 实时回放</span>
        <input v-model="replayText" class="input" placeholder="输入模拟群消息..." />
        <button type="button" class="btn btn-sm btn-primary" :disabled="replayBusy" @click="runCoreReplay">
          <AppIcon name="zap" :size="13" />
          <span>{{ replayBusy ? "推演中..." : "运行 A/B 决策对比" }}</span>
        </button>
        <div v-if="replayResult" class="grid-2" style="gap: 6px">
          <div class="diff-pane is-before">
            <div style="font-weight: 700">当前线上</div>
            <div>{{ replayResult.current?.decision?.should_reply ? "参与回复" : "保持旁听" }}</div>
            <div class="muted">{{ replayResult.current?.decision?.reason || "—" }}</div>
          </div>
          <div class="diff-pane is-after">
            <div style="font-weight: 700">草稿配置</div>
            <div>{{ replayResult.draft?.decision?.should_reply ? "参与回复" : "保持旁听" }}</div>
            <div class="muted">{{ replayResult.draft?.decision?.reason || "—" }}</div>
          </div>
        </div>
      </div>
    </template>

    <!-- MEMORY PREVIEW -->
    <template v-else-if="activePlugin === 'memory'">
      <div class="card-subtle stack" style="gap: 10px">
        <div class="row-between">
          <span class="field-label">混合召回融合配比</span>
          <span class="badge mono">Top-{{ memTopK }} · ~{{ memEstTokens }} tok</span>
        </div>
        <div class="dist-bar" style="height: 12px">
          <div
            class="dist-seg"
            :style="{ width: `${Math.round((memBm25 / memWeightSum) * 100)}%`, background: 'var(--ds-accent)' }"
            :title="`BM25: ${memBm25}`"
          />
          <div
            class="dist-seg"
            :style="{ width: `${Math.round((memVector / memWeightSum) * 100)}%`, background: 'var(--ds-info)' }"
            :title="`Vector: ${memVector}`"
          />
          <div
            class="dist-seg"
            :style="{ width: `${Math.round((memTemporal / memWeightSum) * 100)}%`, background: 'var(--ds-terracotta)' }"
            :title="`Decay/Bonus: ${memTemporal}`"
          />
        </div>
        <div class="row" style="gap: 6px; flex-wrap: wrap">
          <span class="badge badge-accent mono">BM25 {{ memBm25.toFixed(2) }}</span>
          <span class="badge badge-info mono">向量 {{ memVector.toFixed(2) }}</span>
          <span class="badge badge-terracotta mono">共振/衰减 {{ memTemporal.toFixed(2) }}</span>
        </div>
      </div>

      <div class="card-subtle stack" style="gap: 8px">
        <span class="field-label">草稿召回实时预览</span>
        <input v-model="memQuery" class="input" placeholder="输入测试召回关键词..." />
        <input
          v-model="memUmo"
          list="live-preview-mem-umos"
          class="input mono"
          placeholder="选择或输入 UMO（留空自动回退最近会话）"
        />
        <datalist id="live-preview-mem-umos">
          <option v-for="u in memAvailableUmos" :key="u" :value="u" />
        </datalist>
        <button type="button" class="btn btn-sm btn-primary" :disabled="memPreviewBusy" @click="runMemoryPreview">
          <AppIcon name="search" :size="13" />
          <span>{{ memPreviewBusy ? "召回中..." : "预览草稿召回" }}</span>
        </button>
        <div v-if="memPreviewHits.length" class="stack" style="gap: 6px">
          <div v-if="memPreviewTokens != null" class="row-between muted" style="font-size: 11px">
            <span>命中 {{ memPreviewHits.length }} 条预览</span>
            <span class="badge mono">实测 ~{{ memPreviewTokens }} tok</span>
          </div>
          <div v-for="(h, i) in memPreviewHits" :key="i" class="diff-pane is-after">
            <span class="badge badge-accent mono">{{ h.score.toFixed(2) }}</span>
            {{ h.content.slice(0, 72) }}
          </div>
        </div>
        <div v-else-if="memPreviewRan && !memPreviewBusy" class="muted" style="font-size: 11.5px">
          当前关键词在该会话下暂无命中记忆（可换关键词或切换其他 UMO 重试）。
        </div>
      </div>
    </template>

    <!-- WORLD PREVIEW -->
    <template v-else-if="activePlugin === 'world'">
      <div class="card-subtle stack" style="gap: 10px">
        <div class="row-between">
          <span class="field-label">24 小时作息与空闲阅读节律</span>
          <span class="badge mono">{{ worldQuietRange.label }}</span>
        </div>
        <div style="display: grid; grid-template-columns: repeat(24, 1fr); gap: 2px; align-items: end; height: 34px">
          <div
            v-for="slot in worldHours"
            :key="slot.hour"
            :title="`${String(slot.hour).padStart(2, '0')}:00 · ${slot.mode === 'sleep' ? '静默休眠' : slot.mode === 'reading' ? '空闲深读' : '活跃在线'}`"
            :style="{
              height: slot.mode === 'sleep' ? '36%' : slot.mode === 'reading' ? '100%' : '72%',
              borderRadius: '3px',
              background:
                slot.mode === 'sleep'
                  ? 'var(--ds-border)'
                  : slot.mode === 'reading'
                    ? 'var(--ds-terracotta)'
                    : 'var(--ds-accent)',
            }"
          />
        </div>
        <div class="row-between muted mono" style="font-size: 10px">
          <span>00h</span>
          <span>06h</span>
          <span>12h</span>
          <span>18h</span>
          <span>23h</span>
        </div>
        <div class="row" style="gap: 6px">
          <span class="badge badge-accent">活跃在线</span>
          <span class="badge badge-terracotta">空闲深读</span>
          <span class="badge">夜间静默</span>
        </div>
      </div>

      <div class="card-subtle stack" style="gap: 8px">
        <div class="row-between">
          <span class="field-label">世界书注入字符预算</span>
          <span class="badge mono">{{ worldBudgetChars }} 字</span>
        </div>
        <div class="progress-track">
          <div class="progress-fill is-info" :style="{ width: `${worldBudgetPct}%` }" />
        </div>
        <div class="row">
          <input v-model="worldTriggerText" class="input" placeholder="测试触发句..." />
          <button type="button" class="btn btn-sm" :disabled="worldTriggerBusy" @click="runWorldTriggerPreview">
            测试
          </button>
        </div>
        <div v-if="worldTriggerError" style="font-size: 12px; color: var(--ds-danger)">
          预览失败：{{ worldTriggerError }}
        </div>
        <div v-else-if="worldTriggerSummary !== null" class="muted" style="font-size: 12px">
          命中 <strong class="mono">{{ worldTriggerSummary.matched }}</strong> 条
          <template v-if="worldTriggerSummary.usedChars != null">
            · 占用 <strong class="mono">{{ worldTriggerSummary.usedChars }}/{{ worldTriggerSummary.maxChars }}</strong> 字
            ({{ worldTriggerSummary.budgetPct ?? 0 }}%)
          </template>
        </div>
      </div>
    </template>

    <!-- STEAM MONITOR PREVIEW -->
    <template v-else-if="activePlugin === 'steam'">
      <div class="card-subtle stack" style="gap: 10px">
        <div class="row-between">
          <span class="field-label">轮询与状态防抖节律</span>
          <span class="badge" :class="steamEnabled ? 'badge-accent' : 'badge-warn'">
            {{ steamEnabled ? "监控启用" : "已暂停" }}
          </span>
        </div>

        <div class="timeline" style="padding-left: 16px; gap: 10px">
          <div class="timeline-item" style="padding: 8px 10px">
            <span class="timeline-dot" />
            <div class="row-between">
              <strong style="font-size: 12px">1. 后台状态轮询</strong>
              <span class="badge mono">每 {{ steamPollInterval }}s</span>
            </div>
            <div class="muted" style="font-size: 11px; margin-top: 2px">
              批量拉取绑定群友 Steam 在线与游戏状态
            </div>
          </div>
          <div class="timeline-item" style="padding: 8px 10px">
            <span class="timeline-dot is-info" />
            <div class="row-between">
              <strong style="font-size: 12px">2. 切游戏/下线防抖</strong>
              <span class="badge badge-info mono">{{ steamDebounce }}s</span>
            </div>
            <div class="muted" style="font-size: 11px; margin-top: 2px">
              过滤短暂闪断与游戏重启，避免重复刷屏播报
            </div>
          </div>
        </div>
      </div>

      <div class="card-subtle stack" style="gap: 8px">
        <span class="field-label">群播报与对话感知开关</span>
        <div class="row" style="flex-wrap: wrap; gap: 6px">
          <span class="badge" :class="steamNotifyStart ? 'badge-accent' : 'muted'">
            开玩播报：{{ steamNotifyStart ? "开启" : "关闭" }}
          </span>
          <span class="badge" :class="steamNotifyEnd ? 'badge-terracotta' : 'muted'">
            结束结算：{{ steamNotifyEnd ? "开启" : "关闭" }}
          </span>
          <span class="badge" :class="steamNotifyAch ? 'badge-info' : 'muted'">
            成就解锁：{{ steamNotifyAch ? "开启" : "关闭" }}
          </span>
          <span class="badge" :class="steamInjectCtx ? 'badge-accent' : 'muted'">
            对话上下文注入：{{ steamInjectCtx ? "开启" : "关闭" }}
          </span>
        </div>
      </div>
    </template>

    <!-- GAME WIKI PREVIEW -->
    <template v-else-if="activePlugin === 'game_wiki'">
      <div class="card-subtle stack" style="gap: 10px">
        <div class="row-between">
          <span class="field-label">单页正文预算上限</span>
          <span class="badge badge-accent mono">{{ wikiMaxChars }} 字</span>
        </div>
        <div class="progress-track">
          <div class="progress-fill" :style="{ width: `${Math.min(100, Math.round((wikiMaxChars / 20000) * 100))}%` }" />
        </div>
        <div class="row-between muted" style="font-size: 10.5px">
          <span>1500 紧凑</span>
          <span>6000 推荐</span>
          <span>20000 长页</span>
        </div>
      </div>

      <div class="card-subtle stack" style="gap: 8px">
        <span class="field-label">SQLite 本地缓存 TTL 阶梯</span>
        <div class="row" style="flex-wrap: wrap; gap: 6px">
          <span class="badge badge-accent mono">正文 {{ wikiPageTtl }}h</span>
          <span class="badge badge-info mono">搜索 {{ wikiSearchTtl }}h</span>
          <span class="badge badge-terracotta mono">Spire Codex {{ wikiCodexTtl }}h</span>
        </div>
      </div>

      <div class="card-subtle stack" style="gap: 8px">
        <span class="field-label">检索链路与扩展源状态</span>
        <div class="row" style="flex-wrap: wrap; gap: 6px">
          <span class="badge" :class="wikiEnFallback ? 'badge-accent' : 'muted'">
            英文回退：{{ wikiEnFallback ? "开启" : "关闭" }}
          </span>
          <span class="badge" :class="wikiBuiltinGames ? 'badge-accent' : 'badge-warn'">
            内置游戏：{{ wikiBuiltinGames ? "开启" : "关闭" }}
          </span>
          <span class="badge" :class="wikiLiquipedia ? 'badge-info' : 'muted'">
            Liquipedia 电竞：{{ wikiLiquipedia ? "开启" : "关闭" }}
          </span>
          <span class="badge" :class="wikiProxy ? 'badge-warn' : 'muted'">
            代理：{{ wikiProxy ? "已配置" : "直连" }}
          </span>
          <span class="badge" :class="wikiCustomSummary.valid ? 'badge-accent' : 'badge-danger'">
            {{ wikiCustomSummary.valid ? `自定义 Wiki ${wikiCustomSummary.count} 个` : "自定义 JSON 语法错误" }}
          </span>
        </div>
      </div>
    </template>

    <!-- VISUAL PREVIEW -->
    <template v-else>
      <div class="card-subtle stack" style="gap: 8px">
        <div class="row-between">
          <span class="field-label">生图协议与端点预览</span>
          <span class="badge badge-info">{{ visualProviderPreset?.shortLabel || visualProvider }}</span>
        </div>
        <div style="font-size: 12.5px; font-weight: 600">
          {{ visualProviderPreset?.label || visualProvider }}
        </div>
        <div v-if="visualProviderPreset?.hint" class="muted" style="font-size: 11.5px; line-height: 1.45">
          {{ visualProviderPreset.hint }}
        </div>
        <div class="row" style="flex-wrap: wrap; gap: 6px">
          <span v-if="visualModel" class="badge mono" style="font-size: 10.5px">模型：{{ visualModel }}</span>
          <span v-if="visualProviderPreset?.defaultBase" class="badge mono muted" style="font-size: 10.5px">
            {{ visualProviderPreset.defaultBase }}
          </span>
        </div>
      </div>

      <div class="card-subtle stack" style="gap: 10px">
        <div class="row-between">
          <span class="field-label">默认生图画幅比例预览</span>
          <span class="badge badge-accent mono">{{ visualAspect }}</span>
        </div>
        <div style="display: grid; place-items: center; height: 104px; background: var(--ds-surface); border-radius: 10px; border: 1px dashed var(--ds-strong)">
          <div
            style="border: 2px solid var(--ds-accent); background: var(--ds-accent-soft); border-radius: 6px; display: grid; place-items: center; font-size: 11px; font-weight: 700; color: var(--ds-accent); transition: all 180ms ease"
            :style="{ width: `${visualAspectBox.w}px`, height: `${visualAspectBox.h}px` }"
          >
            {{ visualAspect }}
          </div>
        </div>
      </div>

      <div class="card-subtle stack" style="gap: 8px">
        <div class="row-between">
          <span class="field-label">表情发送冷却节奏</span>
          <span class="badge mono">{{ visualCooldown }}s</span>
        </div>
        <div class="progress-track">
          <div class="progress-fill" :style="{ width: `${Math.min(100, Math.round((visualCooldown / 300) * 100))}%` }" />
        </div>

        <div class="row-between" style="margin-top: 6px">
          <span class="field-label">感知哈希去重灵敏度</span>
          <span class="badge badge-terracotta mono">阈值 {{ visualDedupThreshold }}</span>
        </div>
        <div class="progress-track">
          <div class="progress-fill is-terracotta" :style="{ width: `${Math.round((visualDedupThreshold / 32) * 100)}%` }" />
        </div>
        <div class="row-between muted" style="font-size: 10.5px">
          <span>0 严格同图</span>
          <span>16 推荐</span>
          <span>32 宽松</span>
        </div>
      </div>
    </template>
  </aside>
</template>
