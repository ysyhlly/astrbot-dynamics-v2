<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from "vue";
import { maskedText, topicBriefs, type TopicBrief } from "./topicBrief";
import type { DecisionSnapshot } from "@/composables/decisionSnapshots";
import {
  adjacentNode, buildGraph, groupScope, inFilter, inTopic, layoutGraph, outcomes, showCaption, snapshotGraph, summary,
  type Filter, type GraphPayload, type Kind, type ThreadRuntime, type Vertex,
} from "./threadGraph";

const props = defineProps<{
  scope: string;
  graph: GraphPayload | null;
  records: DecisionSnapshot[];
  replayRecords: DecisionSnapshot[];
  snapshotTextVisible: boolean;
  replayError: boolean;
  runtime?: ThreadRuntime;
  busy: boolean;
  graphError: boolean;
  snapshotError: boolean;
  active?: DecisionSnapshot | null;
}>();
const emit = defineEmits<{ inspect: [snapshot: DecisionSnapshot]; refresh: [] }>();
const isGroup = computed(() => groupScope(props.scope));
const history = ref(false);
const filter = ref<Filter>("all");
const topic = ref<string | null>("");
const selectedId = ref("");
const width = ref(880);
const viewport = ref<HTMLDivElement>();
const rail = ref<HTMLDivElement>();
const uid = "dynamics-thread-edge";
const kindLabels: Record<Kind, string> = {
  plugin: "插件推断", weak: "弱关联", reply: "明确引用", mention: "点名", inferred_reply: "推断回复",
  link: "ThreadLM 接话", self: "本人接续", hint: "话题参考", answer: "问答接续",
};
const kinds: Kind[] = ["reply", "plugin", "weak", "mention", "inferred_reply", "answer", "link", "self", "hint"];
const labels: Record<Filter,string> = { all: "全部消息", plugin: "插件推断", model: "ThreadLM", adopted: "采纳补判", hint: "弱关联与参考", actor: "仅识别对象" };
const runtimeText = computed(() => {
  const rt = props.runtime;
  if (!rt || typeof rt.enabled !== "boolean") return "运行状态未知";
  if (!rt.enabled) return "未启用";
  return rt.loaded ? "已就绪" : "尚未加载";
});
const model = computed(() => buildGraph(
  history.value ? snapshotGraph(props.replayRecords, props.scope) : props.graph,
  history.value ? props.replayRecords : props.records, props.scope,
));
const view = computed(() => layoutGraph(model.value,filter.value,topic.value,width.value));
const tabs = computed(() => (Object.keys(labels) as Filter[]).filter(key => key === "all" || isGroup.value)
  .map(key => ({ key, title: labels[key], count: model.value.vertices.filter(n =>
    inFilter(n,key) && inTopic(n,topic.value)).length })));
const topics = computed(() => model.value.topics);
const filtered = computed(() => filter.value !== "all" || topic.value !== "");
const current = computed(() => view.value.nodes.find(n => n.msg_id === selectedId.value)
  ?? [...view.value.nodes].reverse().find(n => !n.context));
const expanded = ref(false);
const briefs = computed(() => {
  if (!isGroup.value || props.busy) return new Map<string, TopicBrief>();
  if (history.value) {
    // Never reveal snapshot text when the live view masks messages or the list is hidden.
    if (props.replayError || !props.snapshotTextVisible || props.graphError ||
        props.graph?.umo!==props.scope || props.graph.nodes?.some(n=>maskedText(n.text))) return new Map<string, TopicBrief>();
  } else if (props.graphError) return new Map<string, TopicBrief>();
  return topicBriefs(view.value.nodes,view.value.edges,props.scope,history.value?"replay":"live");
});
const briefRows = computed(() => view.value.rows.flatMap(row=>{
  const item=briefs.value.get(row.id);
  return item ? [{...item,id:row.id,color:row.color,label:row.label}] : [];
}));
const activeBrief = computed(() => briefRows.value.find(b=>b.id===current.value?.discussion));
const shownBriefs = computed(() => expanded.value ? briefRows.value : activeBrief.value ? [activeBrief.value] : []);
function jumpToSource(id:string) {
  expanded.value=false;
  showNode(id,true);
}
const parents = computed(() => view.value.edges.filter(e => e.target === current.value?.msg_id));
const relations = computed(() => {
  const seen = new Set<string>();
  return parents.value.flatMap(e => {
    const node = model.value.byId.get(e.source);
    if (!node || seen.has(e.source)) return [];
    seen.add(e.source);
    return [{ node, kind: e.kind }];
  });
});
const highlighted = computed(() => {
  const set = new Set<string>();
  const id = current.value?.msg_id;
  for (const e of view.value.edges) {
    if (e.source===id || e.target===id) { set.add(e.source); set.add(e.target); }
  }
  return set;
});
const recipientName = computed(() => {
  const node = current.value;
  if (!node) return "";
  if (node.recipient?.kind==="self") return "本人";
  if (node.recipient?.kind==="room") return "全群";
  return node.recipients.map(id => model.value.people.get(id) || "窗口外成员").join("、");
});
const missingParent = computed(() => {
  const n = current.value;
  const id = n?.topic_link?.parent || n?.reply_to_id || n?.info?.parent || n?.info?.hint;
  return !!id && !parents.value.some(e => e.source===id);
});
const empty = computed(() => {
  if (!props.scope) return "选择一个会话查看对话关系。";
  if (props.busy) return "正在加载对话…";
  if (!history.value && props.graphError) return "实时图谱读取失败，请重试或切换到快照回看。";
  if (history.value && props.replayError) return "快照读取失败，请重试。";
  if (!model.value.vertices.length && model.value.excludedImages.size) return "这段对话只有图片，图谱已过滤。";
  if (filtered.value) return "这个范围内没有匹配的消息。";
  return history.value ? "当前筛选下没有可回看的群聊快照。" : "该会话暂无实时消息。";
});
function timeLabel(value?: number) {
  if (!value || !Number.isFinite(value)) return "";
  return new Date(value*(value>1e12 ? 1 : 1000)).toLocaleTimeString("zh-CN",{hour12:false,
    hour:"2-digit",minute:"2-digit",second:"2-digit"});
}
function shortName(value: string) {
  const chars=Array.from(value);
  return chars.length > 5 ? chars.slice(0,4).join("")+"…" : value;
}
function nodeLabel(n: Vertex & {label:string}) {
  return [briefs.value.get(n.discussion)?.title || n.label, n.author, timeLabel(n.timestamp), n.actorOnly && "仅识别对象", n.plugin && "插件推断", n.info && "ThreadLM "+summary(n.info)].filter(Boolean).join(" · ");
}
function showNode(id: string, keyboard=false, select=true) {
  if (select) selectedId.value = id;
  void nextTick(() => {
    const el = viewport.value;
    const n = current.value;
    if (!el || !n) return;
    const top = n.top, bottom = top+view.value.rowHeight;
    if (top < el.scrollTop) el.scrollTop = top;
    else if (bottom > el.scrollTop+el.clientHeight) el.scrollTop = bottom-el.clientHeight;
    if (keyboard) el.querySelector<SVGGElement>('[data-order="'+n.order+'"]')?.focus({ preventScroll: true });
  });
}
function move(id:string, dx:number, dy=0, keyboard=true) {
  const viewNow=view.value;
  const from=viewNow.nodes.find(n=>n.msg_id===id);
  const target=from && adjacentNode(viewNow,from,dx,dy);
  if (target) showNode(target,keyboard);
}
function toggleTopic(id: string) {
  const next = id || null;
  topic.value = topic.value===next ? "" : next;
}
function reset() {
  filter.value="all"; topic.value=""; selectedId.value=""; expanded.value=false;
}
watch(() => props.scope, () => { history.value=false; reset(); });
watch(history, reset);
watch([topic,filter], () => { selectedId.value=""; expanded.value=false; });
watch(model, m => {
  if (topic.value === null ? !m.pending : topic.value && !m.topics.some(t => t.id === topic.value)) topic.value="";
});
watch(() => props.active?.decision_id, () => {
  const snap=props.active;
  if (!snap || snap.umo!==props.scope || !snap.msg_id) return;
  const n=model.value.byId.get(snap.msg_id);
  if (!n || n.snap?.decision_id!==snap.decision_id) return;
  if (!view.value.nodes.some(p=>p.msg_id===n.msg_id)) reset();
  void nextTick(() => showNode(n.msg_id));
});
watch([() => current.value?.msg_id, () => current.value?.x, () => current.value?.y, () => view.value.width, width], () => {
  if (current.value) showNode(current.value.msg_id,false,false);
},{flush:"post"});
let observer: ResizeObserver | undefined;
watch(viewport, el => {
  observer?.disconnect();
  if (!el) return;
  const sync = () => {
    width.value = Math.max(1,el.clientWidth-(rail.value?.offsetWidth ?? 0));
    void nextTick(() => {
      if (current.value) showNode(current.value.msg_id,false,false);
      });
  };
  if (typeof ResizeObserver !== "undefined") {
    observer = new ResizeObserver(sync);
    observer.observe(el);
    if (rail.value) observer.observe(rail.value);
  }
  sync();
},{flush:"post"});
onBeforeUnmount(() => observer?.disconnect());
</script>

<template>
  <section class="card tg" aria-label="对话话题拓扑图谱" :aria-busy="busy">
    <div class="tg-top">
      <div class="tg-title">
        <h3 class="card-title">对话话题拓扑图谱</h3>
        <span v-if="isGroup" class="tg-status" :class="{ready: runtime?.enabled && runtime?.loaded}"
          :title="runtime?.lookback && runtime.seconds ? '实时补判最多查看 '+runtime.lookback+' 条、'+Math.round(runtime.seconds/60)+' 分钟内的前文' : undefined">
          <i /> ThreadLM {{ runtime?.version || "" }} · {{ runtimeText }}
        </span>
      </div>
      <div v-if="isGroup" class="tg-switch" role="group" aria-label="图谱来源">
        <button type="button" :aria-pressed="!history" @click="history=false">实时对话</button>
        <button type="button" :aria-pressed="history" @click="history=true">快照回看</button>
      </div>
    </div>
    <div v-if="scope" class="tg-nav">
      <div class="tg-filters" role="group" aria-label="筛选接话关系">
        <button v-for="tab in tabs" :key="tab.key" type="button" :aria-pressed="filter===tab.key"
          :data-filter="tab.key" @click="filter=tab.key">{{ tab.title }} <b>{{ tab.count }}</b></button>
      </div>
      <select v-if="topics.length" v-model="topic" class="select tg-topics" aria-label="按话题筛选">
        <option value="">全部话题（{{ topics.length }}）</option>
        <option v-for="t in topics" :key="t.id" :value="t.id">{{ briefs.get(t.id)?.title || t.label }} · {{ t.count }} 条{{ t.label===t.id ? '' : ' · #'+t.id }}</option>
        <option v-if="model.pending" :value="null">未归属 · {{ model.pending }} 条</option>
      </select>
      <span v-else-if="model.vertices.length" class="tg-note">暂未确认话题归属</span>
    </div>
    <p v-if="history && isGroup" class="tg-note">仅显示当前列表中的快照，未采样的消息不会补画。动作和标注筛选会影响回看范围。</p>
    <p v-else-if="snapshotError && isGroup" class="tg-note">快照暂不可用，仅显示实时图谱已有的关系。</p>
    <template v-if="view.nodes.length">
      <section v-if="briefRows.length" class="tg-briefs" aria-label="话题小结">
        <div class="tg-brief-head">
          <strong>话题小结</strong>
          <span v-if="!activeBrief && !expanded">选择话题查看</span>
          <button v-if="briefRows.length>1 || !activeBrief" type="button" :aria-expanded="expanded"
            @click="expanded=!expanded">
            {{ expanded ? '收起' : '全部小结（'+briefRows.length+'）' }}
            <svg width="13" height="13" viewBox="0 0 16 16" aria-hidden="true"><path d="m3 6 5 5 5-5" fill="none" stroke="currentColor" stroke-width="1.6" /></svg>
          </button>
        </div>
        <div v-if="shownBriefs.length" class="tg-brief-list" :class="{expanded}">
          <div v-for="b in shownBriefs" :key="b.id" class="tg-brief" :class="'tone-'+b.color">
            <strong :title="b.label">{{ b.title }}</strong>
            <p><template v-for="(part,i) in b.parts" :key="part.id">{{ i ? '，' : '' }}{{ part.lead }}<button
              type="button" class="tg-source" :aria-label="'定位原句 '+part.quote" title="定位到这条消息"
              @click="jumpToSource(part.id)">{{ part.quote }}</button></template>。</p>
          </div>
        </div>
      </section>
      <div class="tg-canvas">
        <div ref="viewport" class="tg-scroll" :class="{compact:view.compact}" :style="{maxHeight:view.viewportHeight+'px'}">
          <div ref="rail" class="tg-rail">
            <button v-for="row in view.rows" :key="row.id" type="button" class="tg-row"
              :class="['tone-'+row.color, {active:row.id===current?.discussion}]"
              :style="{height:view.rowHeight+'px'}"
              :aria-description="briefs.get(row.id)?.sentence"
              :title="briefs.get(row.id)?.sentence || (row.id ? row.label+' · #'+row.id : '未找到确定的上文，这些消息可能互不相关。')"
              :aria-label="topic===(row.id || null) ? '取消话题筛选' : '只看'+row.label"
              :aria-pressed="topic===(row.id || null)" :disabled="!topics.length || !view.nodes.some(n=>n.discussion===row.id && !n.context)"
              @click="toggleTopic(row.id)">
              <strong>{{ briefs.get(row.id)?.title || row.label }}</strong>
            </button>
          </div>
          <svg class="tg-plot" :width="view.width" :height="view.height"
            :viewBox="'0 0 '+view.width+' '+view.height" role="group" aria-label="同一话题沿同色细线展开，箭头表示消息关系。左右切换消息，上下切换话题">
            <defs>
              <marker v-for="kind in kinds" :id="uid+kind" :key="kind" viewBox="0 0 10 10" refX="8" refY="5"
                markerWidth="6" markerHeight="6" orient="auto-start-reverse">
                <path d="M1 1L9 5L1 9" class="tg-arrow" :data-kind="kind" />
              </marker>
            </defs>
            <g aria-hidden="true">
              <g v-for="row in view.rows" :key="row.id" :class="['tone-'+row.color, {active:row.id===current?.discussion}]">
                <line v-if="row.id && row.count>1" :x1="row.xs[0]" :x2="row.xs[row.count-1]"
                  :y1="row.y" :y2="row.y" class="tg-line" />
              </g>
              <path v-for="edge in view.edges" :key="edge.source+'|'+edge.target+'|'+edge.kind"
                :data-kind="edge.kind" :d="edge.path" class="tg-edge" :class="{small:edge.small, hot:edge.target===current?.msg_id || edge.source===current?.msg_id}"
                :marker-end="'url(#'+uid+edge.kind+')'"><title>{{ kindLabels[edge.kind] }}</title></path>
            </g>
            <g v-for="node in view.nodes" :key="node.msg_id" class="tg-node" :data-order="node.order"
              :class="[{picked: node.msg_id===current?.msg_id, related: highlighted.has(node.msg_id), context: node.context},'tone-'+node.color]"
              :transform="'translate('+node.x+' '+node.y+')'" :data-threadlm="node.info?.status"
              :data-column="node.column" :data-level="node.level"
              role="button" :tabindex="node.msg_id===current?.msg_id ? 0 : -1"
              :aria-label="nodeLabel(node)" :aria-pressed="node.msg_id===current?.msg_id"
              @click="showNode(node.msg_id)" @keydown.enter.prevent="showNode(node.msg_id)"
              @keydown.space.prevent="showNode(node.msg_id)" @keydown.left.prevent="move(node.msg_id,-1)"
              @keydown.right.prevent="move(node.msg_id,1)"
              @keydown.up.prevent="move(node.msg_id,0,-1)" @keydown.down.prevent="move(node.msg_id,0,1)"
              @keydown.home.prevent="move(node.msg_id,-node.column)" @keydown.end.prevent="move(node.msg_id,node.count-1-node.column)">
              <title>{{ nodeLabel(node) }}</title>
              <rect :x="-node.hitWidth/2" :y="-view.center+1" :width="node.hitWidth" :height="view.rowHeight-2" fill="transparent" />
              <circle :r="node.radius+5" class="tg-halo" />
              <g :transform="'scale('+node.radius/10+')'" class="tg-symbol">
                <circle r="10" class="tg-dot" :class="{bot:node.is_bot, solid:node.spacing<13}" />
                <path v-if="node.info" class="tg-mark" :class="{applied:node.info.adopted, reference:node.info.hint && !node.info.adopted}"
                  d="M0 -5.5L5.5 0L0 5.5L-5.5 0Z" />
                <circle v-else-if="node.msg_id===current?.msg_id" r="4" class="tg-center" />
                <path v-if="node.actorOnly" class="tg-actor" d="M-5 7H5" />
              </g>
              <path v-if="node.spacing<22 && node.msg_id===current?.msg_id" class="tg-caret" d="M-4 -14 L4 -14 L0 -8Z" />
              <template v-if="showCaption(node,current)">
                <text :y="view.compact?21:24" text-anchor="middle" class="tg-name">{{ shortName(node.author) }}</text>
                <text v-if="!view.compact" y="39" text-anchor="middle" class="tg-time">{{ timeLabel(node.timestamp) }}</text>
              </template>
            </g>
          </svg>
        </div>
        <div class="tg-legend">
          <div class="tg-key">
            <template v-for="kind in kinds" :key="kind">
              <span v-if="view.edges.some(e=>e.kind===kind)">
                <svg width="23" height="10" aria-hidden="true"><path class="tg-edge" :data-kind="kind" d="M1 5H22" /></svg>
                {{ kindLabels[kind] }} {{ view.edges.filter(e=>e.kind===kind).length }}
              </span>
            </template>
            <span v-if="view.nodes.some(n=>n.actorOnly)"><b class="tg-actor-key">–</b>仅识别对象</span>
            <span v-if="view.rows.some(r=>!r.id)"><i class="tg-undecided" />未归属不计入话题</span>
            <span v-if="isGroup"><i class="tg-diamond" />模型参与</span>
            <span v-if="isGroup"><i class="tg-diamond filled" />采纳补判</span>
          </div>
          <div v-if="current" class="tg-pan">
            <button type="button" :disabled="current.column===0" aria-label="本行上一条" @click="move(current.msg_id,-1,0,false)">←</button>
            <span>{{ briefs.get(current.discussion)?.title || current.label }}　{{ current.column+1 }} / {{ current.count }}</span>
            <button type="button" :disabled="current.column===current.count-1" aria-label="本行下一条" @click="move(current.msg_id,1,0,false)">→</button>
            <button type="button" @click="showNode(view.nodes[view.nodes.length-1]!.msg_id)">最新</button>
          </div>
        </div>
      </div>
      <p v-if="filtered" class="tg-note">匹配 {{ view.matches }} 条<span v-if="view.nodes.length>view.matches">，另带 {{ view.nodes.length-view.matches }} 条上文</span>。<button type="button" @click="reset">清除筛选</button></p>
      <div v-if="current" class="tg-bottom" aria-live="polite">
        <div class="tg-selected">
          <div class="tg-who">
            <i :class="'tone-'+current.color" />
            <strong>{{ current.author }}</strong>
            <span v-if="recipientName">接话对象 <strong>{{ recipientName }}</strong></span>
            <span v-if="current.projected" class="badge badge-accent">推断分组 · 仅图谱</span>
            <span v-if="current.is_bot">机器人</span>
            <span>{{ timeLabel(current.timestamp) }}</span>
            <span v-for="state in current.states" :key="state" class="badge badge-accent">{{ state }}</span>
          </div>
          <p v-if="!history" class="tg-body">{{ current.text || "（无文本）" }}</p>
          <p v-else class="tg-explain">正在回看历史判断。可打开对应快照查看原文与当时的上下文。</p>
          <div class="tg-meta">
            <button v-if="current.discussion" type="button" @click="toggleTopic(current.discussion)">
              {{ topic===current.discussion ? '显示全部话题' : current.label+(current.label===current.discussion ? '' : ' · #'+current.discussion) }}
            </button>
            <span v-else>未归属话题</span>
            <span>消息 #{{ current.msg_id }}</span>
          </div>
        </div>
        <div class="tg-verdict">
          <div v-if="current.info" class="tg-result">
            <strong>ThreadLM · {{ summary(current.info) }}</strong>
            <span v-if="current.info.ms!=null">{{ current.info.ms }} ms</span>
            <span v-if="current.info.adopted" class="tg-applied">已采纳</span>
            <span v-if="current.info.hint && !current.joinedByAgreement" class="tg-applied">话题参考</span>
          </div>
          <p v-if="current.topic_link" class="tg-explain tg-joined">
            {{ current.topic_link.kind==='answer' ? '问答接续 · 回答与前面唯一匹配的问题归入同一话题。'
              : current.topic_link.via?.length ? '本人接续 · 跨过同一发言人的表情，接回上一句。'
              : '本人接续 · 这句补充沿用上一句的话题。' }}
          </p>
          <p v-else-if="current.joinedByAgreement" class="tg-explain tg-joined">插件和 ThreadLM 指向同一句上文，图谱已将两条消息归入同一话题。</p>
          <p v-else-if="current.actorOnly" class="tg-explain">只确定接话对象，未定位具体原句。</p>
          <p v-else-if="current.plugin" class="tg-explain">{{ current.weak ? "弱关联 · 只作参考，不合并话题。" : "插件推断 · 连线指向判断接话对象时采用的上文。" }}</p>
          <p v-else-if="current.info" class="tg-explain">{{ outcomes[current.info.status][1] }}</p>
          <p v-else-if="isGroup" class="tg-explain">{{ current.reply_to_id ? "优先使用明确引用。" : "本条没有 ThreadLM 补判记录。" }}</p>
          <div class="tg-jumps">
            <button v-for="r in relations" :key="r.node.msg_id" type="button" @click="showNode(r.node.msg_id,true)">
              ↖ {{ kindLabels[r.kind] }} · {{ r.node.author }}
            </button>
            <span v-if="missingParent">{{ current.reply_to_id && model.excludedImages.has(current.reply_to_id) ? "引用的图片已过滤" : "原句不在当前图中" }}</span>
            <button v-if="current.snap" type="button" @click="emit('inspect',current.snap)">查看快照 #{{ current.snap.decision_id }} ↘</button>
          </div>
        </div>
      </div>
    </template>
    <div v-else class="tg-empty" role="status">
      <span>{{ empty }}</span>
      <button v-if="!busy && filtered" class="btn btn-sm" type="button" @click="reset">显示全部消息</button>
      <button v-if="!busy && (history ? replayError : graphError)" class="btn btn-sm" type="button" @click="emit('refresh')">重试</button>
    </div>
  </section>
</template>

<style scoped src="./threadTopology.css"></style>
