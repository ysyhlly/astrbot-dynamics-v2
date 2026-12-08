<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from "vue";
import { apiGet, apiPost } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { useTheme } from "@/composables/useTheme";
import AppIcon from "@/components/AppIcon.vue";

export interface GraphNeighborRef {
  id: string;
  name?: string;
  score: number;
  tone?: string;
  hostile_score?: number;
}

export interface GraphNode {
  id: string;
  name: string;
  message_count: number;
  degree: number;
  weighted_score: number;
  cluster_id: number;
  cluster_label?: string;
  is_center?: boolean;
  top_friends?: GraphNeighborRef[];
  top_rivals?: GraphNeighborRef[];
}

export interface GraphEdge {
  umo?: string;
  source: string;
  target: string;
  source_name?: string;
  target_name?: string;
  score: number;
  hits: number;
  friendly_score: number;
  hostile_score: number;
  directed_hits: number;
  reply_hits: number;
  at_hits: number;
  active_days: number;
  intimacy_level?: string;
  tone?: string;
  reasons?: unknown;
  last_ts?: number;
}

export interface GraphCluster {
  id: number;
  label: string;
  count: number;
}

export interface GraphStats {
  node_count: number;
  edge_count: number;
  cluster_count: number;
  avg_score: number;
  max_score: number;
  total_members?: number;
  total_relations?: number;
}

interface GraphPayload {
  umo?: string;
  mode?: "group" | "ego";
  center_id?: string;
  hops?: number;
  nodes?: GraphNode[];
  edges?: GraphEdge[];
  clusters?: GraphCluster[];
  stats?: GraphStats;
}

interface SimNode extends GraphNode {
  x: number;
  y: number;
  vx: number;
  vy: number;
  r: number;
  deg: number;
  pinned?: boolean;
}

const props = defineProps<{
  apiPrefix: string;
  umo: string;
  focusMemberId?: string;
  focusMemberName?: string;
}>();

const emit = defineEmits<{
  "focus-member": [memberId: string, memberName?: string];
  "clear-focus": [];
  "adjust-edge": [edge: GraphEdge];
  "jump-traits": [memberId: string, memberName?: string];
  "jump-biography": [memberId: string, memberName?: string];
}>();

const { theme } = useTheme();

const TONE_OPTIONS: Array<{ id: "all" | "friendly" | "hostile" | "neutral"; label: string }> = [
  { id: "all", label: "全部" },
  { id: "friendly", label: "友好" },
  { id: "hostile", label: "互怼" },
  { id: "neutral", label: "中性" },
];

// Graph query & layout controls
const mode = ref<"group" | "ego">("group");
const centerId = ref("");
const centerLabel = ref("");
const hops = ref<1 | 2>(1);
const topN = ref(36);
const minScore = ref(0);
const spacingPx = ref(56);
const pruneEdges = ref(true);
const toneFilter = ref<"all" | "friendly" | "hostile" | "neutral">("all");
const loading = ref(false);
const errorMsg = ref("");

// Graph data
const graphData = ref<GraphPayload>({
  nodes: [],
  edges: [],
  clusters: [],
  stats: { node_count: 0, edge_count: 0, cluster_count: 0, avg_score: 0, max_score: 0 },
});
const maxAvailableScore = ref(100);

// Real QQ Avatar cache (data:image/jpeg;base64,... -> never taints canvas!)
const avatarDataUrls = reactive<Record<string, string>>({});
const avatarImgCache = new Map<string, HTMLImageElement>();
const avatarRequested = new Set<string>();

// Selection & spotlight state
const selectedNodeId = ref<string | null>(null);
const selectedEdgeKey = ref<string | null>(null);
const highlightClusterId = ref<number | null>(null);
const inspectorOpen = ref(true);

// Canvas & simulation state
const stageEl = ref<HTMLDivElement | null>(null);
const canvasEl = ref<HTMLCanvasElement | null>(null);
const canvasSize = reactive({ width: 820, height: 580 });
const camera = reactive({ x: 0, y: 0, zoom: 1 });

let simNodes: SimNode[] = [];
let simNodeMap = new Map<string, SimNode>();
let simEdges: GraphEdge[] = [];
let prunedEdgeKeys = new Set<string>();
let adjacencyMap = new Map<string, Set<string>>();
let simAlpha = 0;
let rafId: number | null = null;
let resizeObserver: ResizeObserver | null = null;
let reloadTimer: number | null = null;

// Pointer interaction state
let hoveredNodeId: string | null = null;
let hoveredEdgeKey: string | null = null;
let draggingNode: SimNode | null = null;
let isPanning = false;
let pointerDownScreen = { x: 0, y: 0 };
let lastPointerScreen = { x: 0, y: 0 };
let pointerMoved = false;

const isDark = computed(() => theme.value === "night");

const palette = computed(() =>
  isDark.value
    ? {
        bg: "#0c1412",
        dot: "#1d312a",
        surface: "#172621",
        surfaceStrong: "#1f342d",
        border: "#2a453b",
        text: "#e7f2eb",
        muted: "#8ea89b",
        friendly: "#8fd1a6",
        hostile: "#e57b73",
        neutral: "#6f877b",
        centerGlow: "rgba(143, 209, 166, 0.3)",
        shadow: "rgba(0, 0, 0, 0.45)",
        clusters: ["#8fd1a6", "#e09a6c", "#7bb6db", "#b89be0", "#d9b968", "#6fd0c4", "#e087a2", "#a5c97a"],
      }
    : {
        bg: "#f3f4ef",
        dot: "#d7dfd6",
        surface: "#fcfdfb",
        surfaceStrong: "#ffffff",
        border: "#cfd8ce",
        text: "#192922",
        muted: "#5b6c63",
        friendly: "#246246",
        hostile: "#b84a42",
        neutral: "#7d8e84",
        centerGlow: "rgba(36, 98, 70, 0.22)",
        shadow: "rgba(25, 41, 34, 0.14)",
        clusters: ["#246246", "#b8643a", "#3a6b8c", "#7a5899", "#a37b2c", "#2d7d74", "#9e4963", "#567038"],
      }
);

function clusterColor(clusterId: number): string {
  const arr = palette.value.clusters;
  return arr[((clusterId % arr.length) + arr.length) % arr.length];
}

function edgeToneColor(tone?: string): string {
  if (tone === "友好") return palette.value.friendly;
  if (tone === "互怼") return palette.value.hostile;
  return palette.value.neutral;
}

function edgeKey(e: GraphEdge): string {
  return `${e.source}__${e.target}`;
}

/** Surrogate-pair-safe first character so emoji nicknames (🍀, 🦖) never turn into '?' */
function firstChar(name?: string): string {
  const chars = Array.from((name || "").trim());
  if (!chars.length) return "?";
  const c = chars[0];
  return /[a-z]/.test(c) ? c.toUpperCase() : c;
}

/** Surrogate-pair-safe truncation so emojis never split in half */
function truncateLabel(name?: string, maxChars = 8): string {
  const chars = Array.from((name || "").trim());
  if (chars.length <= maxChars) return chars.join("");
  return `${chars.slice(0, maxChars - 1).join("")}…`;
}

function formatReasons(reasons: unknown): string {
  if (reasons == null || reasons === "") return "";
  if (typeof reasons === "string") return reasons;
  if (Array.isArray(reasons)) return reasons.map((x) => String(x)).filter(Boolean).join(" · ");
  try {
    return JSON.stringify(reasons);
  } catch {
    return String(reasons);
  }
}

function formatTs(ts?: number): string {
  if (!ts) return "";
  try {
    return new Date(ts * (ts > 1e12 ? 1 : 1000)).toLocaleString("zh-CN", {
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
    });
  } catch {
    return "";
  }
}

const selectedNode = computed<GraphNode | null>(() => {
  if (!selectedNodeId.value) return null;
  return (graphData.value.nodes ?? []).find((n) => n.id === selectedNodeId.value) ?? null;
});

const selectedEdge = computed<GraphEdge | null>(() => {
  if (!selectedEdgeKey.value) return null;
  return (graphData.value.edges ?? []).find((e) => edgeKey(e) === selectedEdgeKey.value) ?? null;
});

const sliderMaxScore = computed(() => Math.max(10, Math.ceil(maxAvailableScore.value)));

// ==================== QQ Avatar Batch Loader ====================
function resetAvatarCache() {
  avatarRequested.clear();
  avatarImgCache.clear();
  for (const key of Object.keys(avatarDataUrls)) {
    delete avatarDataUrls[key];
  }
}

async function fetchAvatarsForNodes(nodes: GraphNode[]) {
  const requestUmo = props.umo;
  const idsToFetch: string[] = [];
  for (const n of nodes) {
    const id = String(n.id || "").trim();
    if (!id || avatarRequested.has(id) || avatarDataUrls[id]) continue;
    avatarRequested.add(id);
    idsToFetch.push(id);
  }
  if (!idsToFetch.length) return;

  try {
    const res = await apiPost<{ avatars?: Record<string, string> }>(`${props.apiPrefix}/relations/avatars`, {
      umo: requestUmo || undefined,
      member_ids: idsToFetch.slice(0, 100),
    });
    if (requestUmo !== props.umo) return;
    const map = res?.avatars ?? {};
    for (const [id, dataUrl] of Object.entries(map)) {
      if (!dataUrl || typeof dataUrl !== "string") continue;
      avatarDataUrls[id] = dataUrl;
      if (!avatarImgCache.has(id)) {
        const img = new Image();
        img.decoding = "async";
        img.onload = () => {
          if (requestUmo !== props.umo) return;
          avatarImgCache.set(id, img);
          drawFrame();
        };
        img.src = dataUrl;
      }
    }
  } catch {
    if (requestUmo !== props.umo) return;
    // Allow retries on subsequent refresh when avatar endpoint temporarily fails
    for (const id of idsToFetch) {
      if (!avatarDataUrls[id]) avatarRequested.delete(id);
    }
  }
}

// ==================== Data Loading ====================
async function loadGraph() {
  loading.value = true;
  errorMsg.value = "";
  try {
    const res = await apiGet<GraphPayload>(`${props.apiPrefix}/relations/graph`, {
      umo: props.umo || undefined,
      mode: mode.value,
      center_id: mode.value === "ego" ? centerId.value || undefined : undefined,
      hops: mode.value === "ego" ? hops.value : undefined,
      top_n: topN.value,
      min_score: minScore.value > 0 ? minScore.value : 0,
      tone: toneFilter.value,
    });
    graphData.value = res ?? { nodes: [], edges: [], clusters: [] };
    const stMax = Number(res?.stats?.max_score ?? 0);
    if (minScore.value === 0 && stMax > 0) {
      maxAvailableScore.value = Math.max(10, Math.round(stMax * 0.85));
    }
    if (mode.value === "ego" && res?.nodes?.length) {
      const c = res.nodes.find((n) => n.is_center) || res.nodes.find((n) => n.id === centerId.value);
      if (c) centerLabel.value = c.name || c.id;
    }
    if (selectedNodeId.value && !(res?.nodes ?? []).some((n) => n.id === selectedNodeId.value)) {
      selectedNodeId.value = null;
    }
    if (selectedEdgeKey.value && !(res?.edges ?? []).some((e) => edgeKey(e) === selectedEdgeKey.value)) {
      selectedEdgeKey.value = null;
    }
    if (highlightClusterId.value != null && !(res?.clusters ?? []).some((c) => c.id === highlightClusterId.value)) {
      highlightClusterId.value = null;
    }
    initSimulation();
    void fetchAvatarsForNodes(res?.nodes ?? []);
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : String(err);
    pushToast(`加载关系图谱失败：${errorMsg.value}`, "error");
  } finally {
    loading.value = false;
  }
}

function scheduleReload() {
  if (reloadTimer != null) window.clearTimeout(reloadTimer);
  reloadTimer = window.setTimeout(() => {
    reloadTimer = null;
    void loadGraph();
  }, 180);
}

// ==================== Spacious Physics & Hard Collision Engine ====================
function computePrunedEdges(edges: GraphEdge[], maxPerNode = 4): Set<string> {
  const byNode = new Map<string, GraphEdge[]>();
  for (const e of edges) {
    if (!byNode.has(e.source)) byNode.set(e.source, []);
    if (!byNode.has(e.target)) byNode.set(e.target, []);
    byNode.get(e.source)!.push(e);
    byNode.get(e.target)!.push(e);
  }
  const keep = new Set<string>();
  for (const list of byNode.values()) {
    list.sort((a, b) => Number(b.score || 0) - Number(a.score || 0));
    for (const e of list.slice(0, maxPerNode)) {
      keep.add(edgeKey(e));
    }
  }
  return keep;
}

function estimateLabelHalfWidth(node: SimNode): number {
  const label = (node.name || node.id || "").slice(0, 12);
  let px = 16;
  for (const ch of label) {
    px += ch.charCodeAt(0) > 255 ? 11 : 6.5;
  }
  return Math.max(node.r + 8, px * 0.5);
}

function resolveCollisions(passes = 2) {
  const n = simNodes.length;
  const pad = spacingPx.value;
  const halfWidths = simNodes.map(estimateLabelHalfWidth);
  for (let p = 0; p < passes; p++) {
    for (let i = 0; i < n; i++) {
      const a = simNodes[i];
      const hwA = halfWidths[i];
      for (let j = i + 1; j < n; j++) {
        const b = simNodes[j];
        let dx = b.x - a.x;
        let dy = b.y - a.y;
        const minX = hwA + halfWidths[j] + pad * 0.45;
        const minY = a.r + b.r + 24 + pad * 0.45;
        const penX = minX - Math.abs(dx);
        const penY = minY - Math.abs(dy);
        const dist = Math.hypot(dx, dy);
        const minRad = a.r + b.r + pad;

        if (penX <= 0 || penY <= 0) {
          if (dist >= minRad) continue;
        }

        let pushX = 0;
        let pushY = 0;
        if (dist < 0.01) {
          const angle = ((i * 37 + j * 17) % 360) * (Math.PI / 180);
          pushX = Math.cos(angle) * minRad * 0.5;
          pushY = Math.sin(angle) * minRad * 0.5;
        } else if (penX > 0 && penY > 0) {
          // Separate along the shallower rectangular axis to prevent horizontal CJK pill overlap
          if (penX < penY) {
            pushX = (dx >= 0 ? 1 : -1) * penX * 0.52;
          } else {
            pushY = (dy >= 0 ? 1 : -1) * penY * 0.52;
          }
        } else {
          const overlap = (minRad - dist) * 0.54;
          pushX = (dx / dist) * overlap;
          pushY = (dy / dist) * overlap;
        }

        if (a.pinned && !b.pinned) {
          b.x += pushX * 2;
          b.y += pushY * 2;
        } else if (b.pinned && !a.pinned) {
          a.x -= pushX * 2;
          a.y -= pushY * 2;
        } else if (!a.pinned && !b.pinned) {
          a.x -= pushX;
          a.y -= pushY;
          b.x += pushX;
          b.y += pushY;
        }
      }
    }
  }
}

function initSimulation() {
  const nodes = graphData.value.nodes ?? [];
  const edges = graphData.value.edges ?? [];
  simEdges = edges;
  prunedEdgeKeys = computePrunedEdges(edges, 4);
  simNodeMap = new Map();
  adjacencyMap = new Map();

  const degCount = new Map<string, number>();
  for (const n of nodes) {
    adjacencyMap.set(n.id, new Set());
    degCount.set(n.id, 0);
  }
  for (const e of edges) {
    adjacencyMap.get(e.source)?.add(e.target);
    adjacencyMap.get(e.target)?.add(e.source);
    degCount.set(e.source, (degCount.get(e.source) ?? 0) + 1);
    degCount.set(e.target, (degCount.get(e.target) ?? 0) + 1);
  }

  const maxWeight = Math.max(1, ...nodes.map((n) => Number(n.weighted_score || 0)));
  const maxMsg = Math.max(1, ...nodes.map((n) => Number(n.message_count || 0)));

  // Group nodes by cluster for spacious initial island placement
  const clusterGroups = new Map<number, GraphNode[]>();
  for (const n of nodes) {
    if (!clusterGroups.has(n.cluster_id)) clusterGroups.set(n.cluster_id, []);
    clusterGroups.get(n.cluster_id)!.push(n);
  }
  const clusterIds = Array.from(clusterGroups.keys());
  const clusterCount = Math.max(1, clusterIds.length);
  const pad = spacingPx.value;

  // In ego mode, compute score to center for concentric rings
  const centerEdgeScore = new Map<string, number>();
  if (mode.value === "ego") {
    for (const e of edges) {
      if (e.source === centerId.value) centerEdgeScore.set(e.target, e.score);
      else if (e.target === centerId.value) centerEdgeScore.set(e.source, e.score);
    }
  }

  const nodeRadius = (n: GraphNode) => {
    const scoreNorm = Math.sqrt(Math.max(0, n.weighted_score || 0) / maxWeight);
    const msgNorm = Math.sqrt(Math.max(0, n.message_count || 0) / maxMsg);
    return Math.round(18 + (scoreNorm * 0.7 + msgNorm * 0.3) * 14 + (n.is_center ? 6 : 0));
  };

  if (mode.value === "ego") {
    const oneHop = nodes
      .filter((n) => !n.is_center && centerEdgeScore.has(n.id))
      .sort((a, b) => (centerEdgeScore.get(b.id) ?? 0) - (centerEdgeScore.get(a.id) ?? 0));
    const twoHop = nodes.filter((n) => !n.is_center && !centerEdgeScore.has(n.id));
    const innerRingCount = Math.min(10, oneHop.length);
    const innerRing = oneHop.slice(0, innerRingCount);
    const middleRing = oneHop.slice(innerRingCount);

    const posMap = new Map<string, { x: number; y: number }>();
    const innerR = Math.max(185, innerRing.length * (pad * 0.42 + 12));
    innerRing.forEach((n, i) => {
      const a = (i / Math.max(1, innerRing.length)) * Math.PI * 2 - Math.PI / 2;
      posMap.set(n.id, { x: Math.cos(a) * innerR, y: Math.sin(a) * innerR });
    });
    const midR = innerR + 135 + pad * 0.8;
    middleRing.forEach((n, i) => {
      const a = (i / Math.max(1, middleRing.length)) * Math.PI * 2 - Math.PI / 2 + 0.25;
      posMap.set(n.id, { x: Math.cos(a) * midR, y: Math.sin(a) * midR });
    });
    const outerR = (middleRing.length ? midR : innerR) + 145 + pad * 0.8;
    twoHop.forEach((n, i) => {
      const a = (i / Math.max(1, twoHop.length)) * Math.PI * 2;
      posMap.set(n.id, { x: Math.cos(a) * outerR, y: Math.sin(a) * outerR });
    });

    simNodes = nodes.map((n) => {
      const p = n.is_center ? { x: 0, y: 0 } : posMap.get(n.id) ?? { x: 200, y: 0 };
      const sn: SimNode = {
        ...n,
        x: p.x,
        y: p.y,
        vx: 0,
        vy: 0,
        r: nodeRadius(n),
        deg: Math.max(1, degCount.get(n.id) ?? 1),
        pinned: Boolean(n.is_center),
      };
      simNodeMap.set(sn.id, sn);
      return sn;
    });
  } else {
    // Spacious phyllotaxis / golden-spiral placement inside each cluster island
    const islandSpread = clusterCount > 1 ? Math.max(260, Math.sqrt(nodes.length) * (54 + pad * 0.65)) : 0;
    const posMap = new Map<string, { x: number; y: number }>();

    clusterIds.forEach((cid, cIdx) => {
      const members = (clusterGroups.get(cid) ?? []).sort(
        (a, b) => Number(b.weighted_score || 0) - Number(a.weighted_score || 0)
      );
      const baseAngle = (cIdx / clusterCount) * Math.PI * 2 - Math.PI / 4;
      const cx = clusterCount > 1 ? Math.cos(baseAngle) * islandSpread : 0;
      const cy = clusterCount > 1 ? Math.sin(baseAngle) * islandSpread : 0;
      const spacingStep = 56 + pad * 0.82;
      members.forEach((m, k) => {
        const spiralR = k === 0 ? 0 : spacingStep * Math.sqrt(k);
        const angle = k * 2.399963229728653;
        posMap.set(m.id, {
          x: cx + Math.cos(angle) * spiralR,
          y: cy + Math.sin(angle) * spiralR,
        });
      });
    });

    simNodes = nodes.map((n) => {
      const p = posMap.get(n.id) ?? { x: 0, y: 0 };
      const sn: SimNode = {
        ...n,
        x: p.x,
        y: p.y,
        vx: 0,
        vy: 0,
        r: nodeRadius(n),
        deg: Math.max(1, degCount.get(n.id) ?? 1),
        pinned: false,
      };
      simNodeMap.set(sn.id, sn);
      return sn;
    });
  }

  // Run 140 fast pre-settle ticks + 12 hard collision relaxation passes so first paint is spacious & calm!
  simAlpha = mode.value === "ego" ? 0.45 : 0.95;
  const preTicks = mode.value === "ego" ? 65 : 140;
  for (let i = 0; i < preTicks; i++) {
    stepPhysics();
  }
  resolveCollisions(12);
  simAlpha = 0.04;
  fitView();
  startLoop();
}

function stepPhysics() {
  const n = simNodes.length;
  if (n === 0) return;

  const alpha = simAlpha;
  const pad = spacingPx.value;
  const baseRepulsion = 21000 * (0.65 + pad / 80);
  const maxEdgeScore = Math.max(1, ...simEdges.map((e) => Number(e.score || 1)));

  // 1. Spacious pairwise repulsion
  for (let i = 0; i < n; i++) {
    const a = simNodes[i];
    for (let j = i + 1; j < n; j++) {
      const b = simNodes[j];
      let dx = b.x - a.x;
      let dy = b.y - a.y;
      let distSq = dx * dx + dy * dy;
      if (distSq < 4) {
        dx = (i % 2 === 0 ? 1 : -1) * 2;
        dy = (j % 2 === 0 ? 1 : -1) * 2;
        distSq = dx * dx + dy * dy;
      }
      const dist = Math.sqrt(distSq);
      const sameCluster = a.cluster_id === b.cluster_id;
      const repFactor = sameCluster ? baseRepulsion * 0.92 : baseRepulsion * 1.48;
      const force = (repFactor / (distSq + 900)) * alpha;
      const fx = (dx / dist) * force;
      const fy = (dy / dist) * force;
      if (!a.pinned) {
        a.vx -= fx;
        a.vy -= fy;
      }
      if (!b.pinned) {
        b.vx += fx;
        b.vy += fy;
      }
    }
  }

  // 2. Degree-normalized edge springs (prevents dense 25+ member cliques from collapsing!)
  const activeEdges = mode.value === "ego" ? simEdges : simEdges.filter((e) => prunedEdgeKeys.has(edgeKey(e)));
  for (const e of activeEdges) {
    const a = simNodeMap.get(e.source);
    const b = simNodeMap.get(e.target);
    if (!a || !b) continue;
    const dx = b.x - a.x;
    const dy = b.y - a.y;
    const dist = Math.sqrt(dx * dx + dy * dy) || 1;
    const norm = Math.log1p(Math.max(0, e.score)) / Math.log1p(maxEdgeScore);
    const idealLen =
      mode.value === "ego" && (a.is_center || b.is_center)
        ? 170 + pad * 1.15 + (1 - norm) * 115
        : a.cluster_id === b.cluster_id
          ? 125 + pad * 1.25 + (1 - norm) * 75
          : 235 + pad * 1.4 + (1 - norm) * 95;
    const degScale = 1 / Math.sqrt(Math.max(1, a.deg * b.deg));
    const stiffness = (0.042 + norm * 0.048) * degScale * alpha;
    const delta = (dist - idealLen) * stiffness;
    const fx = (dx / dist) * delta;
    const fy = (dy / dist) * delta;
    if (!a.pinned) {
      a.vx += fx;
      a.vy += fy;
    }
    if (!b.pinned) {
      b.vx -= fx;
      b.vy -= fy;
    }
  }

  // 3. Gentle centering gravity + damping
  const gravity = mode.value === "ego" ? 0.008 : 0.012;
  for (const node of simNodes) {
    if (node.pinned) {
      node.vx = 0;
      node.vy = 0;
      continue;
    }
    node.vx += -node.x * gravity * alpha;
    node.vy += -node.y * gravity * alpha;
    node.vx *= 0.8;
    node.vy *= 0.8;
    const maxStep = 24;
    const speed = Math.sqrt(node.vx * node.vx + node.vy * node.vy);
    if (speed > maxStep) {
      node.vx = (node.vx / speed) * maxStep;
      node.vy = (node.vy / speed) * maxStep;
    }
    node.x += node.vx;
    node.y += node.vy;
  }

  // 4. Hard pairwise collision separation every tick
  resolveCollisions(2);

  simAlpha = Math.max(0, simAlpha * 0.968);
}

let spacingFitTimer: number | null = null;

function onSpacingChange() {
  if (!simNodes.length) return;
  // Let requestAnimationFrame smoothly converge instead of blocking the slider with 24 sync O(N^2) ticks
  simAlpha = Math.max(simAlpha, 0.55);
  resolveCollisions(1);
  startLoop();
  if (spacingFitTimer !== null) window.clearTimeout(spacingFitTimer);
  spacingFitTimer = window.setTimeout(() => {
    spacingFitTimer = null;
    if (simNodes.length) fitView();
  }, 180);
}

function reheatLayout() {
  simAlpha = 0.85;
  for (const node of simNodes) {
    if (!node.pinned) {
      node.vx += (Math.random() - 0.5) * 24;
      node.vy += (Math.random() - 0.5) * 24;
    }
  }
  startLoop();
}

function fitView() {
  if (!simNodes.length) {
    camera.x = 0;
    camera.y = 0;
    camera.zoom = 1;
    drawFrame();
    return;
  }
  let minX = Infinity;
  let maxX = -Infinity;
  let minY = Infinity;
  let maxY = -Infinity;
  for (const n of simNodes) {
    minX = Math.min(minX, n.x - n.r - 56);
    maxX = Math.max(maxX, n.x + n.r + 56);
    minY = Math.min(minY, n.y - n.r - 40);
    maxY = Math.max(maxY, n.y + n.r + 54);
  }
  const spanX = Math.max(160, maxX - minX);
  const spanY = Math.max(160, maxY - minY);
  const pad = 34;
  const availW = Math.max(200, canvasSize.width - pad * 2);
  const availH = Math.max(200, canvasSize.height - pad * 2);
  const z = Math.min(1.45, Math.max(0.26, Math.min(availW / spanX, availH / spanY)));
  camera.zoom = z;
  camera.x = -((minX + maxX) / 2);
  camera.y = -((minY + maxY) / 2);
  drawFrame();
}

function startLoop() {
  if (rafId != null) return;
  const tick = () => {
    if (simAlpha > 0.005 || draggingNode) {
      stepPhysics();
      drawFrame();
      rafId = window.requestAnimationFrame(tick);
    } else {
      resolveCollisions(4);
      drawFrame();
      rafId = null;
    }
  };
  rafId = window.requestAnimationFrame(tick);
}

// ==================== Rendering ====================
function screenToWorld(sx: number, sy: number) {
  return {
    x: (sx - canvasSize.width / 2) / camera.zoom - camera.x,
    y: (sy - canvasSize.height / 2) / camera.zoom - camera.y,
  };
}

function drawRoundedRect(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  w: number,
  h: number,
  r: number
) {
  const rad = Math.min(r, w / 2, h / 2);
  ctx.beginPath();
  ctx.moveTo(x + rad, y);
  ctx.arcTo(x + w, y, x + w, y + h, rad);
  ctx.arcTo(x + w, y + h, x, y + h, rad);
  ctx.arcTo(x, y + h, x, y, rad);
  ctx.arcTo(x, y, x + w, y, rad);
  ctx.closePath();
}

function visibleEdgesForRender(focusNode: string | null, focusEdgeKey: string | null): GraphEdge[] {
  if (!pruneEdges.value) return simEdges;
  return simEdges.filter((e) => {
    const k = edgeKey(e);
    if (prunedEdgeKeys.has(k)) return true;
    if (focusNode && (e.source === focusNode || e.target === focusNode)) return true;
    if (focusEdgeKey && k === focusEdgeKey) return true;
    return false;
  });
}

function renderGraphToContext(
  ctx: CanvasRenderingContext2D,
  width: number,
  height: number,
  camX: number,
  camY: number,
  camZoom: number,
  interactive: boolean
) {
  const pal = palette.value;
  ctx.save();

  // 1. Background + Subtle Dot Grid
  ctx.fillStyle = pal.bg;
  ctx.fillRect(0, 0, width, height);

  const step = 30 * Math.max(0.55, Math.min(1.8, camZoom));
  const ox = ((width / 2 + camX * camZoom) % step + step) % step;
  const oy = ((height / 2 + camY * camZoom) % step + step) % step;
  ctx.fillStyle = pal.dot;
  for (let gx = ox; gx < width; gx += step) {
    for (let gy = oy; gy < height; gy += step) {
      ctx.beginPath();
      ctx.arc(gx, gy, 1.1, 0, Math.PI * 2);
      ctx.fill();
    }
  }

  ctx.translate(width / 2, height / 2);
  ctx.scale(camZoom, camZoom);
  ctx.translate(camX, camY);

  const focusNode = interactive ? hoveredNodeId || selectedNodeId.value : null;
  const focusEdge = interactive ? hoveredEdgeKey || selectedEdgeKey.value : null;
  const activeCluster = interactive ? highlightClusterId.value : null;

  const focusEdgeObj = focusEdge ? simEdges.find((e) => edgeKey(e) === focusEdge) ?? null : null;
  const hasSpotlight = Boolean(focusNode || focusEdgeObj || activeCluster != null);

  const isNodeFocused = (n: SimNode): boolean => {
    if (!hasSpotlight) return true;
    if (focusNode) return n.id === focusNode || (adjacencyMap.get(focusNode)?.has(n.id) ?? false);
    if (focusEdgeObj) return n.id === focusEdgeObj.source || n.id === focusEdgeObj.target;
    if (activeCluster != null) return n.cluster_id === activeCluster;
    return true;
  };

  const isEdgeFocused = (e: GraphEdge): boolean => {
    if (!hasSpotlight) return true;
    if (focusNode) return e.source === focusNode || e.target === focusNode;
    if (focusEdgeObj) return edgeKey(e) === edgeKey(focusEdgeObj);
    if (activeCluster != null) {
      const a = simNodeMap.get(e.source);
      const b = simNodeMap.get(e.target);
      return Boolean(a && b && a.cluster_id === activeCluster && b.cluster_id === activeCluster);
    }
    return true;
  };

  // 2. Edges (weakest first, strongest / focused on top)
  const edgesToDraw = visibleEdgesForRender(focusNode, focusEdge).sort(
    (a, b) => Number(a.score || 0) - Number(b.score || 0)
  );
  const maxScore = Math.max(1, ...simEdges.map((e) => Number(e.score || 1)));

  for (const e of edgesToDraw) {
    const a = simNodeMap.get(e.source);
    const b = simNodeMap.get(e.target);
    if (!a || !b) continue;
    const focused = isEdgeFocused(e);
    const isSel = interactive && selectedEdgeKey.value === edgeKey(e);
    const norm = Math.sqrt(Math.max(0, e.score) / maxScore);
    const lineW = (1.15 + norm * 3.4) / Math.pow(camZoom, 0.22);

    ctx.save();
    ctx.globalAlpha = focused
      ? isSel
        ? 0.96
        : hasSpotlight
          ? 0.78 + norm * 0.2
          : 0.34 + norm * 0.44
      : 0.08;
    ctx.strokeStyle = edgeToneColor(e.tone);
    ctx.lineWidth = isSel ? lineW + 1.6 : lineW;
    ctx.lineCap = "round";
    ctx.beginPath();
    const mx = (a.x + b.x) / 2;
    const my = (a.y + b.y) / 2;
    const dx = b.x - a.x;
    const dy = b.y - a.y;
    const curve = 0.055;
    ctx.moveTo(a.x, a.y);
    ctx.quadraticCurveTo(mx - dy * curve, my + dx * curve, b.x, b.y);
    ctx.stroke();
    ctx.restore();
  }

  // 3. Nodes (dimmed first, focused on top)
  const orderedNodes = [...simNodes].sort((a, b) => Number(isNodeFocused(a)) - Number(isNodeFocused(b)));

  for (const n of orderedNodes) {
    const focused = isNodeFocused(n);
    const isSelected = interactive && selectedNodeId.value === n.id;
    const isHovered = interactive && hoveredNodeId === n.id;
    const ringColor = clusterColor(n.cluster_id);
    const avatarImg = avatarImgCache.get(n.id);
    const hasAvatar = Boolean(avatarImg && avatarImg.complete && avatarImg.naturalWidth > 0);

    ctx.save();
    ctx.globalAlpha = focused ? 1 : 0.16;

    // Halo for center / selected / hovered
    if (n.is_center || isSelected || isHovered) {
      ctx.beginPath();
      ctx.arc(n.x, n.y, n.r + (n.is_center ? 10 : 7), 0, Math.PI * 2);
      ctx.fillStyle = n.is_center ? pal.centerGlow : `${ringColor}36`;
      ctx.fill();
    }

    // Soft drop shadow + base disc
    ctx.save();
    ctx.shadowColor = pal.shadow;
    ctx.shadowBlur = 10;
    ctx.shadowOffsetY = 2;
    ctx.beginPath();
    ctx.arc(n.x, n.y, n.r, 0, Math.PI * 2);
    ctx.fillStyle = hasAvatar ? pal.surfaceStrong : n.is_center ? ringColor : pal.surfaceStrong;
    ctx.fill();
    ctx.restore();

    // Real circular QQ avatar inside node
    if (hasAvatar && avatarImg) {
      const innerR = Math.max(6, n.r - 2.2);
      ctx.save();
      ctx.beginPath();
      ctx.arc(n.x, n.y, innerR, 0, Math.PI * 2);
      ctx.clip();
      ctx.drawImage(avatarImg, n.x - innerR, n.y - innerR, innerR * 2, innerR * 2);
      ctx.restore();
    } else {
      // Surrogate-pair-safe monogram fallback
      const monoSize = Math.max(12, Math.round(n.r * 0.78));
      ctx.font = `700 ${monoSize}px "PingFang SC", "Microsoft YaHei", "Segoe UI Emoji", system-ui, sans-serif`;
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillStyle = n.is_center ? (isDark.value ? "#0c1412" : "#ffffff") : ringColor;
      ctx.fillText(firstChar(n.name || n.id), n.x, n.y + 0.5);
    }

    // Crisp outer cluster ring
    ctx.beginPath();
    ctx.arc(n.x, n.y, n.r, 0, Math.PI * 2);
    ctx.lineWidth = isSelected || n.is_center ? 3.8 : 3.0;
    ctx.strokeStyle = ringColor;
    ctx.stroke();

    // Label pill beneath node
    const shortName = truncateLabel(n.name || n.id, 8);
    const labelFont = Math.max(11, Math.min(13.5, 12.2 / Math.pow(camZoom, 0.16)));
    ctx.font = `${isSelected || n.is_center ? 700 : 500} ${labelFont}px "PingFang SC", "Microsoft YaHei", "Segoe UI Emoji", system-ui, sans-serif`;
    const textW = ctx.measureText(shortName).width;
    const padX = 8;
    const pillW = textW + padX * 2;
    const pillH = labelFont + 7;
    const pillX = n.x - pillW / 2;
    const pillY = n.y + n.r + 6;

    drawRoundedRect(ctx, pillX, pillY, pillW, pillH, 7);
    ctx.fillStyle = isDark.value ? "rgba(23, 38, 33, 0.94)" : "rgba(252, 253, 251, 0.94)";
    ctx.fill();
    ctx.lineWidth = isSelected ? 1.5 : 1;
    ctx.strokeStyle = isSelected ? ringColor : pal.border;
    ctx.stroke();

    ctx.fillStyle = pal.text;
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(shortName, n.x, pillY + pillH / 2 + 0.5);

    ctx.restore();
  }

  ctx.restore();
}

function drawFrame() {
  const canvas = canvasEl.value;
  if (!canvas) return;
  const ctx = canvas.getContext("2d");
  if (!ctx) return;

  const dpr = window.devicePixelRatio || 1;
  const targetW = Math.max(1, Math.round(canvasSize.width * dpr));
  const targetH = Math.max(1, Math.round(canvasSize.height * dpr));
  if (canvas.width !== targetW || canvas.height !== targetH) {
    canvas.width = targetW;
    canvas.height = targetH;
  }

  ctx.save();
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  renderGraphToContext(ctx, canvasSize.width, canvasSize.height, camera.x, camera.y, camera.zoom, true);
  ctx.restore();
}

// ==================== Hit Testing & Pointer Events ====================
function findNodeAt(wx: number, wy: number): SimNode | null {
  for (let i = simNodes.length - 1; i >= 0; i--) {
    const n = simNodes[i];
    const dx = wx - n.x;
    const dy = wy - n.y;
    if (dx * dx + dy * dy <= (n.r + 6) * (n.r + 6)) return n;
  }
  return null;
}

function distToSegment(px: number, py: number, ax: number, ay: number, bx: number, by: number): number {
  const abx = bx - ax;
  const aby = by - ay;
  const lenSq = abx * abx + aby * aby;
  if (lenSq < 1e-6) return Math.hypot(px - ax, py - ay);
  const t = Math.max(0, Math.min(1, ((px - ax) * abx + (py - ay) * aby) / lenSq));
  return Math.hypot(px - (ax + t * abx), py - (ay + t * aby));
}

function findEdgeAt(wx: number, wy: number): GraphEdge | null {
  const tol = 9 / Math.max(0.35, camera.zoom);
  const edges = visibleEdgesForRender(hoveredNodeId || selectedNodeId.value, selectedEdgeKey.value);
  let best: GraphEdge | null = null;
  let bestDist = tol;
  for (const e of edges) {
    const a = simNodeMap.get(e.source);
    const b = simNodeMap.get(e.target);
    if (!a || !b) continue;
    const d = distToSegment(wx, wy, a.x, a.y, b.x, b.y);
    if (d < bestDist) {
      bestDist = d;
      best = e;
    }
  }
  return best;
}

const activePointers = new Map<number, { x: number; y: number }>();
let lastPinchDist = 0;
let canvasZoomActive = false;

function getLocalCoords(ev: MouseEvent | PointerEvent | WheelEvent) {
  const rect = canvasEl.value?.getBoundingClientRect();
  if (!rect) return { sx: 0, sy: 0 };
  return { sx: ev.clientX - rect.left, sy: ev.clientY - rect.top };
}

function onPointerDown(ev: PointerEvent) {
  if (ev.pointerType === "mouse" && ev.button !== 0) return;
  canvasZoomActive = true;
  const { sx, sy } = getLocalCoords(ev);
  activePointers.set(ev.pointerId, { x: sx, y: sy });
  try {
    canvasEl.value?.setPointerCapture(ev.pointerId);
  } catch {
    // ignore
  }

  if (activePointers.size === 2) {
    // Two-finger pinch zoom: cancel single-pointer drag/pan
    if (draggingNode) {
      if (!(mode.value === "ego" && draggingNode.is_center)) draggingNode.pinned = false;
      draggingNode = null;
    }
    isPanning = false;
    pointerMoved = true;
    const pts = Array.from(activePointers.values());
    lastPinchDist = Math.hypot(pts[1].x - pts[0].x, pts[1].y - pts[0].y);
    return;
  }

  pointerDownScreen = { x: sx, y: sy };
  lastPointerScreen = { x: sx, y: sy };
  pointerMoved = false;

  const { x: wx, y: wy } = screenToWorld(sx, sy);
  const hitNode = findNodeAt(wx, wy);
  if (hitNode) {
    draggingNode = hitNode;
  } else {
    isPanning = true;
  }
}

function onPointerMove(ev: PointerEvent) {
  const { sx, sy } = getLocalCoords(ev);
  if (activePointers.has(ev.pointerId)) {
    activePointers.set(ev.pointerId, { x: sx, y: sy });
  }

  if (activePointers.size === 2) {
    const pts = Array.from(activePointers.values());
    const dist = Math.hypot(pts[1].x - pts[0].x, pts[1].y - pts[0].y);
    if (lastPinchDist > 4 && dist > 4) {
      const midX = (pts[0].x + pts[1].x) * 0.5;
      const midY = (pts[0].y + pts[1].y) * 0.5;
      const before = screenToWorld(midX, midY);
      const factor = dist / lastPinchDist;
      camera.zoom = Math.min(3.2, Math.max(0.24, camera.zoom * factor));
      camera.x = (midX - canvasSize.width / 2) / camera.zoom - before.x;
      camera.y = (midY - canvasSize.height / 2) / camera.zoom - before.y;
      drawFrame();
    }
    lastPinchDist = dist;
    return;
  }

  const dxScreen = sx - lastPointerScreen.x;
  const dyScreen = sy - lastPointerScreen.y;
  if (Math.hypot(sx - pointerDownScreen.x, sy - pointerDownScreen.y) > 4) {
    pointerMoved = true;
  }
  lastPointerScreen = { x: sx, y: sy };

  if (draggingNode && pointerMoved) {
    draggingNode.pinned = true;
    const { x: wx, y: wy } = screenToWorld(sx, sy);
    draggingNode.x = wx;
    draggingNode.y = wy;
    draggingNode.vx = 0;
    draggingNode.vy = 0;
    simAlpha = Math.max(simAlpha, 0.18);
    startLoop();
    return;
  }

  if (isPanning && pointerMoved) {
    camera.x += dxScreen / camera.zoom;
    camera.y += dyScreen / camera.zoom;
    drawFrame();
    return;
  }

  if (ev.pointerType !== "mouse") return;

  const { x: wx, y: wy } = screenToWorld(sx, sy);
  const hitNode = findNodeAt(wx, wy);
  const nextNodeId = hitNode ? hitNode.id : null;
  let nextEdgeKey: string | null = null;
  if (!nextNodeId) {
    const hitEdge = findEdgeAt(wx, wy);
    nextEdgeKey = hitEdge ? edgeKey(hitEdge) : null;
  }

  if (nextNodeId !== hoveredNodeId || nextEdgeKey !== hoveredEdgeKey) {
    hoveredNodeId = nextNodeId;
    hoveredEdgeKey = nextEdgeKey;
    if (canvasEl.value) {
      canvasEl.value.style.cursor = nextNodeId || nextEdgeKey ? "pointer" : "grab";
    }
    drawFrame();
  }
}

function onPointerUp(ev: PointerEvent) {
  activePointers.delete(ev.pointerId);
  if (activePointers.size < 2) lastPinchDist = 0;
  try {
    canvasEl.value?.releasePointerCapture(ev.pointerId);
  } catch {
    // ignore
  }
  const wasDraggingNode = draggingNode;
  if (draggingNode) {
    if (!(mode.value === "ego" && draggingNode.is_center)) {
      draggingNode.pinned = false;
    }
    draggingNode = null;
  }
  isPanning = false;

  if (!pointerMoved) {
    const { sx, sy } = getLocalCoords(ev);
    const { x: wx, y: wy } = screenToWorld(sx, sy);
    const hitNode = wasDraggingNode || findNodeAt(wx, wy);
    if (hitNode) {
      selectedNodeId.value = hitNode.id;
      selectedEdgeKey.value = null;
      highlightClusterId.value = null;
      inspectorOpen.value = true;
    } else {
      const hitEdge = findEdgeAt(wx, wy);
      if (hitEdge) {
        selectedEdgeKey.value = edgeKey(hitEdge);
        selectedNodeId.value = null;
        highlightClusterId.value = null;
        inspectorOpen.value = true;
      } else {
        selectedNodeId.value = null;
        selectedEdgeKey.value = null;
        highlightClusterId.value = null;
      }
    }
    drawFrame();
  }
}

function onPointerLeave() {
  canvasZoomActive = false;
  if (activePointers.size > 0) return;
  if (draggingNode) {
    if (!(mode.value === "ego" && draggingNode.is_center)) {
      draggingNode.pinned = false;
    }
    draggingNode = null;
  }
  isPanning = false;
  if (hoveredNodeId || hoveredEdgeKey) {
    hoveredNodeId = null;
    hoveredEdgeKey = null;
    drawFrame();
  }
}

function onDoubleClick(ev: MouseEvent) {
  const { sx, sy } = getLocalCoords(ev);
  const { x: wx, y: wy } = screenToWorld(sx, sy);
  const hitNode = findNodeAt(wx, wy);
  if (hitNode) {
    enterEgoMode(hitNode.id, hitNode.name);
  }
}

function onWheel(ev: WheelEvent) {
  // Do not hijack normal vertical page scrolling unless Ctrl/Cmd is held or the user clicked into the canvas
  if (!ev.ctrlKey && !ev.metaKey && !canvasZoomActive) return;
  ev.preventDefault();
  const { sx, sy } = getLocalCoords(ev);
  const before = screenToWorld(sx, sy);
  const factor = ev.deltaY < 0 ? 1.12 : 0.89;
  const nextZoom = Math.min(3.2, Math.max(0.24, camera.zoom * factor));
  camera.zoom = nextZoom;
  camera.x = (sx - canvasSize.width / 2) / camera.zoom - before.x;
  camera.y = (sy - canvasSize.height / 2) / camera.zoom - before.y;
  drawFrame();
}

// ==================== Mode & Selection Actions ====================
function enterEgoMode(memberId: string, memberName?: string) {
  mode.value = "ego";
  centerId.value = memberId;
  centerLabel.value = memberName || memberId;
  selectedNodeId.value = memberId;
  selectedEdgeKey.value = null;
  highlightClusterId.value = null;
  emit("focus-member", memberId, memberName || memberId);
  void loadGraph();
}

function returnToGroupMode() {
  mode.value = "group";
  centerId.value = "";
  centerLabel.value = "";
  selectedNodeId.value = null;
  selectedEdgeKey.value = null;
  highlightClusterId.value = null;
  emit("clear-focus");
  void loadGraph();
}

function setHops(next: 1 | 2) {
  if (hops.value === next) return;
  hops.value = next;
  void loadGraph();
}

function setTone(t: "all" | "friendly" | "hostile" | "neutral") {
  toneFilter.value = t;
  void loadGraph();
}

function toggleClusterHighlight(cid: number) {
  selectedNodeId.value = null;
  selectedEdgeKey.value = null;
  highlightClusterId.value = highlightClusterId.value === cid ? null : cid;
  drawFrame();
}

function selectNodeById(id: string) {
  const target = simNodeMap.get(id);
  if (target) {
    selectedNodeId.value = id;
    selectedEdgeKey.value = null;
    highlightClusterId.value = null;
    drawFrame();
  } else {
    enterEgoMode(id);
  }
}

// ==================== 2x Retina PNG Export (with Real Circular QQ Avatars!) ====================
function exportHighResPng() {
  if (!simNodes.length) {
    pushToast("当前画布暂无节点可导出", "info");
    return;
  }
  const outW = 2400;
  const outH = 1600;
  const headerH = 128;
  const footerH = 104;
  const off = document.createElement("canvas");
  off.width = outW;
  off.height = outH;
  const ctx = off.getContext("2d");
  if (!ctx) return;

  const pal = palette.value;
  ctx.fillStyle = pal.bg;
  ctx.fillRect(0, 0, outW, outH);

  let minX = Infinity;
  let maxX = -Infinity;
  let minY = Infinity;
  let maxY = -Infinity;
  for (const n of simNodes) {
    minX = Math.min(minX, n.x - n.r - 64);
    maxX = Math.max(maxX, n.x + n.r + 64);
    minY = Math.min(minY, n.y - n.r - 44);
    maxY = Math.max(maxY, n.y + n.r + 58);
  }
  const spanX = Math.max(180, maxX - minX);
  const spanY = Math.max(180, maxY - minY);
  const plotW = outW - 140;
  const plotH = outH - headerH - footerH - 80;
  const fitZoom = Math.min(2.6, Math.max(0.45, Math.min(plotW / spanX, plotH / spanY)));
  const fitCamX = -((minX + maxX) / 2);
  const fitCamY = -((minY + maxY) / 2);

  ctx.save();
  ctx.beginPath();
  ctx.rect(0, headerH, outW, outH - headerH - footerH);
  ctx.clip();
  ctx.translate(0, headerH);
  renderGraphToContext(ctx, outW, outH - headerH - footerH, fitCamX, fitCamY, fitZoom, false);
  ctx.restore();

  // Header Banner
  ctx.fillStyle = pal.surface;
  ctx.fillRect(0, 0, outW, headerH);
  ctx.strokeStyle = pal.border;
  ctx.lineWidth = 2;
  ctx.beginPath();
  ctx.moveTo(0, headerH);
  ctx.lineTo(outW, headerH);
  ctx.stroke();

  const title =
    mode.value === "ego"
      ? `个人社交关系星图 · ${centerLabel.value || centerId.value}`
      : "群成员社交关系与圈层图谱";
  ctx.fillStyle = pal.text;
  ctx.font = '700 40px "PingFang SC", "Microsoft YaHei", "Segoe UI Emoji", system-ui, sans-serif';
  ctx.textBaseline = "middle";
  ctx.textAlign = "left";
  ctx.fillText(title, 56, 52);

  const st = graphData.value.stats;
  const subtitle = `会话：${props.umo || "全部会话"}  ·  节点 ${st?.node_count ?? simNodes.length}  ·  关系边 ${st?.edge_count ?? simEdges.length}  ·  自动小圈子 ${st?.cluster_count ?? 0}`;
  ctx.fillStyle = pal.muted;
  ctx.font = '500 22px "PingFang SC", "Microsoft YaHei", system-ui, sans-serif';
  ctx.fillText(subtitle, 56, 98);

  // Footer Legend Bar
  const footY = outH - footerH;
  ctx.fillStyle = pal.surface;
  ctx.fillRect(0, footY, outW, footerH);
  ctx.strokeStyle = pal.border;
  ctx.beginPath();
  ctx.moveTo(0, footY);
  ctx.lineTo(outW, footY);
  ctx.stroke();

  let lx = 56;
  const ly = footY + footerH / 2;
  const toneLegends: Array<[string, string]> = [
    ["友好连线", pal.friendly],
    ["互怼连线", pal.hostile],
    ["中性连线", pal.neutral],
  ];
  ctx.font = '600 22px "PingFang SC", "Microsoft YaHei", system-ui, sans-serif';
  for (const [label, col] of toneLegends) {
    ctx.strokeStyle = col;
    ctx.lineWidth = 6;
    ctx.beginPath();
    ctx.moveTo(lx, ly);
    ctx.lineTo(lx + 34, ly);
    ctx.stroke();
    ctx.fillStyle = pal.text;
    ctx.fillText(label, lx + 46, ly);
    lx += 176;
  }

  const topClusters = (graphData.value.clusters ?? []).slice(0, 6);
  for (const cl of topClusters) {
    if (lx > outW - 240) break;
    ctx.beginPath();
    ctx.arc(lx + 10, ly, 9, 0, Math.PI * 2);
    ctx.fillStyle = clusterColor(cl.id);
    ctx.fill();
    const label = `${cl.label} (${cl.count})`;
    ctx.fillStyle = pal.muted;
    ctx.fillText(label, lx + 28, ly);
    lx += ctx.measureText(label).width + 54;
  }

  const dataUrl = off.toDataURL("image/png");
  const a = document.createElement("a");
  a.href = dataUrl;
  const safeName = (mode.value === "ego" ? centerLabel.value || centerId.value : props.umo || "group").replace(
    /[^\w\u4e00-\u9fa5-]+/g,
    "_"
  );
  a.download = `social-relation-graph-${safeName}.png`;
  a.click();
  pushToast("已导出高清 PNG 关系图谱（含真实 QQ 头像）", "success");
}

// ==================== Sync & Lifecycle ====================
function updateCanvasSize() {
  const el = stageEl.value;
  if (!el) return;
  const rect = el.getBoundingClientRect();
  if (rect.width > 60 && rect.height > 60) {
    canvasSize.width = Math.round(rect.width);
    canvasSize.height = Math.round(rect.height);
    drawFrame();
  }
}

watch(
  () => props.umo,
  () => {
    resetAvatarCache();
    minScore.value = 0;
    if (!props.focusMemberId) {
      mode.value = "group";
      centerId.value = "";
      centerLabel.value = "";
    }
    void loadGraph();
  }
);

watch(
  () => props.focusMemberId,
  (nextId) => {
    if (nextId && nextId.trim()) {
      if (mode.value !== "ego" || centerId.value !== nextId) {
        mode.value = "ego";
        centerId.value = nextId;
        centerLabel.value = props.focusMemberName || nextId;
        selectedNodeId.value = nextId;
        selectedEdgeKey.value = null;
        void loadGraph();
      }
    } else if (mode.value === "ego") {
      mode.value = "group";
      centerId.value = "";
      centerLabel.value = "";
      void loadGraph();
    }
  }
);

watch(theme, () => {
  drawFrame();
});

onMounted(async () => {
  if (props.focusMemberId) {
    mode.value = "ego";
    centerId.value = props.focusMemberId;
    centerLabel.value = props.focusMemberName || props.focusMemberId;
  }
  await nextTick();
  updateCanvasSize();
  if (stageEl.value && typeof ResizeObserver !== "undefined") {
    resizeObserver = new ResizeObserver(() => updateCanvasSize());
    resizeObserver.observe(stageEl.value);
  }
  void loadGraph();
});

onBeforeUnmount(() => {
  if (rafId != null) window.cancelAnimationFrame(rafId);
  if (reloadTimer != null) window.clearTimeout(reloadTimer);
  if (spacingFitTimer != null) window.clearTimeout(spacingFitTimer);
  resizeObserver?.disconnect();
});

defineExpose({
  refresh: loadGraph,
  enterEgoMode,
  returnToGroupMode,
});
</script>

<template>
  <div class="stack" style="gap: 12px">
    <!-- Controls Toolbar -->
    <div class="card-subtle srg-toolbar">
      <div class="row" style="flex-wrap: wrap; gap: 8px">
        <!-- Mode Switch -->
        <div class="srg-seg">
          <button
            type="button"
            class="srg-seg-btn"
            :class="{ active: mode === 'group' }"
            @click="returnToGroupMode"
          >
            群核心圈层
          </button>
          <button
            type="button"
            class="srg-seg-btn"
            :class="{ active: mode === 'ego' }"
            :disabled="mode !== 'ego' && !selectedNode"
            :title="selectedNode ? `以 ${selectedNode.name} 为中心查看个人星图` : '双击任意节点或点选成员进入个人星图'"
            @click="selectedNode && enterEgoMode(selectedNode.id, selectedNode.name)"
          >
            个人星图
          </button>
        </div>

        <template v-if="mode === 'ego'">
          <div class="srg-seg">
            <button type="button" class="srg-seg-btn" :class="{ active: hops === 1 }" @click="setHops(1)">
              1 跳
            </button>
            <button type="button" class="srg-seg-btn" :class="{ active: hops === 2 }" @click="setHops(2)">
              2 跳
            </button>
          </div>
          <button type="button" class="btn btn-sm" @click="returnToGroupMode">
            <AppIcon name="undo" :size="12" />
            <span>返回全群圈层</span>
          </button>
        </template>

        <!-- Edge Declutter Toggle -->
        <div class="srg-seg">
          <button
            type="button"
            class="srg-seg-btn"
            :class="{ active: pruneEdges }"
            title="每人仅保留最强 4 条结构连线；悬停或点选任意节点仍会显示其全部连线"
            @click="pruneEdges = true; drawFrame()"
          >
            精简连线
          </button>
          <button
            type="button"
            class="srg-seg-btn"
            :class="{ active: !pruneEdges }"
            title="显示全部关系连线"
            @click="pruneEdges = false; drawFrame()"
          >
            全部连线
          </button>
        </div>

        <!-- Tone Pills -->
        <div class="chip-bar">
          <button
            v-for="t in TONE_OPTIONS"
            :key="t.id"
            type="button"
            class="chip"
            :class="{ active: toneFilter === t.id }"
            @click="setTone(t.id)"
          >
            {{ t.label }}
          </button>
        </div>
      </div>

      <!-- Sliders & Canvas Actions -->
      <div class="row-between" style="flex-wrap: wrap; gap: 10px">
        <div class="row" style="flex-wrap: wrap; gap: 14px">
          <label class="srg-slider">
            <span class="muted">显示人数 <strong class="mono">{{ topN }}</strong></span>
            <input
              v-model.number="topN"
              type="range"
              min="15"
              max="100"
              step="1"
              @input="scheduleReload"
            />
          </label>
          <label class="srg-slider">
            <span class="muted">节点间距 <strong class="mono">{{ spacingPx }}</strong></span>
            <input
              v-model.number="spacingPx"
              type="range"
              min="24"
              max="96"
              step="2"
              @input="onSpacingChange"
            />
          </label>
          <label class="srg-slider">
            <span class="muted">最低亲密度 <strong class="mono">{{ minScore }}</strong></span>
            <input
              v-model.number="minScore"
              type="range"
              min="0"
              :max="sliderMaxScore"
              step="1"
              @input="scheduleReload"
            />
          </label>
        </div>

        <div class="row" style="flex-wrap: wrap; gap: 6px">
          <button type="button" class="btn btn-sm" @click="fitView">
            <AppIcon name="compass" :size="13" />
            <span>适应画布</span>
          </button>
          <button type="button" class="btn btn-sm" @click="reheatLayout">
            <AppIcon name="refresh" :size="13" />
            <span>重新布局</span>
          </button>
          <button type="button" class="btn btn-sm btn-primary" @click="exportHighResPng">
            <AppIcon name="download" :size="13" />
            <span>导出高清 PNG</span>
          </button>
          <button
            type="button"
            class="btn btn-sm btn-ghost"
            :title="inspectorOpen ? '收起右侧详情板' : '展开右侧详情板'"
            @click="inspectorOpen = !inspectorOpen"
          >
            <AppIcon name="panel-left" :size="13" />
          </button>
        </div>
      </div>
    </div>

    <!-- Main Interactive Stage + Linked Inspector -->
    <div class="srg-layout" :class="{ 'inspector-collapsed': !inspectorOpen }">
      <!-- 2D Canvas Stage -->
      <div ref="stageEl" class="srg-stage">
        <canvas
          ref="canvasEl"
          class="srg-canvas"
          style="touch-action: none"
          @pointerdown="onPointerDown"
          @pointermove="onPointerMove"
          @pointerup="onPointerUp"
          @pointercancel="onPointerUp"
          @pointerleave="onPointerLeave"
          @dblclick="onDoubleClick"
          @wheel="onWheel"
        />

        <!-- Floating Status Pill (Top Left) -->
        <div class="srg-stage-overlay is-top-left">
          <span v-if="mode === 'ego'" class="badge badge-accent">
            个人星图 · {{ centerLabel || centerId }}（{{ hops }} 跳）
          </span>
          <span v-else class="badge badge-accent">
            群核心圈层 · {{ graphData.stats?.node_count ?? 0 }} 人 / {{ graphData.stats?.edge_count ?? 0 }} 条关系
          </span>
          <span v-if="loading" class="badge">刷新中...</span>
        </div>

        <!-- Floating Hint Pill (Bottom Left) -->
        <div class="srg-stage-overlay is-bottom-left">
          <span class="muted" style="font-size: 11px">
            Ctrl+滚轮 / 点击画布后滚轮缩放 · 触屏双指缩放 · 拖拽画布/节点 · 双击进入个人星图
          </span>
        </div>

        <!-- Empty / Error Overlay -->
        <div v-if="!loading && !(graphData.nodes?.length)" class="srg-empty-overlay">
          <AppIcon name="users" :size="26" />
          <strong>{{ errorMsg ? "图谱加载异常" : "当前筛选条件下暂无关系节点" }}</strong>
          <span class="muted" style="font-size: 12.5px">
            {{ errorMsg || "尝试降低「最低亲密度」滑块、切换回「全部」语气或选择活跃会话。" }}
          </span>
        </div>
      </div>

      <!-- Right Linked Inspector Board -->
      <aside v-if="inspectorOpen" class="srg-inspector card-subtle stack">
        <!-- 1. Selected Node Inspector -->
        <template v-if="selectedNode">
          <div class="row-between" style="align-items: flex-start">
            <div class="row" style="gap: 9px; min-width: 0">
              <img
                v-if="avatarDataUrls[selectedNode.id]"
                :src="avatarDataUrls[selectedNode.id]"
                :alt="selectedNode.name || selectedNode.id"
                class="srg-avatar-img"
                :style="{ borderColor: clusterColor(selectedNode.cluster_id) }"
              />
              <span
                v-else
                class="srg-avatar"
                :style="{
                  borderColor: clusterColor(selectedNode.cluster_id),
                  color: clusterColor(selectedNode.cluster_id),
                }"
              >
                {{ firstChar(selectedNode.name || selectedNode.id) }}
              </span>
              <div style="min-width: 0">
                <strong style="display: block; font-size: 14px; overflow: hidden; text-overflow: ellipsis">
                  {{ selectedNode.name || selectedNode.id }}
                </strong>
                <span class="mono muted" style="font-size: 11px">{{ selectedNode.id }}</span>
              </div>
            </div>
            <button
              type="button"
              class="btn btn-sm btn-ghost"
              style="padding: 2px 6px"
              title="返回图谱总览"
              @click="selectedNodeId = null; drawFrame()"
            >
              ×
            </button>
          </div>

          <div class="row" style="flex-wrap: wrap; gap: 6px">
            <span class="badge" :style="{ borderColor: clusterColor(selectedNode.cluster_id) }">
              <span class="srg-dot" :style="{ background: clusterColor(selectedNode.cluster_id) }" />
              {{ selectedNode.cluster_label || `圈子 #${selectedNode.cluster_id + 1}` }}
            </span>
            <span v-if="selectedNode.is_center" class="badge badge-accent">星图中心</span>
          </div>

          <div class="srg-mini-kpis">
            <div class="srg-mini-kpi">
              <span class="muted">消息数</span>
              <strong class="mono">{{ selectedNode.message_count ?? 0 }}</strong>
            </div>
            <div class="srg-mini-kpi">
              <span class="muted">连接度</span>
              <strong class="mono">{{ selectedNode.degree ?? 0 }}</strong>
            </div>
            <div class="srg-mini-kpi">
              <span class="muted">总亲密分</span>
              <strong class="mono">{{ Number(selectedNode.weighted_score || 0).toFixed(1) }}</strong>
            </div>
          </div>

          <!-- Top Friends -->
          <div class="stack" style="gap: 6px">
            <span class="field-label">Top 挚友</span>
            <div v-if="selectedNode.top_friends?.length" class="stack" style="gap: 4px">
              <button
                v-for="fr in selectedNode.top_friends.slice(0, 5)"
                :key="fr.id"
                type="button"
                class="srg-peer-row"
                @click="selectNodeById(fr.id)"
              >
                <span class="row" style="gap: 6px; min-width: 0">
                  <img
                    v-if="avatarDataUrls[fr.id]"
                    :src="avatarDataUrls[fr.id]"
                    alt=""
                    class="srg-peer-avatar"
                  />
                  <span v-else class="srg-peer-mono">{{ firstChar(fr.name || fr.id) }}</span>
                  <span style="overflow: hidden; text-overflow: ellipsis; white-space: nowrap">
                    {{ fr.name || fr.id }}
                  </span>
                </span>
                <span class="badge badge-accent mono" style="font-size: 11px; flex-shrink: 0">
                  {{ Number(fr.score || 0).toFixed(1) }}
                </span>
              </button>
            </div>
            <span v-else class="muted" style="font-size: 12px">暂无显著挚友连线。</span>
          </div>

          <!-- Top Rivals -->
          <div v-if="selectedNode.top_rivals?.length" class="stack" style="gap: 6px">
            <span class="field-label">常互怼对象</span>
            <div class="stack" style="gap: 4px">
              <button
                v-for="rv in selectedNode.top_rivals.slice(0, 4)"
                :key="rv.id"
                type="button"
                class="srg-peer-row"
                @click="selectNodeById(rv.id)"
              >
                <span class="row" style="gap: 6px; min-width: 0">
                  <img
                    v-if="avatarDataUrls[rv.id]"
                    :src="avatarDataUrls[rv.id]"
                    alt=""
                    class="srg-peer-avatar"
                  />
                  <span v-else class="srg-peer-mono">{{ firstChar(rv.name || rv.id) }}</span>
                  <span style="overflow: hidden; text-overflow: ellipsis; white-space: nowrap">
                    {{ rv.name || rv.id }}
                  </span>
                </span>
                <span class="badge badge-danger mono" style="font-size: 11px; flex-shrink: 0">
                  互怼 {{ Number(rv.hostile_score ?? rv.score ?? 0).toFixed(1) }}
                </span>
              </button>
            </div>
          </div>

          <!-- Quick Navigation Actions -->
          <div class="stack" style="gap: 6px; margin-top: auto; padding-top: 8px; border-top: 1px solid var(--ds-border)">
            <button
              type="button"
              class="btn btn-sm btn-primary"
              @click="enterEgoMode(selectedNode.id, selectedNode.name)"
            >
              <AppIcon name="compass" :size="13" />
              <span>聚焦个人星图</span>
            </button>
            <div class="grid-2" style="gap: 6px">
              <button
                type="button"
                class="btn btn-sm"
                @click="emit('jump-traits', selectedNode.id, selectedNode.name)"
              >
                查看学习特质
              </button>
              <button
                type="button"
                class="btn btn-sm"
                @click="emit('jump-biography', selectedNode.id, selectedNode.name)"
              >
                查看群史列传
              </button>
            </div>
          </div>
        </template>

        <!-- 2. Selected Edge Inspector -->
        <template v-else-if="selectedEdge">
          <div class="row-between" style="align-items: flex-start">
            <div>
              <span class="field-label">关系连线详情</span>
              <div class="row" style="gap: 6px; margin-top: 5px; flex-wrap: wrap">
                <img
                  v-if="avatarDataUrls[selectedEdge.source]"
                  :src="avatarDataUrls[selectedEdge.source]"
                  alt=""
                  class="srg-peer-avatar"
                />
                <strong style="font-size: 13px">{{ selectedEdge.source_name || selectedEdge.source }}</strong>
                <span class="muted">↔</span>
                <img
                  v-if="avatarDataUrls[selectedEdge.target]"
                  :src="avatarDataUrls[selectedEdge.target]"
                  alt=""
                  class="srg-peer-avatar"
                />
                <strong style="font-size: 13px">{{ selectedEdge.target_name || selectedEdge.target }}</strong>
              </div>
            </div>
            <button
              type="button"
              class="btn btn-sm btn-ghost"
              style="padding: 2px 6px"
              @click="selectedEdgeKey = null; drawFrame()"
            >
              ×
            </button>
          </div>

          <div class="row" style="flex-wrap: wrap; gap: 6px">
            <span v-if="selectedEdge.intimacy_level" class="badge badge-accent">
              {{ selectedEdge.intimacy_level }}
            </span>
            <span
              v-if="selectedEdge.tone"
              class="badge"
              :class="
                selectedEdge.tone === '友好'
                  ? 'badge-accent'
                  : selectedEdge.tone === '互怼'
                    ? 'badge-danger'
                    : 'muted'
              "
            >
              {{ selectedEdge.tone }}
            </span>
            <span class="badge mono">亲密分 {{ Number(selectedEdge.score || 0).toFixed(1) }}</span>
          </div>

          <div class="srg-mini-kpis">
            <div class="srg-mini-kpi">
              <span class="muted">总互动</span>
              <strong class="mono">{{ selectedEdge.hits ?? 0 }}</strong>
            </div>
            <div class="srg-mini-kpi">
              <span class="muted">回复 / @</span>
              <strong class="mono">{{ selectedEdge.reply_hits ?? 0 }} / {{ selectedEdge.at_hits ?? 0 }}</strong>
            </div>
            <div class="srg-mini-kpi">
              <span class="muted">活跃天数</span>
              <strong class="mono">{{ selectedEdge.active_days ?? 0 }}</strong>
            </div>
          </div>

          <div class="row" style="flex-wrap: wrap; gap: 6px">
            <span class="badge">友好 {{ Number(selectedEdge.friendly_score || 0).toFixed(1) }}</span>
            <span class="badge">互怼 {{ Number(selectedEdge.hostile_score || 0).toFixed(1) }}</span>
            <span v-if="selectedEdge.directed_hits" class="badge">定向 {{ selectedEdge.directed_hits }}</span>
          </div>

          <div v-if="formatReasons(selectedEdge.reasons)" class="stack" style="gap: 4px">
            <span class="field-label">互动依据</span>
            <p class="muted" style="margin: 0; font-size: 12px; line-height: 1.5">
              {{ formatReasons(selectedEdge.reasons) }}
            </p>
          </div>

          <div v-if="selectedEdge.last_ts" class="muted mono" style="font-size: 11px">
            最近互动：{{ formatTs(selectedEdge.last_ts) }}
          </div>

          <div class="stack" style="gap: 6px; margin-top: auto; padding-top: 8px; border-top: 1px solid var(--ds-border)">
            <button type="button" class="btn btn-sm btn-primary" @click="emit('adjust-edge', selectedEdge)">
              <AppIcon name="sliders" :size="13" />
              <span>调整亲密度</span>
            </button>
          </div>
        </template>

        <!-- 3. Default Overview & Clickable Cluster Legend -->
        <template v-else>
          <div>
            <span class="field-label">图谱概览</span>
            <p class="muted" style="margin: 4px 0 0; font-size: 12px">
              点击任意头像节点、连线或下方小圈子即可联动聚焦。
            </p>
          </div>

          <div class="srg-overview-grid">
            <div class="srg-mini-kpi">
              <span class="muted">当前节点</span>
              <strong class="mono">{{ graphData.stats?.node_count ?? 0 }}</strong>
            </div>
            <div class="srg-mini-kpi">
              <span class="muted">关系连线</span>
              <strong class="mono">{{ graphData.stats?.edge_count ?? 0 }}</strong>
            </div>
            <div class="srg-mini-kpi">
              <span class="muted">自动小圈子</span>
              <strong class="mono">{{ graphData.stats?.cluster_count ?? 0 }}</strong>
            </div>
            <div class="srg-mini-kpi">
              <span class="muted">平均亲密度</span>
              <strong class="mono">{{ Number(graphData.stats?.avg_score || 0).toFixed(1) }}</strong>
            </div>
          </div>

          <!-- Tone Legend -->
          <div class="stack" style="gap: 6px">
            <span class="field-label">连线语气图例</span>
            <div class="row" style="flex-wrap: wrap; gap: 10px; font-size: 12px">
              <span class="row" style="gap: 5px">
                <span class="srg-line-swatch" :style="{ background: palette.friendly }" />友好
              </span>
              <span class="row" style="gap: 5px">
                <span class="srg-line-swatch" :style="{ background: palette.hostile }" />互怼
              </span>
              <span class="row" style="gap: 5px">
                <span class="srg-line-swatch" :style="{ background: palette.neutral }" />中性
              </span>
            </div>
          </div>

          <!-- Clickable Clusters Legend -->
          <div class="stack" style="gap: 6px; min-height: 0; flex: 1">
            <div class="row-between">
              <span class="field-label">自动识别小圈子（{{ graphData.clusters?.length ?? 0 }}）</span>
              <button
                v-if="highlightClusterId != null"
                type="button"
                class="btn btn-sm btn-ghost"
                style="padding: 1px 6px; font-size: 11px"
                @click="highlightClusterId = null; drawFrame()"
              >
                取消高亮
              </button>
            </div>
            <div v-if="graphData.clusters?.length" class="srg-cluster-list">
              <button
                v-for="cl in graphData.clusters"
                :key="cl.id"
                type="button"
                class="srg-cluster-item"
                :class="{ active: highlightClusterId === cl.id }"
                @click="toggleClusterHighlight(cl.id)"
              >
                <span class="row" style="gap: 7px; min-width: 0">
                  <span class="srg-dot" :style="{ background: clusterColor(cl.id) }" />
                  <span style="overflow: hidden; text-overflow: ellipsis; white-space: nowrap">{{ cl.label }}</span>
                </span>
                <span class="mono muted" style="font-size: 11px">{{ cl.count }} 人</span>
              </button>
            </div>
            <span v-else class="muted" style="font-size: 12px">暂无圈层聚类数据。</span>
          </div>
        </template>
      </aside>
    </div>
  </div>
</template>

<style scoped>
.srg-toolbar {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 12px 14px;
}

.srg-seg {
  display: inline-flex;
  background: var(--ds-surface);
  border: 1px solid var(--ds-border);
  border-radius: var(--ds-pill);
  padding: 2px;
  gap: 2px;
}

.srg-seg-btn {
  border: 0;
  background: transparent;
  color: var(--ds-text-secondary);
  font-size: 12px;
  font-weight: 600;
  padding: 4px 11px;
  border-radius: var(--ds-pill);
  cursor: pointer;
  transition: all 140ms ease;
}

.srg-seg-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.srg-seg-btn.active {
  background: var(--ds-accent);
  color: var(--ds-accent-fg);
}

.srg-slider {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  font-size: 12px;
}

.srg-slider input[type="range"] {
  width: 98px;
  accent-color: var(--ds-accent);
  cursor: pointer;
}

.srg-layout {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 304px;
  gap: 12px;
  align-items: stretch;
}

.srg-layout.inspector-collapsed {
  grid-template-columns: minmax(0, 1fr);
}

.srg-stage {
  position: relative;
  min-height: 580px;
  height: 620px;
  border-radius: var(--ds-radius-md);
  border: 1px solid var(--ds-border);
  overflow: hidden;
  background: var(--ds-canvas);
}

.srg-canvas {
  display: block;
  width: 100%;
  height: 100%;
  cursor: grab;
  user-select: none;
}

.srg-canvas:active {
  cursor: grabbing;
}

.srg-stage-overlay {
  position: absolute;
  pointer-events: none;
  display: flex;
  align-items: center;
  gap: 6px;
}

.srg-stage-overlay.is-top-left {
  top: 12px;
  left: 12px;
}

.srg-stage-overlay.is-bottom-left {
  bottom: 10px;
  left: 12px;
  padding: 3px 9px;
  border-radius: var(--ds-pill);
  background: color-mix(in srgb, var(--ds-surface) 84%, transparent);
  border: 1px solid var(--ds-border);
}

.srg-empty-overlay {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  text-align: center;
  padding: 24px;
  pointer-events: none;
  color: var(--ds-text);
}

.srg-inspector {
  height: 620px;
  overflow-y: auto;
  padding: 14px;
  gap: 12px;
}

.srg-avatar,
.srg-avatar-img {
  width: 40px;
  height: 40px;
  border-radius: 999px;
  border: 2.5px solid var(--ds-accent);
  background: var(--ds-surface);
  flex-shrink: 0;
}

.srg-avatar {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-weight: 700;
  font-size: 15px;
}

.srg-avatar-img {
  object-fit: cover;
  display: block;
}

.srg-peer-avatar,
.srg-peer-mono {
  width: 22px;
  height: 22px;
  border-radius: 999px;
  flex-shrink: 0;
}

.srg-peer-avatar {
  object-fit: cover;
  border: 1px solid var(--ds-border);
  display: block;
}

.srg-peer-mono {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  background: var(--ds-accent-soft);
  color: var(--ds-accent);
  font-size: 11px;
  font-weight: 700;
}

.srg-dot {
  width: 8px;
  height: 8px;
  border-radius: 999px;
  display: inline-block;
  flex-shrink: 0;
}

.srg-line-swatch {
  width: 16px;
  height: 3px;
  border-radius: 99px;
  display: inline-block;
}

.srg-mini-kpis {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 6px;
}

.srg-overview-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 6px;
}

.srg-mini-kpi {
  background: var(--ds-surface);
  border: 1px solid var(--ds-border);
  border-radius: var(--ds-radius-xs);
  padding: 7px 9px;
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 11px;
}

.srg-mini-kpi strong {
  font-size: 14px;
  color: var(--ds-text);
}

.srg-peer-row {
  width: 100%;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 5px 8px;
  border-radius: var(--ds-radius-xs);
  border: 1px solid var(--ds-border);
  background: var(--ds-surface);
  color: var(--ds-text);
  font-size: 12px;
  cursor: pointer;
  transition: border-color 140ms ease, background 140ms ease;
}

.srg-peer-row:hover {
  border-color: var(--ds-accent);
  background: var(--ds-accent-soft);
}

.srg-cluster-list {
  display: flex;
  flex-direction: column;
  gap: 5px;
  overflow-y: auto;
  max-height: 290px;
}

.srg-cluster-item {
  width: 100%;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 6px 9px;
  border-radius: var(--ds-radius-xs);
  border: 1px solid var(--ds-border);
  background: var(--ds-surface);
  color: var(--ds-text);
  font-size: 12px;
  cursor: pointer;
  transition: all 140ms ease;
}

.srg-cluster-item:hover {
  border-color: var(--ds-strong);
}

.srg-cluster-item.active {
  border-color: var(--ds-accent);
  background: var(--ds-accent-soft);
  font-weight: 600;
}

@media (max-width: 1080px) {
  .srg-layout {
    grid-template-columns: minmax(0, 1fr);
  }
  .srg-inspector {
    height: auto;
    max-height: 440px;
  }
}
</style>
