<script setup lang="ts">
import { computed, reactive, ref } from "vue";
import { apiPost } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { copyText as copyToClipboard } from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";

interface ContextBlock {
  source: string;
  tag?: string;
  title?: string;
  content: string;
  chars: number;
  est_tokens: number;
  share_pct: number;
}

interface PeekContextResponse {
  umo: string;
  group_id?: string;
  persona_id?: string;
  query?: string;
  blocks: ContextBlock[];
  block_count: number;
  total_chars: number;
  total_est_tokens: number;
}

const props = defineProps<{
  apiPrefix: string;
  umos: string[];
}>();

const loading = ref(false);
const result = ref<PeekContextResponse | null>(null);
const expanded = reactive<Record<number, boolean>>({});
const form = reactive({
  umo: props.umos[0] || "",
  persona_id: "",
  query: "大家最近都在聊什么有趣的事情？",
  sender_name: "群友A",
});

const SOURCE_STYLE: Record<string, { label: string; color: string }> = {
  memory: { label: "记忆召回", color: "var(--ds-accent)" },
  learning: { label: "社交学习", color: "var(--ds-info)" },
  chronicle: { label: "群史档案", color: "#6b5ca5" },
  world: { label: "世界书/时钟", color: "var(--ds-terracotta)" },
  horizons: { label: "见闻阅读", color: "#3d8b7d" },
  visual: { label: "视觉表情", color: "#c25b6e" },
  steam: { label: "Steam 动态", color: "#2d7d9a" },
};

function sourceInfo(src: string): { label: string; color: string } {
  const lower = (src || "").toLowerCase();
  for (const [k, v] of Object.entries(SOURCE_STYLE)) {
    if (lower.includes(k)) return v;
  }
  return { label: src || "插件注入", color: "var(--ds-muted)" };
}

const blocks = computed(() => result.value?.blocks ?? []);

async function runPeek() {
  const targetUmo = form.umo.trim() || props.umos[0] || "";
  if (!targetUmo) {
    pushToast("请先选择或输入一个会话 UMO", "error");
    return;
  }
  loading.value = true;
  try {
    const res = await apiPost<PeekContextResponse>(`${props.apiPrefix}/peek_context`, {
      umo: targetUmo,
      persona_id: form.persona_id.trim() || undefined,
      query: form.query.trim() || undefined,
      sender_name: form.sender_name.trim() || undefined,
    });
    result.value = res;
    Object.keys(expanded).forEach((k) => delete expanded[Number(k)]);
    if (res?.blocks?.length) expanded[0] = true;
    pushToast(`已透视 ${res?.block_count ?? 0} 个注入上下文区块（~${res?.total_est_tokens ?? 0} tokens）`, "success");
  } catch (err) {
    pushToast(`透视失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    loading.value = false;
  }
}

async function copyText(text: string) {
  const ok = await copyToClipboard(text);
  if (ok) {
    pushToast("已复制上下文内容到剪贴板", "success");
  } else {
    pushToast("复制失败：浏览器限制剪贴板访问，请手动选中复制", "error");
  }
}
</script>

<template>
  <div class="stack">
    <section class="card stack">
      <div class="row-between">
        <div>
          <div class="eyebrow">BEFORE_REPLY_CONTEXT · MIDDLEWARE INSPECTOR</div>
          <h3 class="card-title" style="margin-top: 2px">上下文注入透视器（Prompt X-Ray）</h3>
          <p class="card-desc">
            真实执行 <code>before_reply_context</code> 中间件管道，查看 Memory / Learning / World / Horizons / Visual 实际注入给大模型的提示词与 Token 占比。
          </p>
        </div>
      </div>

      <form class="stack" style="gap: 10px" @submit.prevent="runPeek">
        <div class="grid-3">
          <label class="field">
            <span class="field-label">目标会话 UMO</span>
            <input v-model="form.umo" list="xray-umo-list" class="input mono" placeholder="如 default:GroupMessage:123456" />
            <datalist id="xray-umo-list">
              <option v-for="u in umos" :key="u" :value="u" />
            </datalist>
          </label>
          <label class="field">
            <span class="field-label">人设 Persona ID（可选）</span>
            <input v-model="form.persona_id" class="input mono" placeholder="留空自动使用默认人设" />
          </label>
          <label class="field">
            <span class="field-label">模拟提问者称呼</span>
            <input v-model="form.sender_name" class="input" />
          </label>
        </div>
        <div class="row">
          <input v-model="form.query" class="input" style="flex: 1" placeholder="输入测试消息以触发召回与世界书匹配..." />
          <button type="submit" class="btn btn-primary" :disabled="loading">
            <AppIcon name="eye" :size="14" />
            <span>{{ loading ? "透视中..." : "执行上下文透视" }}</span>
          </button>
        </div>
      </form>
    </section>

    <section v-if="result" class="card stack">
      <div class="row-between" style="flex-wrap: wrap; gap: 10px">
        <div class="row" style="gap: 8px; flex-wrap: wrap">
          <h3 class="card-title">注入区块 Token 分布</h3>
          <span class="badge badge-accent mono">{{ result.block_count }} 个区块</span>
          <span class="badge badge-info mono">{{ result.total_chars }} 字符</span>
          <span class="badge badge-terracotta mono">约 {{ result.total_est_tokens }} tokens</span>
        </div>
        <span class="mono muted" style="font-size: 11.5px">{{ result.umo }}</span>
      </div>

      <!-- Stacked Token Share Bar -->
      <div v-if="blocks.length" class="stack" style="gap: 8px">
        <div class="dist-bar" style="height: 14px">
          <div
            v-for="(blk, i) in blocks"
            :key="i"
            class="dist-seg"
            :title="`${blk.title || blk.source}: ${blk.est_tokens} tok (${blk.share_pct}%)`"
            :style="{
              width: `${Math.max(4, Math.round(blk.share_pct))}%`,
              background: sourceInfo(blk.source).color,
            }"
          />
        </div>
        <div class="row" style="gap: 6px; flex-wrap: wrap">
          <span v-for="(blk, i) in blocks" :key="i" class="badge" style="font-size: 11px">
            <span class="dot" :style="{ color: sourceInfo(blk.source).color }" />
            {{ blk.title || sourceInfo(blk.source).label }} · {{ blk.share_pct.toFixed(1) }}%
          </span>
        </div>
      </div>

      <!-- Expandable Prompt Blocks -->
      <div v-if="blocks.length" class="stack" style="gap: 10px">
        <article v-for="(blk, idx) in blocks" :key="idx" class="card-subtle stack" style="gap: 8px">
          <div class="row-between" style="flex-wrap: wrap; gap: 8px">
            <div class="row" style="flex-wrap: wrap">
              <span class="dot" :style="{ color: sourceInfo(blk.source).color }" />
              <strong>{{ blk.title || sourceInfo(blk.source).label }}</strong>
              <span class="badge mono">{{ blk.source }}</span>
              <span v-if="blk.tag" class="badge badge-info mono">{{ blk.tag }}</span>
              <span class="badge mono">{{ blk.chars }} 字 · ~{{ blk.est_tokens }} tok ({{ blk.share_pct.toFixed(1) }}%)</span>
            </div>
            <div class="row">
              <button type="button" class="btn btn-sm btn-ghost" @click="copyText(blk.content)">
                <AppIcon name="copy" :size="12" /> 复制
              </button>
              <button type="button" class="btn btn-sm" @click="expanded[idx] = !expanded[idx]">
                {{ expanded[idx] ? "收起正文" : "展开注入全文" }}
              </button>
            </div>
          </div>
          <pre
            v-if="expanded[idx]"
            class="diff-pane is-after"
            style="margin: 0; max-height: 280px; overflow: auto; line-height: 1.6"
          >{{ blk.content }}</pre>
        </article>
      </div>
      <div v-else class="empty-state">
        <AppIcon name="eye" :size="24" />
        <span>当前条件未触发任何插件注入块（请确认目标会话 UMO 已有记忆或世界书设定）。</span>
      </div>
    </section>
  </div>
</template>
