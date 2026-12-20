<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { apiGet, apiPost, unwrapWorld } from "@/api/client";
import { confirmAction } from "@/composables/useConfirm";
import { actionNames, facetNames, placeNames, shortRoom, signNames } from "./autonomy/format";
import { pushToast } from "@/composables/useDynamics";

interface Goal {
  attention?: {pull:number; cues:string[]; question:string; pause_reason:string; plan:string[]};
  thread_id: string; title: string; status: string; motive: string; next_step: string; perspective: string;
  work_title: string; work_text: string; work_revision: number; revision: number; visibility: string;
  updated_at: number; revisit_at: number; merged_into: string; project_id: string; refs: string[];
}
interface Receipt {
  event_id: string; thread_id: string; operation: string; result: string; created_at: number; work_revision: number;
}
interface Practice {
  practice_id: string; kind: string; title: string; guidance: string; status: string; strength: number;
  uses: number; setbacks: number; supports: string[];
}
interface Facet {
  facet_id: string; kind: string; topic: string; content: string; disposition:string; status: string;
  updated_at: number; expires_at: number; revision:number; supports:string[]; cues:string[]; strength:number;
}
interface ObjectEntry {
  object_id:string; name:string; description:string; position:string; revision:number; archived:number; updated_at:number;
}
interface Book { goals?: Goal[]; events?: Receipt[]; practices?: Practice[]; facets?:Facet[]; objects?: ObjectEntry[] }
interface Review {
  id: number; title: string; reason: string; umo: string; target_id: string;
  payload?: { new_position?: string; evidence_refs?: string[]; scope_umo?: string };
  before?: { position?: string; revision?: number };
}
interface Overview {
  pending_reviews?: Review[]; approved_reviews?: Review[];
  stances?: Array<{ stance_id: string; revision?: number; scope_umo?:string; topic?:string; position?:string; confidence?:number }>;
  reflections?: Array<{reflection_id?:string;summary:string;scope_umo?:string;created_at?:number}>;
}
const props = defineProps<{
  agency:boolean; reserve:number; steps:number;
  pid: string; mode: string; enabled: boolean; limited: boolean; writes: boolean; actions: boolean; interval: number;
  cycle?: string; prefix: string; growth: Overview; reload: () => Promise<void>;
}>();

const scope = ref("");
const scopes = ref<string[]>([]);
const pane = ref<"goals"|"practice"|"opinion"|"self"|"shelf">("goals");
const goalStatus = ref("all");
const stanceRows = computed(() => (props.growth.stances||[]).filter(x=>(x.scope_umo||"")===scope.value));
const reflectionRows = computed(() => (props.growth.reflections||[]).filter(x=>(x.scope_umo||"")===scope.value));
const selectedGoals = computed(()=>(loaded.value.goals||[]).filter(g=>goalStatus.value==="all"||g.status===goalStatus.value));
const loaded = ref<Book>({});
const visibleFacets = computed(()=>(loaded.value.facets||[]).filter(x=>x.status!=="withdrawn"));
const visibleObjects = computed(()=>(loaded.value.objects||[]).filter(x=>!x.archived));
const cabinet = computed(()=>Object.entries(placeNames).map(([key,title])=>({key,title,
  items: visibleObjects.value.filter(o=>o.position===key)})).filter(row=>row.items.length));
const working = ref(false);
const busy = ref(false);
const error = ref("");
const endpoint = "/api/dynamics/world/autonomy/goals";
let generation = 0;
const stateLabel = computed(() => !props.enabled ? "未启用" : props.mode === "off" ? "已暂停" :
  !props.actions ? "行动已关闭" : props.mode === "shadow" ? "影子预演" : props.writes ? "运行中" : "等待写入权限");
const activeCount = computed(() => loaded.value.goals?.filter(g => g.status === "active").length ?? 0);
const trials = computed(() => (props.growth.pending_reviews || []).filter(r => inScope(r)));
const undoable = computed(() => (props.growth.approved_reviews || []).filter(r =>
  inScope(r) && props.growth.stances?.some(st => st.stance_id === r.target_id && st.revision === (r.before?.revision ?? 0) + 1)
));
const names: Record<string, string> = {
  ...actionNames,
  active: "进行中", paused: "已搁置", completed: "已完成", dropped: "已放下", faded: "已淡出", disabled: "已停用",
  create: "产生目标", write: "写下初稿", revise: "修改作品", offer: "提交分享候选", open: "允许在聊天中提起",
  withdraw: "收起作品", compare: "对照材料", consider: "整理想法", read: "回看资料", reflect: "反思",
  opinion: "提出观点", distill: "归纳方法", reshape: "改变方向", combine: "合并", finish: "完成", pause: "搁置",
  resume: "重新开始", drop: "放下", wiki_search: "查阅百科", start_project: "建立作品", continue_project: "续写",
  finish_project: "定稿", take_snapshot: "保存随手拍", plan_tomorrow: "安排明天",
};
function trialsFor(s:string) {
  const n=(props.growth.pending_reviews||[]).filter(r=>r.payload?.scope_umo===s).length;
  return n ? " · "+n+" 待审" : "";
}
function inScope(r: Review) {
  return (r.payload?.scope_umo ?? (r.umo?.startsWith("persona:") ? "" : r.umo)) === scope.value;
}
function stamp(n: number) {
  return n ? new Date(n * 1000).toLocaleString("zh-CN", {
    month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hour12:false
  }) : "—";
}
async function load(reset = false) {
  const turn = ++generation;
  const pid = props.pid;
  error.value = "";
  if (reset) { scope.value = ""; scopes.value = []; }
  loaded.value = {};
  if (!pid) { busy.value = false; return; }
  busy.value = true;
  try {
    const result = await apiGet<{scopes?: string[]}>(endpoint, {persona_id: pid, view: "scopes"});
    if (turn !== generation) return;
    const reviews = [...(props.growth.pending_reviews || []), ...(props.growth.approved_reviews || [])];
    const others = [...(props.growth.stances || []), ...(props.growth.reflections || [])].map(x=>x.scope_umo || "");
    const pendingScope=props.growth.pending_reviews?.[0]?.payload?.scope_umo;
    scopes.value = [...new Set([...(result.scopes || []), ...others, ...reviews.map(r => r.payload?.scope_umo || "")].filter(Boolean))];
    if (!scopes.value.includes(scope.value)) scope.value = "";
    if (reset && pendingScope && scopes.value.includes(pendingScope)) scope.value = pendingScope;
    const data = await apiGet<unknown>(endpoint, {persona_id: pid, umo: scope.value, view: "history"});
    if (turn === generation) loaded.value = unwrapWorld<Book>(data);
  } catch (e) {
    if (turn === generation) error.value = e instanceof Error ? e.message : String(e);
  } finally {
    if (turn === generation) busy.value = false;
  }
}
async function update(path: string, body: Record<string, unknown>, message: string) {
  if (working.value || busy.value) return;
  working.value = true;
  try {
    const r = await apiPost<{ ok?: boolean; reason?: string }>(path, body);
    if (r?.ok === false) throw new Error(r.reason || "记录已变化，请刷新后再试");
    pushToast(message, "success");
    await props.reload();
  } catch (e) {
    pushToast(e instanceof Error ? e.message : String(e), "error");
  } finally { working.value = false; }
}
function adjust(action: string, item: Goal | Practice) {
  const id = "thread_id" in item ? {thread_id: item.thread_id, revision: item.revision} : {practice_id: item.practice_id};
  return update(endpoint, { persona_id: props.pid, umo: scope.value, action, ...id }, "已更新记录");
}
async function review(action: string, r: Review) {
  const title=action==="approve"?"批准观点":action==="rollback"?"回滚观点":"驳回观点";
  if(!await confirmAction({title, target:r.title, message:action==="approve"?"批准后，这条观点将影响对应范围内的对话。":action==="rollback"?"恢复此项变更之前的观点与来源。":"驳回后，该提案不会影响对话。",confirmLabel:title,danger:action!=="approve"}))return;
  return update("/api/dynamics/memory/reviews/action", {action, review_id:r.id}, "已更新观点审阅");
}
async function forget(item:Facet) {
  const pid = props.pid; const umo = scope.value;
  if(!await confirmAction({title:"放下这条记录", target:item.topic, danger:true, confirmLabel:"确认放下",
    message:"将清空这条内容并停止用于后续成长。原始群聊与已完成的作品都会保留。"}))return;
  if(pid!==props.pid || umo!==scope.value)return;
  await update(endpoint, {action:"forget_facet", persona_id:pid, umo, facet_id:item.facet_id, revision:item.revision}, "已放下记录");
}
function toggleAgency() {
  const patch = {autonomy_agency_enabled: !props.agency};
  return update(props.prefix + "/config", {config:patch, ...patch}, props.agency ? "已切回基础成长" : "已开启自主探索");
}
function toggle() {
  const patch = {autonomy_growth_enabled: !props.enabled};
  return update(props.prefix + "/config", {config:patch, ...patch}, props.enabled ? "自主成长已暂停" : "已启用自主成长");
}
watch(() => [props.pid, props.cycle, props.growth] as const,
  (current, prev) => void load(!prev || prev[0] !== current[0]), { immediate:true });
</script>

<template>
  <section class="card stack growth-panel" aria-label="自主目标与成长">
    <div class="row-between wrap">
      <div class="row wrap"><h3 class="card-title">自主目标与成长</h3>
        <span class="badge" :class="{'badge-accent': enabled && mode === 'live' && writes && actions}">{{ stateLabel }}</span>
      </div>
      <div class="row wrap">
        <select class="input scope" aria-label="查看目标范围" v-model="scope" @change="load()" :disabled="working || busy">
          <option value="">角色自己的生活</option>
          <option v-for="s in scopes" :key="s" :value="s">{{shortRoom(s)}}{{trialsFor(s)}}</option>
        </select>
        <button class="btn btn-sm" :disabled="working || busy || !pid" @click="toggle">
          {{ enabled ? '暂停成长' : '启用成长' }}
        </button>
      </div>
    </div>
    <p class="muted info">每 {{ interval }} 小时最多考虑一次，共用每日行动预算。作品先私藏，提交分享后仍由发言决策选择时机。</p>
    <div class="row-between wrap agency-controls">
      <div class="stack" style="gap:4px">
        <b>{{agency ? '自主探索' : '基础成长'}}</b>
        <small class="muted" v-if="agency">每轮最多 {{steps}} 步，每步计一次额度。滚动 24 小时为成长预留 {{reserve}} 次。</small>
        <small class="muted" v-else>开启后可根据新线索提前回顾、整理收藏和形成短期偏好。</small>
      </div>
      <button class="btn btn-sm" :disabled="working || busy || !pid" @click="toggleAgency">{{agency ? '切回基础成长' : '开启自主探索'}}</button>
    </div>
    <p class="muted info" v-if="enabled && limited && writes && actions">仅保存成长记录及其作品。不会自主拍照、变更日程或续写其他项目。</p>
    <p class="muted info" v-if="enabled && mode === 'live' && (!writes || !actions)">要保存进展，请在全局参数控制台开启「允许自主行动」和「允许内部写入类行动」。</p>
    <div v-if="error" class="alert alert-danger">{{ error }} <button class="btn btn-sm" @click="load()">重试</button></div>
    <p v-else-if="!pid" class="muted info">等待已接管的群绑定角色。</p>
    <p v-else-if="busy" class="muted info">正在读取目标…</p>
    <template v-else>
      <nav class="ds-pillset growth-tabs" aria-label="成长分类">
        <button :aria-pressed="pane==='goals'" @click="pane='goals'">目标与作品</button>
        <button :aria-pressed="pane==='practice'" @click="pane='practice'">习惯与方法</button>
        <button :aria-pressed="pane==='self'" @click="pane='self'">偏好与随记</button>
        <button :aria-pressed="pane==='shelf'" @click="pane='shelf'">收藏与布置</button>
        <button :aria-pressed="pane==='opinion'" @click="pane='opinion'">观点与反思 {{trials.length||''}}</button>
      </nav>
      <div class="numbers">
        <span>进行中 <b>{{ activeCount }}</b></span>
        <span>短作品 <b>{{ loaded.goals?.filter(g => g.work_revision > 0).length || 0 }}</b></span>
        <span>习惯与方法 <b>{{ loaded.practices?.length || 0 }}</b></span>
        <span>待审观点 <b>{{ trials.length }}</b></span>
      </div>
      <template v-if="pane==='goals'">
      <div class="row-between" v-if="loaded.goals?.length"><b>目标进展</b>
        <select class="input" aria-label="目标状态" style="width:auto" v-model="goalStatus">
          <option value="all">全部状态</option><option value="active">进行中</option><option value="paused">已搁置</option>
          <option value="completed">已完成</option><option value="dropped">已放下</option>
        </select>
      </div>
      <div class="ds-empty" v-if="loaded.goals?.length&&!selectedGoals.length">没有符合条件的目标。</div>
      <p class="ds-empty info" v-if="!loaded.goals?.length">{{ scope ? '这个群还没有留下目标。' : '暂时没有独立目标。群内产生的目标请从上方范围选择。' }}</p>
      <article v-for="g in selectedGoals" :key="g.thread_id" class="card-subtle stack goal">
        <div class="row-between wrap">
          <div class="row wrap"><span class="badge">{{ g.merged_into ? '已合并' : names[g.status] || g.status }}</span><strong>{{ g.title }}</strong></div>
          <small class="muted">更新于 {{ stamp(g.updated_at) }}</small>
        </div>
        <span>{{ g.motive }}</span>
        <div v-if="agency && g.attention" class="attention-detail">
          <span class="badge">{{ ['顺其自然','偶尔想起','想继续','很想继续'][g.attention.pull] }}</span>
          <span v-if="g.attention.question">{{g.attention.question}}</span>
          <small class="muted" v-if="g.attention.cues?.length">遇到这些线索时再考虑 · {{g.attention.cues.join('、')}}</small>
          <small v-if="g.attention.pause_reason && g.status==='paused'">搁置原因 · {{g.attention.pause_reason}}</small>
          <ol v-if="g.attention.plan?.length"><li v-for="idea in g.attention.plan" :key="idea">{{idea}}</li></ol>
        </div>
        <div v-if="g.perspective" class="muted">当前想法 · {{ g.perspective }}</div>
        <div v-if="g.next_step && g.status === 'active'">下一步 · {{ g.next_step }} <span class="muted">（{{ stamp(g.revisit_at) }} 后再考虑）</span></div>
        <div v-if="g.project_id" class="muted">关联世界作品 · {{ g.project_id }}</div>
        <div v-if="g.work_revision" class="piece">
          <div class="row wrap"><b>《{{ g.work_title }}》</b><span class="badge">第 {{ g.work_revision }} 稿</span>
            <span class="muted">{{ g.visibility === "conversation" ? "聊天可提及" : "私藏" }}</span></div>
          <p>{{ g.work_text }}</p>
        </div>
        <details>
          <summary>行动与旧稿 · {{ g.refs?.length || 0 }} 项来源</summary>
          <div class="timeline" v-for="e in loaded.events?.filter(e => e.thread_id === g.thread_id)" :key="e.event_id">
            <small class="muted">{{ stamp(e.created_at) }} · {{ names[e.operation] || e.operation }}</small>
            <span>{{ e.result }}</span>
          </div>
        </details>
        <div class="row wrap" v-if="!g.merged_into && g.status !== 'dropped'">
          <button v-if="g.status === 'active' || g.status === 'paused'" class="btn btn-sm" :disabled="working"
            @click="adjust(g.status === 'active' ? 'pause' : 'resume',g)">{{ g.status === "active" ? "搁置" : "恢复" }}</button>
          <button v-if="g.visibility === 'conversation'" class="btn btn-sm" :disabled="working" @click="adjust('withdraw',g)">收起作品</button>
        </div>
      </article>
      </template>
      <template v-if="pane==='self'">
        <p class="muted info">日常偏好和自我认识会淡出。私人随记只在独处时回看。正式观点仍需审阅。</p>
        <div v-if="!visibleFacets.length" class="ds-empty">还没有留下这类记录。</div>
        <article class="card-subtle stack goal" v-for="item in visibleFacets" :key="item.facet_id">
          <div class="row-between wrap"><div class="row wrap"><span class="badge">{{facetNames[item.kind]}}</span>
            <b>{{item.topic}}</b><span v-if="item.kind==='mood'||item.kind==='taste'" class="muted">{{signNames[item.disposition]}}</span></div>
            <small class="muted">第 {{item.revision}} 版 · {{stamp(item.updated_at)}}</small></div>
          <details v-if="item.kind==='pastime'"><summary>查看私人随记</summary><p>{{item.content}}</p></details>
          <span v-else>{{item.content}}</span>
          <div class="row-between wrap"><small class="muted"><span v-if="item.supports?.length">{{item.supports.length}} 项成果 · </span>
            {{item.status==='faded' ? '已淡出' : stamp(item.expires_at)+' 淡出'}}</small>
            <button class="btn btn-sm" :disabled="working" @click="forget(item)">放下这条记录</button></div>
        </article>
      </template>
      <template v-if="pane==='shelf'">
        <p class="muted info">这里存放角色自己做的纪念物。每个群都有独立的收藏空间。</p>
        <div class="ds-empty" v-if="!cabinet.length">这里暂时没有摆放藏品。</div>
        <div class="place-block" v-for="place in cabinet" :key="place.key"><b>{{place.title}} · {{place.items.length}}</b>
          <div class="shelf-grid"><article class="card-subtle goal" v-for="o in place.items" :key="o.object_id">
            <b>{{o.name}}</b><p>{{o.description}}</p><small class="muted">{{stamp(o.updated_at)}} · 第 {{o.revision}} 版</small>
          </article></div>
        </div>
      </template>
      <template v-if="pane==='practice'">
      <p v-if="!loaded.practices?.length" class="ds-empty">尚未形成习惯或方法。跨天重复的行动和完成后的回顾会出现在这里。</p>
      <article v-for="p in loaded.practices" :key="p.practice_id" class="card-subtle stack goal">
        <div class="row wrap"><span class="badge">{{ p.kind === "habit" ? "习惯" : "可复用方法" }}</span><b>{{ p.title }}</b><span class="muted">{{ names[p.status] || p.status }}</span></div>
        <div>{{ p.guidance }}</div>
        <div class="row-between wrap">
          <small class="muted">{{ p.supports.length }} 次依据 · 已用 {{ p.uses }} 次 · 不适用 {{ p.setbacks }} 次 · 保留强度 {{ Math.round(p.strength*100) }}%</small>
          <div class="row wrap">
            <button v-if="p.status === 'active'" class="btn btn-sm" :disabled="working" @click="adjust('setback',p)">标记不适用</button>
            <button class="btn btn-sm" :disabled="working" @click="adjust(p.status === 'active' ? 'disable' : 'enable',p)">{{ p.status === "active" ? "停用" : "恢复" }}</button>
          </div>
        </div>
      </article>
      </template>
      <template v-if="pane==='opinion'">
      <div v-if="!trials.length && !stanceRows.length && !reflectionRows.length && !undoable.length" class="ds-empty">当前范围没有观点或反思。</div>
      <article v-for="r in trials" :key="r.id" class="card-subtle stack goal">
        <div class="row wrap"><span class="badge">待审</span><b>{{ r.title }}</b></div>
        <s v-if="r.before?.position" class="muted">{{ r.before.position }}</s>
        <span>{{ r.payload?.new_position }}</span>
        <small class="muted">{{ r.reason }} · {{ r.payload?.evidence_refs?.length || 0 }} 项来源</small>
        <div class="row wrap">
          <button class="btn btn-sm btn-primary" :disabled="working" @click="review('approve',r)">批准观点</button>
          <button class="btn btn-sm" :disabled="working" @click="review('reject',r)">驳回</button>
        </div>
      </article>
      <div class="row-between wrap" v-for="r in undoable" :key="r.id">
        <span class="muted">{{ r.title }} · {{ r.payload?.new_position }}</span>
        <button class="btn btn-sm" :disabled="working" @click="review('rollback',r)">回滚观点</button>
      </div>
      <article v-for="st in stanceRows" :key="st.stance_id" class="card-subtle stack goal">
        <div class="row-between"><b>{{st.topic}}</b><small class="ds-meta">第 {{st.revision||1}} 版 · 置信度 {{st.confidence == null ? '—' : Math.round(st.confidence*100)+'%'}}</small></div>
        <span>{{st.position}}</span>
      </article>
      <article v-for="r in reflectionRows" :key="r.reflection_id||r.summary" class="card-subtle stack goal">
        <small class="ds-meta">反思 · {{stamp(r.created_at||0)}}</small><span>{{r.summary}}</span>
      </article>
      </template>
    </template>
  </section>
</template>

<style scoped>
.agency-controls {border-block:1px solid var(--ds-border,#818a842e);padding:12px 0;gap:10px;}
.agency-controls > div { min-width:0; flex:1 1 240px; }
.attention-detail {display:flex;align-items:center;flex-wrap:wrap;gap:6px 10px;}
.attention-detail small,.attention-detail ol {flex-basis:100%;margin:0;}
.attention-detail ol {padding-inline-start:1.35em;}
.shelf-grid {display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,230px),1fr));gap:10px;margin-block:10px;}
.shelf-grid p {margin:5px 0;}
.goal {overflow-wrap:anywhere;}
.growth-tabs { align-self:flex-start; max-width:100%; flex-wrap:wrap; }
.growth-panel .goal { background:var(--ds-surface); border-left:3px solid var(--ds-accent-2); }
.goal .piece { padding:13px 17px; background:var(--ds-surface-subtle); border-radius:9px; border:none; }
.growth-panel .numbers { padding-bottom:5px; }
.growth-panel .goal summary { color:var(--ds-accent); }
.growth-panel .goal .timeline { border-left:2px solid var(--ds-border); margin:6px 0 0 5px; }
.growth-panel .ds-empty.info { padding-block:30px; }
@media(max-width:600px){.growth-tabs button { font-size:12px; padding:5px 6px; } .growth-panel .scope { max-width:100%; width:auto; } }
.growth-panel { min-width: 0; gap: 12px; overflow-wrap: anywhere; }
.growth-panel .scope { width: min(230px, 100%); min-width: 0; }
.growth-panel .info { margin: 0; font-size: 13px; line-height: 1.7; }
.numbers { display: grid; grid-template-columns: repeat(4,minmax(0,1fr)); gap: 10px; }
.numbers span { border-bottom: 1px solid var(--ds-border, #818a842e); padding: 6px 0; font-size: 13px; }
.numbers b { font-size: 18px; margin-left: 4px; font-variant-numeric: tabular-nums; }
.goal { gap: 9px; font-size: 14px; line-height: 1.65; min-width: 0; }
.piece { border-left: 3px solid var(--ds-accent,#568364); padding: 3px 12px; }
.piece p { white-space: pre-wrap; margin: 6px 0; }
.timeline { display:grid; gap: 3px; padding: 5px 0 5px 14px; }
summary { cursor: pointer; font-size: 13px; }
@media(max-width:720px) { .numbers { grid-template-columns: repeat(2,minmax(0,1fr)); } }
</style>
