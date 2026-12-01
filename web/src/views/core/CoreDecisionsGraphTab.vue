<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from "vue";
import { apiGet, apiPost } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import AppIcon from "@/components/AppIcon.vue";

interface DecisionRow {
  id?: number;
  umo?: string;
  should_reply?: boolean;
  action?: string;
  reason?: string;
  backend?: string;
  confidence?: number;
  join_probability?: number;
  timestamp?: number;
  text_preview?: string;
}

interface DecisionsResponse {
  items?: DecisionRow[];
  total?: number;
  summary?: {
    total?: number;
    replied?: number;
    ignored?: number;
    reply_rate?: number;
    by_reason?: Record<string, number>;
  };
}

interface GraphNode {
  msg_id: string;
  sender_name?: string;
  text?: string;
  topic_id?: string;
  reply_to_id?: string;
  is_bot?: boolean;
}

interface GraphResponse {
  umo?: string;
  vibe_mode?: string;
  telemetrics?: Record<string, number>;
  rate_series?: number[];
  nodes?: GraphNode[];
  edges?: Array<{ source: string; target: string; kind: string }>;
  topics?: Array<{
    topic_id: string;
    label?: string;
    message_count?: number;
    participants?: string[];
  }>;
}

interface ReplaySide {
  decision?: { should_reply?: boolean; join_probability?: number; reason?: string; action?: string };
  routing?: Record<string, unknown>;
  shadow_blocked?: boolean;
  debounce_ms?: number;
  timeline?: Array<{ text: string; delay_ms: number; typing_ms: number }>;
  total_ms?: number;
}

interface ReplayResponse {
  current?: ReplaySide;
  draft?: ReplaySide;
  changed?: boolean;
}

const props = defineProps<{
  apiPrefix: string;
  umos: string[];
  initialUmo?: string;
}>();

const selectedUmo = ref(props.initialUmo || props.umos[0] || "");
const actionFilter = ref("");
const loading = ref(false);
const decisions = ref<DecisionsResponse>({});
const graph = ref<GraphResponse | null>(null);
const selectedNodeId = ref<string>("");

// Turn Replay A/B Workbench
const replayBusy = ref(false);
const replayForm = reactive({
  text: "大家觉得周末去哪家咖啡馆比较好？",
  presence_knob: "lively",
  debounce_seconds: 1.5,
  shadow_mode: false,
  vibe_mode: "fast_banter",
  explicit_mention: false,
  explicit_reply_to_bot: false,
  sample_reply: "我可以推荐几家口碑很好的浅烘手冲店。\n顺便把路线整理好发群里！",
});
const replayResult = ref<ReplayResponse | null>(null);

const CLUSTER_COLORS = ["#246246", "#2d6a87", "#9a5d1f", "#6b5ca5", "#b5423f", "#3d8b7d"];

const topicColorMap = computed(() => {
  const map: Record<string, string> = {};
  const topicIds = new Set<string>();
  for (const t of graph.value?.topics || []) topicIds.add(t.topic_id);
  for (const n of graph.value?.nodes || []) if (n.topic_id) topicIds.add(n.topic_id);
  let idx = 0;
  for (const tid of topicIds) {
    map[tid] = CLUSTER_COLORS[idx % CLUSTER_COLORS.length];
    idx++;
  }
  return map;
});

// Deterministic horizontal-layered SVG layout grouped by topic lanes
const svgLayout = computed(() => {
  const rawNodes = (graph.value?.nodes || []).slice(-18);
  if (!rawNodes.length) return { nodes: [], edges: [], width: 640, height: 220 };
  const lanes = Array.from(new Set(rawNodes.map((n) => n.topic_id || "default")));
  const laneCount = Math.max(1, lanes.length);
  const width = Math.max(620, rawNodes.length * 52 + 60);
  const height = Math.max(190, laneCount * 68 + 54);
  const padX = 44;
  const stepX = rawNodes.length > 1 ? (width - padX * 2) / (rawNodes.length - 1) : 0;

  const positioned = rawNodes.map((n, i) => {
    const laneIdx = Math.max(0, lanes.indexOf(n.topic_id || "default"));
    const x = Math.round(padX + i * stepX);
    const y = Math.round(38 + laneIdx * 64 + (i % 2 === 0 ? -8 : 8));
    return {
      ...n,
      x,
      y,
      color: topicColorMap.value[n.topic_id || ""] || "#246246",
    };
  });

  const byId = new Map(positioned.map((p) => [p.msg_id, p]));
  const edges: Array<{ key: string; path: string; color: string }> = [];

  for (const e of graph.value?.edges || []) {
    const a = byId.get(e.source);
    const b = byId.get(e.target);
    if (a && b) {
      const mx = Math.round((a.x + b.x) / 2);
      const cy = Math.min(a.y, b.y) - 24;
      edges.push({ key: `${a.msg_id}-${b.msg_id}`, path: `M ${a.x} ${a.y} Q ${mx} ${cy} ${b.x} ${b.y}`, color: b.color });
    }
  }
  // Also render reply_to_id links if edges array is sparse
  if (!edges.length) {
    for (const p of positioned) {
      if (p.reply_to_id && byId.has(p.reply_to_id)) {
        const target = byId.get(p.reply_to_id)!;
        const mx = Math.round((target.x + p.x) / 2);
        const cy = Math.min(target.y, p.y) - 26;
        edges.push({ key: `r-${p.msg_id}`, path: `M ${target.x} ${target.y} Q ${mx} ${cy} ${p.x} ${p.y}`, color: p.color });
      }
    }
  }

  return { nodes: positioned, edges, width, height };
});

const selectedNode = computed(() =>
  svgLayout.value.nodes.find((n) => n.msg_id === selectedNodeId.value) ?? svgLayout.value.nodes[svgLayout.value.nodes.length - 1] ?? null,
);

function formatTs(ts?: number): string {
  if (!ts) return "";
  try {
    return new Date(ts * (ts > 1e12 ? 1 : 1000)).toLocaleTimeString("zh-CN", {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  } catch {
    return "";
  }
}

async function loadDecisions() {
  loading.value = true;
  try {
    decisions.value = await apiGet<DecisionsResponse>(`${props.apiPrefix}/decisions`, {
      umo: selectedUmo.value || undefined,
      action: actionFilter.value || undefined,
      limit: 50,
    });
  } catch (err) {
    pushToast(`加载决策日志失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    loading.value = false;
  }
}

async function loadGraph() {
  if (!selectedUmo.value) {
    graph.value = null;
    return;
  }
  try {
    graph.value = await apiGet<GraphResponse>(`${props.apiPrefix}/graph`, {
      umo: selectedUmo.value,
    });
  } catch {
    graph.value = null;
  }
}

async function runReplayAB() {
  if (!replayForm.text.trim()) return;
  replayBusy.value = true;
  try {
    replayResult.value = await apiPost<ReplayResponse>(`${props.apiPrefix}/replay`, {
      text: replayForm.text.trim(),
      umo: selectedUmo.value || undefined,
      vibe_mode: replayForm.vibe_mode,
      explicit_mention: replayForm.explicit_mention,
      explicit_reply_to_bot: replayForm.explicit_reply_to_bot,
      sample_reply: replayForm.sample_reply.trim() || undefined,
      draft_config: {
        presence_knob: replayForm.presence_knob,
        debounce_seconds: Number(replayForm.debounce_seconds),
        shadow_mode: replayForm.shadow_mode,
      },
    });
    pushToast("A/B 决策回放完成（未修改线上状态）", "success");
  } catch (err) {
    pushToast(`回放失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    replayBusy.value = false;
  }
}

async function reloadAll() {
  await Promise.all([loadDecisions(), loadGraph()]);
}

watch(
  () => props.initialUmo,
  (val) => {
    if (val) {
      selectedUmo.value = val;
      void reloadAll();
    }
  },
);

onMounted(reloadAll);
</script>

<template>
  <div class="stack">
    <!-- Filter Bar -->
    <div class="card row-between" style="padding: 12px 16px; flex-wrap: wrap; gap: 8px">
      <div class="row" style="flex-wrap: wrap">
        <select v-model="selectedUmo" class="select" style="width: 240px" @change="reloadAll">
          <option value="">全部会话</option>
          <option v-for="u in umos" :key="u" :value="u">{{ u }}</option>
        </select>
        <select v-model="actionFilter" class="select" style="width: 140px" @change="loadDecisions">
          <option value="">全部动作</option>
          <option value="reply">仅参与回复</option>
          <option value="ignore">仅保持旁听</option>
        </select>
      </div>
      <div class="row">
        <span v-if="decisions.summary" class="badge badge-accent">
          回复率 {{ Math.round((decisions.summary.reply_rate ?? 0) * 100) }}%（{{ decisions.summary.replied ?? 0 }}/{{
            decisions.summary.total ?? 0
          }}）
        </span>
        <button class="btn btn-sm" :disabled="loading" @click="reloadAll">
          <AppIcon name="refresh" :size="13" /> 刷新
        </button>
      </div>
    </div>

    <!-- True Interactive SVG Conversation Topic Graph -->
    <section class="card stack">
      <div class="row-between">
        <div>
          <div class="eyebrow">INTERACTIVE CONVERSATION DAG</div>
          <h3 class="card-title" style="margin-top: 2px">对话话题拓扑图谱</h3>
          <p class="card-desc">不同泳道与色彩代表活跃话题簇，弧线表示回复引用关系，点击任意节点查看详情。</p>
        </div>
        <div class="row" style="flex-wrap: wrap">
          <span
            v-for="(color, tid) in topicColorMap"
            :key="tid"
            class="badge"
            style="font-size: 11px"
          >
            <span class="dot" :style="{ color }" /> {{ tid }}
          </span>
        </div>
      </div>

      <template v-if="svgLayout.nodes.length">
        <div class="topic-graph-box" style="overflow-x: auto">
          <svg
            :viewBox="`0 0 ${svgLayout.width} ${svgLayout.height}`"
            :style="{ width: '100%', minWidth: `${Math.min(svgLayout.width, 620)}px`, height: `${svgLayout.height}px`, display: 'block' }"
          >
            <!-- Reply Edges -->
            <path
              v-for="edge in svgLayout.edges"
              :key="edge.key"
              :d="edge.path"
              fill="none"
              :stroke="edge.color"
              stroke-width="1.8"
              stroke-dasharray="4 3"
              opacity="0.65"
            />
            <!-- Message Nodes -->
            <g
              v-for="node in svgLayout.nodes"
              :key="node.msg_id"
              style="cursor: pointer"
              @click="selectedNodeId = node.msg_id"
            >
              <circle
                v-if="selectedNode?.msg_id === node.msg_id || node.is_bot"
                :cx="node.x"
                :cy="node.y"
                :r="selectedNode?.msg_id === node.msg_id ? 17 : 14"
                fill="none"
                :stroke="node.color"
                stroke-width="2"
                opacity="0.45"
              />
              <circle
                :cx="node.x"
                :cy="node.y"
                r="10"
                :fill="node.is_bot ? 'var(--ds-accent)' : 'var(--ds-surface)'"
                :stroke="node.color"
                stroke-width="2.5"
              />
              <text
                :x="node.x"
                :y="node.y + 23"
                text-anchor="middle"
                fill="var(--ds-muted)"
                style="font-size: 10px; font-weight: 600"
              >
                {{ (node.sender_name || (node.is_bot ? "Bot" : "群友")).slice(0, 5) }}
              </text>
            </g>
          </svg>
        </div>

        <div v-if="selectedNode" class="card-subtle row-between" style="flex-wrap: wrap; gap: 8px">
          <div style="min-width: 0; flex: 1">
            <div class="row" style="gap: 6px">
              <span class="badge" :class="selectedNode.is_bot ? 'badge-accent' : 'badge-info'">
                {{ selectedNode.sender_name || (selectedNode.is_bot ? "机器人" : "群成员") }}
              </span>
              <span v-if="selectedNode.topic_id" class="badge mono">{{ selectedNode.topic_id }}</span>
              <span v-if="selectedNode.reply_to_id" class="badge mono muted">回复 ↳ {{ selectedNode.reply_to_id }}</span>
            </div>
            <p style="margin: 6px 0 0; font-size: 13px">{{ selectedNode.text || "（无文本）" }}</p>
          </div>
          <span class="mono muted" style="font-size: 11px">节点 #{{ selectedNode.msg_id }}</span>
        </div>
      </template>
      <div v-else class="empty-state">
        <AppIcon name="activity" :size="24" />
        <span>{{ selectedUmo ? "该会话暂未记录足够的对话节点。" : "请在上方选择一个具体 UMO 会话渲染交互式 SVG 对话图谱。" }}</span>
      </div>
    </section>

    <div class="grid-2" style="align-items: start">
      <!-- Turn Replay A/B Workbench -->
      <section class="card stack">
        <div>
          <div class="eyebrow">TURN REPLAY A/B WORKBENCH</div>
          <h3 class="card-title" style="margin-top: 2px">决策与节奏 A/B 回放工作台</h3>
          <p class="card-desc">横向对比「当前线上配置」与「草稿实验参数」在同一条消息上的参与决策与分段气泡时间轴。</p>
        </div>

        <form class="stack" style="gap: 10px" @submit.prevent="runReplayAB">
          <label class="field">
            <span class="field-label">模拟群聊消息</span>
            <input v-model="replayForm.text" class="input" required />
          </label>
          <label class="field">
            <span class="field-label">模拟回复草稿（换行可拆分为多段气泡）</span>
            <textarea v-model="replayForm.sample_reply" class="textarea" rows="2" />
          </label>
          <div class="grid-3">
            <label class="field">
              <span class="field-label">草稿存在感</span>
              <select v-model="replayForm.presence_knob" class="select">
                <option value="ghost">安静 (ghost)</option>
                <option value="sensible">懂事 (sensible)</option>
                <option value="lively">健谈 (lively)</option>
              </select>
            </label>
            <label class="field">
              <span class="field-label">草稿防抖 (s)</span>
              <input v-model.number="replayForm.debounce_seconds" type="number" step="any" min="0.1" max="15" class="input" />
            </label>
            <label class="field">
              <span class="field-label">模拟氛围</span>
              <select v-model="replayForm.vibe_mode" class="select">
                <option value="fast_banter">快速碎梗</option>
                <option value="serious_inquiry">严肃探讨</option>
                <option value="chill_fade">冷场衰退</option>
              </select>
            </label>
          </div>
          <div class="row" style="gap: 14px; flex-wrap: wrap">
            <label class="checkbox-row"><input v-model="replayForm.explicit_mention" type="checkbox" /> <span>@提及机器人</span></label>
            <label class="checkbox-row"><input v-model="replayForm.explicit_reply_to_bot" type="checkbox" /> <span>引用机器人</span></label>
            <label class="checkbox-row"><input v-model="replayForm.shadow_mode" type="checkbox" /> <span>草稿开启影子模式</span></label>
            <button type="submit" class="btn btn-primary btn-sm" style="margin-left: auto" :disabled="replayBusy">
              <AppIcon name="zap" :size="13" />
              <span>{{ replayBusy ? "对比推演中..." : "运行 A/B 回放" }}</span>
            </button>
          </div>
        </form>

        <div v-if="replayResult" class="stack" style="gap: 10px">
          <div class="row-between">
            <span class="field-label">A/B 对比结果</span>
            <span class="badge" :class="replayResult.changed ? 'badge-warn' : 'badge-accent'">
              {{ replayResult.changed ? "策略结论发生变化" : "决策结论一致" }}
            </span>
          </div>
          <div class="grid-2" style="gap: 10px">
            <div class="diff-pane is-before stack" style="gap: 6px">
              <strong>当前线上</strong>
              <div>
                结论：{{ replayResult.current?.decision?.should_reply ? "参与回复" : "保持旁听" }}
                （p={{ Number(replayResult.current?.decision?.join_probability ?? 0).toFixed(2) }}）
              </div>
              <div class="muted">防抖 {{ replayResult.current?.debounce_ms ?? 0 }}ms · 总耗时 {{ replayResult.current?.total_ms ?? 0 }}ms</div>
              <div class="muted">{{ replayResult.current?.decision?.reason || "—" }}</div>
            </div>
            <div class="diff-pane is-after stack" style="gap: 6px">
              <strong>草稿配置</strong>
              <div>
                结论：{{ replayResult.draft?.decision?.should_reply ? "参与回复" : "保持旁听" }}
                （p={{ Number(replayResult.draft?.decision?.join_probability ?? 0).toFixed(2) }}）
              </div>
              <div class="muted">防抖 {{ replayResult.draft?.debounce_ms ?? 0 }}ms · 总耗时 {{ replayResult.draft?.total_ms ?? 0 }}ms</div>
              <div class="muted">{{ replayResult.draft?.decision?.reason || "—" }}</div>
            </div>
          </div>
          <div v-if="replayResult.draft?.timeline?.length" class="stack" style="gap: 5px">
            <span class="field-label">草稿拟人分段气泡时间轴</span>
            <div v-for="(seg, idx) in replayResult.draft.timeline" :key="idx" class="card-subtle row-between" style="padding: 7px 10px">
              <span style="font-size: 12.5px">第 {{ idx + 1 }} 段：{{ seg.text }}</span>
              <span class="badge mono">等待 {{ seg.delay_ms }}ms · 输入 {{ seg.typing_ms }}ms</span>
            </div>
          </div>
        </div>
      </section>

      <!-- Decision Trace Timeline -->
      <section class="card stack">
        <div class="card-header" style="margin-bottom: 0">
          <div>
            <h3 class="card-title">参与决策追踪日志</h3>
            <p class="card-desc">完整记录每次回合决策结果、后端来源、概率与理由。</p>
          </div>
          <span class="badge">{{ decisions.items?.length ?? 0 }} 条</span>
        </div>

        <div v-if="decisions.items?.length" class="timeline" style="max-height: 480px; overflow-y: auto">
          <div v-for="(d, idx) in decisions.items" :key="d.id ?? idx" class="timeline-item">
            <span class="timeline-dot" :class="{ 'is-info': !d.should_reply }" />
            <div class="row-between">
              <div class="row">
                <span class="badge" :class="d.should_reply ? 'badge-accent' : ''">
                  {{ d.should_reply ? "回复" : "旁听" }}
                </span>
                <span v-if="d.backend" class="badge mono">{{ d.backend }}</span>
                <span v-if="d.join_probability != null" class="badge mono">
                  p={{ Number(d.join_probability).toFixed(2) }}
                </span>
              </div>
              <span class="mono muted" style="font-size: 11px">{{ formatTs(d.timestamp) }}</span>
            </div>
            <div style="font-size: 12.5px; margin-top: 4px; font-weight: 550">{{ d.reason || d.action }}</div>
            <div v-if="d.umo" class="mono muted" style="font-size: 11px; margin-top: 2px">{{ d.umo }}</div>
          </div>
        </div>
        <div v-else class="empty-state">暂无决策追踪日志。</div>
      </section>
    </div>
  </div>
</template>
