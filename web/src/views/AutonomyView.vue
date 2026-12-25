<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import AppIcon from "@/components/AppIcon.vue";
import QuietHills from "./autonomy/QuietHills.vue";
import LifePanel from "./autonomy/LifePanel.vue";
import type { LifeSettings, LifeState } from "./autonomy/life";
import { confirmAction } from "@/composables/useConfirm";
import { actionWindow, displayName, displayStage, selectWindow, prettyMoment, shortRoom, wakeNames } from "./autonomy/format";
import { apiGet, apiPost, unwrapWorld } from "@/api/client";
import AutonomyGrowth from "./AutonomyGrowth.vue";
import { pushToast } from "@/composables/useDynamics";

interface AutonomyCycle {
  cycle_id: string;
  persona_id?: string;
  created_at?: number;
  mode?: string;
  action?: string;
  reason?: string;
  intent_id?: string;
  umo?: string;
  draft_text?: string;
  label?: string;
  label_note?: string;
  llm_calls?: number;
  latency_ms?: number;
  trigger?: string;
  finished_at?: number;
  state?: { eligible_groups?: number; reading_block?: string; wake?: string; step?: number; priority?: boolean };
  decision?: { operation?: string; action_name?: string; life_event?: string; reason?: string;
    preview?: { method_title?: string; guidance?: string; title?: string; text?: string; next_step?: string; motive?: string };
    observed_lines?: number; thread_title?: string; action_result?: { top?: string; note_id?: string; summary?: string; event_id?: string; intent_id?: string } };
  feedback?: { outcome: string; signal: string; delay_seconds?: number; receipts?: number };
}

interface AutonomyStats {
  cycles?: number;
  cycles_24h?: number;
  speak_live?: number;
  speak_shadow?: number;
  labelled?: number;
  outcomes_pending?: number;
  outcomes_invalid?: number;
  outcomes_scored?: number;
  outcomes_no_activity?: number;
  outcomes_no_direct_response?: number;
  outcomes_replied?: number;
  outcomes_ignored?: number;
  outcomes_negative?: number;
  outcomes_legacy?: number;
  invalid_24h?: number;
  errors_24h?: number;
}

interface GroupProfile {
  umo: string;
  reply_rate?: number;
  sent_14d?: number;
  scored_14d?: number;
  no_activity_14d?: number;
  no_direct_response_14d?: number;
  replied_14d?: number;
  ignored_14d?: number;
  negative_14d?: number;
  attempts_14d?: number;
  hour_total?: number;
  active_hours?: number[];
  recent_15m?: number;
  fatigued?: boolean;
  last_outcome?: string;
  turn_count?: number;
  score?: number;
  timezone?: string;
  updated_at?: number;
}

interface AutonomyOverview {
  mode?: string;
  stats?: AutonomyStats;
  labels?: string[];
  personas?: Array<{ persona_id: string; rooms?: string[]; life?: LifeState; next_due_at?: number; last_cycle_at?: number }>;
  life_settings?: LifeSettings;
  recent_cycles?: AutonomyCycle[];
  group_profiles?: GroupProfile[];
  growth?: {enabled?: boolean; agency?: boolean; reserve?: number; steps?: number; limited?: boolean; writes?: boolean; actions?: boolean; interval?: number};
}

interface HorizonInterest {
  topic?: string;
  summary?: string;
  decayed_heat?: number;
}

interface AutonomyState {
  character?: { name?:string };
  reading_block?: string;
  autonomy?: { boredom?: number; social_drive?: number; curiosity?: number; focus?: number; settled_at?: number };
  clock?: { state?: string; activity_label?: string; location?: string; mood?: string; energy?: number; quiet_now?: boolean; timezone?: string };
}

interface GrowthStance {
  stance_id: string;
  topic?: string;
  position?: string;
  confidence?: number;
  revision?: number;
}

interface GrowthReflection {
  reflection_id?: string;
  summary: string;
  created_at?: number;
}

interface GrowthOverview {
  stances?: GrowthStance[];
  reflections?: GrowthReflection[];
  pending_reviews?: Array<{ id: number; title: string; umo: string; target_id:string; reason:string }>;
}

interface IntentRow {
  intent_id: string;
  target_umo?:string;
  status?: string;
  kind?: string;
  source?: string;
  topic?: string;
  draft_text?: string;
  heat?: number;
  audience_scope?: string;
  next_consider_after?: number;
}

interface LifeThread {
  thread_id: string;
  title: string;
  kind?: string;
  status?: string;
  origin?: string;
  heat?: number;
  note?: string;
  updated_at?: number;
  last_advanced_at?: number;
  progress?: { entries?: Array<{ at?: number; stage?: string; note?: string; evidence_ref?: string }> };
}

const props = defineProps<{ apiPrefix: string }>();

const MODES = [
  { value: "off", label: "关闭" },
  { value: "shadow", label: "影子（只记录）" },
  { value: "live", label: "开启主动" },
] as const;
const LABELS: Record<string, string> = {
  should_send: "该发",
  should_not_send: "不该发",
  bad_timing: "时机不对",
  bad_content: "内容不行",
  good_silence: "沉默得对",
};
const ACTION_LABELS: Record<string, string> = {
  grow: "自主成长", life: "自主生活", stay: "保持", observe: "看群", speak: "开口", defer: "以后再说", drop: "算了", rest: "休息", pursue: "自己去了解", act: "自己去做事",
};

const REASONS: Record<string, string> = {
  invalid_audience: "没有选定合适的分享群", invalid_attention: "回顾条件不完整", no_visible_match: "没有找到可用材料",
  invalid_proof: "成果依据不足", insufficient_pattern: "暂时不能确认习惯", private_scope_required: "仅可在独处时进行",
  unknown_item: "旧稿或藏品已不可用", unsupported_operation: "当前没有这项能力", step_limit_changed: "行动上限已调整",
  missing_basis: "暂时没有口味依据", object_changed: "藏品有更新", facet_changed: "想法已发生变化",
  too_many_sources: "来源过多，暂缓处理", stale_goal: "目标已被更新", unsafe_agency_text: "材料不适合用于成长",
  review_leave: "这次经验不必保留", growth_leave: "这次先放一放", growth_error: "成长周期出错", source_unavailable: "来源已不可用",
  growth_context_changed: "角色或权限发生变化", invalid_growth_json: "未生成有效的成长选择",
  "grow:create": "产生目标", "grow:write": "创作初稿", "grow:revise": "修改作品", "grow:distill": "归纳经验",
  "grow:opinion": "提出观点", "grow:offer": "提交分享候选", "grow:open": "允许提及作品",
  "grow:reflect": "记录感想", "grow:compare": "对照材料", "grow:consider": "整理想法", "grow:finish": "完成目标",
  quiet_hours: "在休息，或处于安静时段", busy: "正在忙自己的事", below_threshold: "暂时没有想做的事",
  no_eligible_group: "当前没有合适的群或行动", invalid_decision: "模型没有给出有效选择",
  budget_busy: "后台资源繁忙，稍后重新考虑", foreground_preempted: "先回应正在聊天的群友",
  off_topic: "草稿没有接上回访的事", postscript_off_topic: "没找到贴合原话的补充",
  empty_opener: "没有具体想表达的内容", postscript_invalid_draft: "补充草稿不适合发送",
  provider_error: "模型未完成请求", postscript_provider_error: "补充内容生成失败",
  world_unavailable: "暂时读不到角色状态", context_changed: "群聊或角色状态有变化，已放弃发送",
  shadow_candidate: "仅预演", postscript_shadow_candidate: "仅预演补充", postscript: "回头补充了一句",
  duplicate_text: "刚说过相似的话", postscript_duplicate_text: "没有新内容可补充",
  generation_skipped: "写到一半决定算了", postscript_generation_skipped: "暂时无需补充",
  unsupported_experience: "缺少亲身经历的依据", mode_changed: "运行模式已改变",
  cue_unavailable: "回访线索已失效", source_changed: "来源已变化", scope_mismatch: "不属于这个群",
  invalid_draft: "草稿不适合直接发送", cycle_error: "本轮出现异常", delivery_uncertain: "未能确认投递结果",
  daily_limit_reached: "今日阅读已达上限", min_read_interval: "离上次阅读还太近",
  reading_disabled: "自主阅读已关闭", clock_unavailable: "当前作息不适合阅读", inflight: "正在阅读",
  "act:read_horizons": "读了一条见闻", "act:wiki_search": "查了游戏百科",
  "pursue_skipped:no_related_material": "暂时没有相关的新材料",
};
const OUTCOMES: Record<string, string> = {
  invalid: "反馈已失效", no_activity: "群内无活动", no_direct_response: "有活动，未接话",
  pending: "观察中", replied: "有人接话", ignored: "未确认接话", negative: "明确拒绝", legacy: "旧版记录，未核实",
};
const SIGNALS: Record<string, string> = {
  quoted_id: "引用原消息", quoted_text: "引用原文", direct_topic: "点名回应同一话题",
  no_activity: "没有观察到后续消息", no_direct_response: "有聊天，未见直接回应",
};
const running = ref(false);
const loading = ref(false);
const error = ref("");
const overview = ref<AutonomyOverview>({});
const cycles = ref<AutonomyCycle[]>([]);
const intents = ref<IntentRow[]>([]);
const worldState = ref<AutonomyState | null>(null);
const threads = ref<LifeThread[]>([]);
const growth = ref<GrowthOverview>({});
const interests = ref<HorizonInterest[]>([]);
const mode = computed(() => overview.value.mode || "off");
const selectedPersona = ref("");
const personaId = computed(() => overview.value.personas?.find(p => p.persona_id === selectedPersona.value)?.persona_id || overview.value.personas?.[0]?.persona_id || "");
const stats = computed<AutonomyStats>(() => overview.value.stats || {});

const state = computed(() => worldState.value?.autonomy || {});
const clock = computed(() => worldState.value?.clock || {});
const orderedCycles = computed(() => cycles.value.slice().sort((a, b) => (b.created_at || 0) - (a.created_at || 0)));

function fmtTime(ts?: number): string {
  if (!ts) return "—";
  const d = new Date(ts * 1000);
  return d.toLocaleString("zh-CN", { hour12: false, month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
}
function meterPct(value?: number): number {
  return Math.max(0, Math.min(100, Math.round(value || 0)));
}

function responseRate(replied?: number, scored?: number): string {
  if (scored == null || replied == null) return "—";
  return scored > 0 ? Math.round(100 * replied / scored) + "%" : "暂无有效样本";
}

function feedbackLabel(feedback: NonNullable<AutonomyCycle["feedback"]>) {
  const key = feedback.outcome === "ignored" ? feedback.signal : feedback.outcome;
  return OUTCOMES[key] || OUTCOMES[feedback.outcome] || feedback.outcome;
}

const sections = [
  { id:"overview", label:"运行总览", icon:"grid" },
  { id:"growth", label:"目标与成长", icon:"sparkles" },
  { id:"records", label:"行动记录", icon:"history" },
  { id:"rooms", label:"群聊节奏", icon:"users" },
  { id:"reading", label:"阅读与意图", icon:"book" },
] as const;
type Section = typeof sections[number]["id"];
const current = ref<Section>("overview");
const now = ref(Date.now()/1000);
const lastLoaded = ref(0);
const activePersona = computed(() => overview.value.personas?.find(p=>p.persona_id===personaId.value));
const profileName = computed(() => worldState.value?.character?.name || personaId.value || "尚未绑定角色");
const roleStats = computed(() => selectWindow(orderedCycles.value,now.value));
const modeBusy = ref(false);
const saving = ref("");
const totalCycles = ref(0);
const cyclePage = ref(1);
const filter = ref("");
const modeFilter = ref("");
const actionFilter = ref("");
const roomFilter = ref("");
const readingFilter = ref("");
const readingType = ref("threads");
const limit = ref<number>();
const complete = ref(false);
const optionalError = ref("");
const pageSize = 10;
const quota = computed(()=>actionWindow(orderedCycles.value,mode.value,limit.value,now.value,complete.value));
const nextDue = computed(()=> mode.value === "off" ? "已关闭" : prettyMoment(activePersona.value?.next_due_at,now.value));
const growthState = computed(()=>{
  const g = overview.value.growth;
  if (!g?.enabled) return "成长未开启";
  if (mode.value==="off" || !g.actions) return "成长暂停";
  if (mode.value==="shadow") return "影子预演";
  if (!g.writes) return "等待写入权限";
  if (quota.value.limit === 0) return "行动已关闭";
  if (quota.value.remaining===0) return "等待额度恢复";
  if (clock.value.state==="sleep" || clock.value.quiet_now) return "安静时段";
  if (clock.value.state==="busy") return "角色忙碌中";
  return "成长已开启";
});
const metricNames = {curiosity:"好奇心",focus:"专注度",social_drive:"社交意愿",boredom:"无聊感"};
const filtered = computed(()=>orderedCycles.value.filter(c=>
  (!modeFilter.value || c.mode === modeFilter.value) && (!actionFilter.value || c.action === actionFilter.value) &&
  [c.draft_text,c.umo,c.reason,c.cycle_id,explain(c),c.decision?.thread_title,c.intent_id,displayName(c.action)].join(" ").toLowerCase().includes(filter.value.trim().toLowerCase())));
const pages = computed(()=> Math.max(1,Math.ceil(filtered.value.length/pageSize)));
const shown = computed(()=>current.value==="overview" ? orderedCycles.value.slice(0,5) :
  filtered.value.slice((cyclePage.value-1)*pageSize, cyclePage.value*pageSize));
const profiles = computed(()=>(overview.value.group_profiles||[]).filter(g=>g.umo.toLowerCase().includes(roomFilter.value.toLowerCase().trim()))
 .slice().sort((a,b)=>(b.recent_15m??0)-(a.recent_15m??0)));
const readingPage = ref(1);
const matchReading = (s:string) => s.toLowerCase().includes(readingFilter.value.trim().toLowerCase());
const matchedThreads = computed(()=>threads.value.filter(t=>matchReading([t.title,t.note,t.origin,displayName(t.kind),displayName(t.status)].join(" "))));
const matchedIntents = computed(()=>intents.value.filter(i=>matchReading([i.topic,i.draft_text,i.intent_id,i.target_umo,displayName(i.source),displayName(i.status)].join(" "))));
const readingCount = computed(()=>readingType.value==="threads" ? matchedThreads.value.length : matchedIntents.value.length);
const readingPages = computed(()=>Math.max(1,Math.ceil(readingCount.value/pageSize)));
const readingOffset = computed(()=>(readingPage.value-1)*pageSize);
watch([filter,modeFilter,actionFilter,selectedPersona],()=>{cyclePage.value=1;});
watch([readingType,readingFilter,selectedPersona],()=>{readingPage.value=1;});
watch(pages,n=>{cyclePage.value=Math.min(cyclePage.value,n);});
watch(readingPages,n=>{readingPage.value=Math.min(readingPage.value,n);});
function explain(c:AutonomyCycle) {
  const key=c.reason||"";
  if(c.finished_at===0) return "正在考虑";
  if(key==="shadow_life")return "生活预演 · "+displayStage(c.decision?.action_name);
  if(key.startsWith("life:"))return c.decision?.action_result?.summary || displayStage(c.decision?.action_name);
  if(key==="life_unconfirmed")return "没有收到世界回执，请核对生活动态";
  if(key==="life_provider_error")return "写作请求未完成";
  if(key==="life_writer_skipped")return "这次决定不动笔";
  if(key==="life_context_changed")return "生活行动条件已变化";
  if(key.startsWith("life_skipped:"))return "未执行 · "+(({
    life_context_changed:"世界状态已变化", project_changed:"手稿已变化", cooldown:"仍在等待间隔",
    daily_limit:"生活额度用完", invalid_project_text:"稿件无效或重复", invalid_manuscript:"不适合保存的稿件",
    unrelated_revision:"修订稿与原文不符", incomplete_manuscript:"没有收到完整稿件", busy:"角色忙碌", sleep:"安静时段",
  } as Record<string,string>)[key.slice("life_skipped:".length)] || "生活行动已跳过");
  if(REASONS[key])return REASONS[key];
  if(key.startsWith("grow:")||key.startsWith("act:"))return displayStage(key.split(":")[1]);
  if (key==="action_incomplete")return "行动未确认完成";
  if (key==="invalid_choice")return "目标选择无效";
  return key || displayName(c.action);
}
function changeSection(id:Section) {current.value=id; }
let generation = 0;
type CyclePage = {items?: AutonomyCycle[]; total?:number};
async function journal(pid:string,offset:number) {
  return apiGet<CyclePage>(props.apiPrefix+"/autonomy/cycles",{persona_id:pid,offset,limit:200});
}
async function moreRows() {
  if(loading.value || !personaId.value)return;
  const ticket=generation;
  loading.value=true;
  try {
    const rows=await journal(personaId.value,cycles.value.length);
    if(ticket!==generation)return;
    const merged = new Map([...cycles.value,...(rows.items||[])].map(c=>[c.cycle_id,c]));
    cycles.value=Array.from(merged.values());
    totalCycles.value=rows.total??cycles.value.length;
    complete.value=cycles.value.length>=totalCycles.value || (orderedCycles.value[orderedCycles.value.length-1]?.created_at??Infinity)<now.value-86400;
  } catch { pushToast("无法读取更早的记录，请重试","error"); }
  finally { if(ticket===generation)loading.value=false; }
}
async function loadAll():Promise<void> {
  const ticket=++generation;
  loading.value=true;error.value="";optionalError.value="";
  try {
    const ov=await apiGet<AutonomyOverview>(props.apiPrefix+"/autonomy/overview");
    if(ticket!==generation)return;
    overview.value=ov;
    const pid=personaId.value;
    const query={persona_id:pid};
    const empty=Promise.resolve({ok:true,data:{items:[]}});
    const [cy,ints,ws,thr,gr,hin,conf]=await Promise.allSettled([
      pid ? journal(pid,0) : Promise.resolve<CyclePage>({items:[],total:0}),
      pid ? apiGet<unknown>("/api/dynamics/world/autonomy/intents",{...query,limit:200}) : empty,
      pid ? apiGet<unknown>("/api/dynamics/world/autonomy/state",query) : empty,
      pid ? apiGet<unknown>("/api/dynamics/world/autonomy/threads",{...query,limit:120}) : empty,
      pid ? apiGet<GrowthOverview>("/api/dynamics/memory/persona_growth/overview",query) : Promise.resolve<GrowthOverview>({}),
      pid ? apiGet<unknown>("/api/dynamics/world/horizons/interests",query) : empty,
      apiGet<{config?: {autonomy_actions_daily_limit?:number}}>(props.apiPrefix+"/config"),
    ]);
    if(ticket!==generation)return;
    const missing=[cy,ints,ws,thr,gr,hin,conf].flatMap((r,i)=>r.status==="rejected"?[["行动记录","意图","角色状态","阅读","观点","兴趣","行动额度"][i]]:[]);
    optionalError.value=missing.length ? "暂时无法读取"+missing.join("、")+"，其余区域仍可查看。" : "";
    now.value=Date.now()/1000;
    cycles.value=cy.status==="fulfilled" ? cy.value?.items||[] : [];
    totalCycles.value=cy.status==="fulfilled"?cy.value?.total??cycles.value.length:0;
    complete.value=!!pid && cy.status==="fulfilled" && (cycles.value.length>=totalCycles.value ||
      (orderedCycles.value[orderedCycles.value.length-1]?.created_at??Infinity)<now.value-86400);
    limit.value=conf.status==="fulfilled"?conf.value?.config?.autonomy_actions_daily_limit:undefined;
    const world=ws.status==="fulfilled"?unwrapWorld<AutonomyState>(ws.value):null;
    worldState.value=world && (world.autonomy||world.clock)?world:null;
    intents.value=ints.status==="fulfilled" ? unwrapWorld<{items?:IntentRow[]}>(ints.value).items||[]:[];
    threads.value=thr.status==="fulfilled" ? unwrapWorld<{items?:LifeThread[]}>(thr.value).items||[]:[];
    growth.value=gr.status==="fulfilled"?gr.value||{}:{};
    interests.value=hin.status==="fulfilled"?(unwrapWorld<{items?:HorizonInterest[]}>(hin.value).items||[]).slice(0,8):[];
    lastLoaded.value=now.value;
  } catch(e) { if(ticket===generation)error.value=e instanceof Error ? e.message:String(e); }
  finally { if(ticket===generation)loading.value=false; }
}
function choosePersona(ev:Event) {
  selectedPersona.value=(ev.target as HTMLSelectElement).value;
  cycles.value=[]; worldState.value=null;growth.value={};intents.value=[];threads.value=[];interests.value=[];complete.value=false;
  filter.value="";roomFilter.value="";readingFilter.value="";
  void loadAll();
}
async function setMode(next:string) {
  if(modeBusy.value || next===mode.value || loading.value)return;
  if(next==="live" && !await confirmAction({title:"启用正式运行？",target:"所有已接管的角色",message:"符合条件时，角色可以向已接管的群主动发送消息。",confirmLabel:"启用正式运行",danger:false}))return;
  modeBusy.value=true;
  try{
    await apiPost(props.apiPrefix+"/autonomy/mode",{mode:next});
    pushToast("自主模式已切换到"+displayName(next),"success");
    await loadAll();
  } catch(e){pushToast(e instanceof Error?e.message:String(e),"error");}
  finally{modeBusy.value=false;}
}
async function runNow(){
  if(!personaId.value || running.value || mode.value==="off" || loading.value)return;
  const pid = personaId.value, selectedMode = mode.value;
  const rooms = activePersona.value?.rooms ?? [];
  const audience = rooms.length ? "可能发送消息的群聊有 " + rooms.join("、") + "。" : "当前没有可参与的群聊。";
  running.value=true;
  try{
    if(selectedMode==="live" && !await confirmAction({title:"立即考虑一次？",target:profileName.value,
      message:audience+"本次也会处理该角色到期的补充，仍受作息、额度和冷却时间限制。",confirmLabel:"确认执行",danger:false}))return;
    if(pid!==personaId.value || selectedMode!==mode.value)return;
    const res=await apiPost<{latest_cycle?:AutonomyCycle; result?: {postscripts?:AutonomyCycle[]}}>(
      props.apiPrefix+"/autonomy/run_now",{persona_id:pid, mode:selectedMode, rooms});
    const parts = (res.result?.postscripts || []).map(c => shortRoom(c.umo)+" 补充 · "+explain(c));
    if(res.latest_cycle && res.latest_cycle.trigger !== "postscript") parts.push("本轮结果 · "+explain(res.latest_cycle));
    pushToast(parts.join("。") || "本轮暂无可执行的任务","info");
    await loadAll();
  }catch(e){pushToast(e instanceof Error?e.message:String(e),"error");}
  finally{running.value=false;}
}
async function onLabelChange(c:AutonomyCycle,event:Event){
  const input=event.target as HTMLSelectElement;
  const value=input.value;
  saving.value=c.cycle_id;
  try{
    await apiPost(props.apiPrefix+"/autonomy/label",{cycle_id:c.cycle_id,label:value,note:c.label_note||""});
    c.label=value;pushToast("已保存标注","success");
  }catch(e){input.value=c.label||"";pushToast(e instanceof Error?e.message:String(e),"error");}
  finally{saving.value="";}
}
let timer=0;
onMounted(()=>{void loadAll();timer=window.setInterval(()=>{now.value=Date.now()/1000;},30000);});
onUnmounted(()=>{generation++;window.clearInterval(timer);});
async function exportCycles(): Promise<void> {
  try {
    const res = await apiGet<{ jsonl?: string; count?: number }>(`${props.apiPrefix}/autonomy/export`, { limit: 500, mode: "shadow" });
    const blob = new Blob([res.jsonl || ""], { type: "application/jsonl;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "autonomy-shadow.jsonl";
    a.click();
    URL.revokeObjectURL(url);
    pushToast(`已导出 ${res.count || 0} 条影子周期`, "success");
  } catch (e) {
    pushToast(e instanceof Error ? e.message : String(e), "error");
  }
}


</script>

<template>
  <section class="autonomy-view stack" aria-label="群间自主">
    <div class="row-between auto-control">
      <div class="row">
        <select v-if="overview.personas?.length" aria-label="查看角色" class="input person-select" :value="personaId" :disabled="loading||running||modeBusy" @change="choosePersona">
          <option v-for="p in overview.personas" :key="p.persona_id" :value="p.persona_id">{{p.persona_id===personaId ? profileName : p.persona_id}}</option>
        </select>
        <span v-else class="muted">{{ loading ? '加载角色中…' : '暂无已绑定的角色' }}</span>
        <span class="ds-meta load-time" v-if="lastLoaded">更新于 {{ fmtTime(lastLoaded).slice(-5) }}</span>
      </div>
      <div class="row auto-actions">
        <div class="ds-pillset" aria-label="全局自主模式">
          <button v-for="m in MODES" :key="m.value" :title="m.label" :aria-pressed="mode===m.value" :disabled="loading||running||modeBusy||!!error" @click="setMode(m.value)">{{displayName(m.value)}}</button>
        </div>
        <button class="btn btn-sm btn-primary" :disabled="!personaId||mode==='off'||running||loading||modeBusy||!!error" @click="runNow"><AppIcon name="sparkles" :size="15"/>{{running?'考虑中…':mode==='shadow'?'预演一次':'立即考虑'}}</button>
        <button class="btn btn-sm" :disabled="loading||running||modeBusy" title="刷新自主状态" aria-label="刷新自主状态" @click="loadAll"><AppIcon name="refresh" :size="15"/></button>
      </div>
    </div>
    <div v-if="error||optionalError" role="status" class="alert alert-warn row-between">{{ error || optionalError }}<button class="btn btn-sm" @click="loadAll">重试</button></div>
    <nav class="ds-sections auto-sections" aria-label="自主功能">
      <button v-for="tab in sections" :key="tab.id" :class="{active:tab.id===current}" :aria-current="current===tab.id?'page':undefined" @click="changeSection(tab.id)">
        <AppIcon :name="tab.icon" :size="15"/>{{ tab.label }}
        <span v-if="tab.id==='growth' && growth.pending_reviews?.length" class="count attention" title="待审观点">{{growth.pending_reviews.length}}</span>
      </button>
    </nav>
    <template v-if="current==='overview'">
      <div class="auto-pair">
        <article class="auto-scene">
          <QuietHills/>
          <div class="scene-copy">
            <div class="row"><span class="state-dot"></span>{{ displayName(clock.state,'角色近况') }}<span v-if="clock.mood">· {{clock.mood}}</span></div>
            <h2>{{ clock.activity_label || (worldState ? '自己的时间' : '等待角色状态') }}</h2>
            <div class="scene-sub">{{ profileName }}<span v-if="clock.energy!=null"> · 精力 {{meterPct(clock.energy)}}</span><span v-if="clock.quiet_now"> · 安静时段</span></div>
            <div class="scene-next"><AppIcon name="clock" :size="15"/>下次检查 <b>{{nextDue}}</b></div>
          </div>
        </article>
        <article class="card auto-budget">
          <div class="row-between"><h2 class="card-title">成长与行动</h2>
            <span class="badge" :class="quota.remaining===0?'badge-warn':'badge-accent'">{{growthState}}</span>
          </div>
          <div class="quota-line"><span>过去 24 小时</span>
            <b>{{quota.complete?quota.consumed:"—"}} <small>/ {{quota.limit??"—"}} 次</small></b></div>
          <div class="meter"><i :class="{full:quota.remaining===0}" :style="{width: quota.limit && quota.complete ? meterPct(100*quota.consumed/quota.limit)+'%':'0'}"/></div>
          <div class="ds-meta" v-if="mode==='off'">已停止自主考虑，原有作品和记录保留。</div>
          <div class="ds-meta" v-else-if="mode==='shadow'">仅预演决策，不实际发言或保存新作品。</div>
          <div class="ds-meta" v-else-if="quota.releasesAt">最早 {{ prettyMoment(quota.releasesAt,now) }} 恢复额度，届时仍需等待角色选择。</div>
          <div class="ds-meta" v-else-if="quota.remaining!=null">剩余 {{quota.remaining}} 次 · 成长检查至少间隔 {{overview.growth?.interval??'—'}} 小时</div>
          <div v-else class="ds-meta">额度数据不完整，请查看行动记录。</div>
          <div class="row-between quota-note"><span class="ds-meta">{{ !overview.growth?.writes ? '写入已关闭' : overview.growth?.limited ? '仅成长写入' : overview.life_settings?.limited ? '仅成长与生活写入' : '允许内部写入' }}</span><button class="inline-action" @click="changeSection('growth')">管理成长 →</button></div>
        </article>
      </div>
      <LifePanel v-if="activePersona?.life && overview.life_settings" :key="personaId" :state="activePersona.life"
        :settings="overview.life_settings" :growth-only="!!overview.growth?.limited" :mode="mode" :now="now"
        :prefix="apiPrefix" :reload="loadAll" :busy="loading || running || modeBusy || !!error"/>
      <div class="ds-kpi">
      <div><span class="label"><AppIcon name="activity" :size="15"/>检查次数</span><strong>{{ stats.cycles_24h ?? '—' }}</strong><small>全局近 24 小时 · 保留日志 {{stats.cycles??'—'}} 条，含预演发言 {{stats.speak_shadow??'—'}} 条</small></div>
      <div><span class="label"><AppIcon name="message" :size="15"/>主动发出</span><strong>{{stats.speak_live??'—'}}</strong><small>全局回执 · 可评分 {{stats.outcomes_scored??'—'}} · 无活动 {{stats.outcomes_no_activity??'—'}}</small></div>
      <div><span class="label"><AppIcon name="users" :size="15"/>确认接话</span><strong>{{stats.outcomes_replied??'—'}}</strong><small>{{responseRate(stats.outcomes_replied,stats.outcomes_scored)}} · 有活动未接话 {{stats.outcomes_no_direct_response??'—'}} · 明确拒绝 {{stats.outcomes_negative??'—'}}</small></div>
        <button @click="changeSection('records')"><span class="label"><AppIcon name="alert" :size="15"/>运行异常</span><strong :class="{'warn-text':stats.errors_24h}">{{stats.errors_24h??'—'}}</strong><small>全局近 24 小时 · 无效选择 {{stats.invalid_24h??'—'}}</small></button>
      </div>
    </template>
    <div v-if="current==='overview'||current==='records'" :class="current==='overview'?'auto-bottom':'stack'">
      <article class="card stack journal">
        <div class="row-between">
          <h2 class="card-title">{{current==='overview'?'最近行动':'行动记录'}}</h2>
          <button v-if="current==='overview'" class="inline-action" @click="changeSection('records')">全部记录 →</button>
          <button v-else class="btn btn-sm" @click="exportCycles" title="导出最近 500 条影子记录"><AppIcon name="download" :size="14"/>导出影子记录</button>
        </div>
        <template v-if="current==='records'">
          <div class="ds-formrow">
            <label class="ds-lookup"><AppIcon name="search" :size="15"/><input v-model="filter" type="search" aria-label="搜索行动" placeholder="搜索群号、内容或原因"/></label>
            <select class="input" v-model="modeFilter" aria-label="记录模式"><option value="">全部模式</option><option value="live">正式</option><option value="shadow">影子</option></select>
            <select class="input" v-model="actionFilter" aria-label="行动类型"><option value="">全部行动</option><option v-for="(txt,id) in ACTION_LABELS" :key="id" :value="id">{{txt}}</option></select>
          </div>
          <div class="ds-meta">当前角色近 24 小时 {{roleStats.length}}{{complete?'':'+'}} 次检查 · 已加载 {{cycles.length}} / {{totalCycles}} 条 · 筛选命中 {{filtered.length}} 条</div>
        </template>
        <div v-if="!shown.length" class="ds-empty">{{loading?'正在读取…':cycles.length?'没有匹配的记录。':'这个角色还没有行动记录。'}}</div>
        <div v-else class="journal-list">
          <details v-for="c in shown" :key="c.cycle_id" class="journal-item">
            <summary>
              <span class="event-icon" :class="c.action"><AppIcon :name="c.action==='speak'?'message':c.action==='grow'?'sparkles':c.action==='stay'?'moon':c.action==='observe'?'eye':'book'" :size="16"/></span>
              <span class="event-copy"><b>{{ c.finished_at===0?'考虑中':displayName(c.action) }}</b>
                <span v-if="c.mode==='shadow'" class="badge badge-info">影子</span>
                <span v-if="c.feedback" class="badge">{{feedbackLabel(c.feedback)}}</span>
                <small>{{explain(c)}}{{c.umo?' · '+shortRoom(c.umo):''}}</small></span>
              <time>{{ prettyMoment(c.created_at,now) }}</time>
              <span class="disclosure">›</span>
            </summary>
            <div class="event-body">
              <div class="ds-meta">{{displayName(c.trigger)}} · {{displayName(c.mode)}} · 模型调用 {{c.llm_calls??0}} 次 · {{Math.round(c.latency_ms||0)}} ms
                <span v-if="c.state?.eligible_groups!=null"> · {{c.state.eligible_groups}} 个可选群</span>
                <span v-if="c.state?.wake"> · {{wakeNames[c.state.wake] || c.state.wake}}</span>
                <span v-if="c.state?.step"> · 第 {{c.state.step}} 步</span>
                <span v-if="c.state?.priority" class="badge badge-accent">优先回顾</span>
                <span v-if="c.decision?.observed_lines!=null"> · 读取 {{c.decision.observed_lines}} 条</span></div>
              <p>{{explain(c)}}</p>
              <p v-if="c.action==='life' && c.decision?.reason" class="ds-meta">{{ c.decision.reason }}</p>
              <div v-if="c.decision?.life_event || c.decision?.action_result?.event_id" class="ds-meta">
                世界记录 {{c.decision.life_event || c.decision.action_result?.event_id}}
                <span v-if="c.decision.action_result?.intent_id"> · 已生成分享候选 {{c.decision.action_result.intent_id}}</span>
              </div>
              <p class="draft" v-if="c.draft_text">{{c.draft_text}}</p>
              <div class="draft" v-if="c.decision?.preview"><b>预演 · {{displayStage(c.decision.operation)}}</b>
                <p>{{c.decision.preview.title || c.decision.preview.method_title}} {{c.decision.preview.motive}}</p>
                <p>{{c.decision.preview.text || c.decision.preview.next_step || c.decision.preview.guidance}}</p>
              </div>
              <div v-if="c.decision?.thread_title||c.decision?.action_result?.top">{{c.decision.thread_title||c.decision.action_result?.top}}</div>
              <div v-if="c.feedback" class="ds-meta">{{SIGNALS[c.feedback.signal]||c.feedback.signal}}
                <span v-if="c.feedback.delay_seconds!=null"> · {{Math.round(c.feedback.delay_seconds)}} 秒后</span>
                <span v-if="c.feedback.receipts"> · {{c.feedback.receipts}} 个回执</span></div>
              <div class="row-between">
                <span class="ds-meta mono">{{c.intent_id||c.cycle_id}} {{c.umo}}</span>
                <select class="input" :aria-label="'标注 '+c.cycle_id" :value="c.label||''" :disabled="!!saving" @change="onLabelChange(c,$event)">
                  <option value="">未标注</option><option v-for="(txt,key) in LABELS" :key="key" :value="key">{{txt}}</option>
                </select>
              </div>
            </div>
          </details>
        </div>
        <div class="ds-pager" v-if="current==='records'">
          <span>第 {{cyclePage}} / {{pages}} 页</span>
          <button class="btn btn-sm" v-if="cycles.length<totalCycles" :disabled="loading" @click="moreRows">加载更早记录</button>
          <button class="btn btn-sm" :disabled="cyclePage===1" @click="cyclePage--">上一页</button>
          <button class="btn btn-sm" :disabled="cyclePage===pages" @click="cyclePage++">下一页</button>
        </div>
        <details class="ds-meta" v-if="current==='records'"><summary>如何统计与标注</summary>
      <p>发出后观察 30 分钟。回应率按确认接话数除以可评分数计算。无活动、旧版未核实 {{stats.outcomes_legacy??0}} 条、观察中 {{stats.outcomes_pending??0}} 条和已失效 {{stats.outcomes_invalid??0}} 条均不参与评分。保留日志中已标注 {{stats.labelled??0}} 条。</p>
          <p>可对主动发言、时机、内容或合适的沉默分别标注。展开记录可查看详情。</p>
        </details>
      </article>
      <aside v-if="current==='overview'" class="card stack driver">
        <h2 class="card-title">此刻的驱动力</h2>
        <template v-if="worldState">
          <div class="driver-row" v-for="(name,k) in metricNames" :key="k"><span>{{name}}</span>
            <div class="meter"><i :style="{width:meterPct(state[k])+'%'}"/></div><b>{{state[k]==null?'—':meterPct(state[k])}}</b></div>
          <div class="interest-block"><div class="row-between"><b>最近感兴趣</b><button class="inline-action" @click="changeSection('reading')">查看见闻 →</button></div>
            <div v-if="interests.length" class="row"><span v-for="it in interests.slice(0,5)" :key="it.topic" class="badge" :title="it.summary">{{it.topic}}</span></div>
            <div v-else class="ds-meta">尚未收集到兴趣。</div>
          </div>
          <small class="ds-meta" v-if="worldState?.reading_block">{{REASONS[worldState.reading_block]||worldState.reading_block}}</small>
        </template>
        <div v-else class="ds-empty">暂时读不到角色状态。</div>
      </aside>
    </div>
    <AutonomyGrowth v-if="current==='growth'" :pid="personaId" :mode="mode" :prefix="apiPrefix" :growth="growth"
      :enabled="!!overview.growth?.enabled" :limited="!!overview.growth?.limited" :actions="!!overview.growth?.actions"
      :agency="!!overview.growth?.agency" :steps="overview.growth?.steps ?? 2" :reserve="overview.growth?.reserve ?? 1"
      :writes="!!overview.growth?.writes" :interval="overview.growth?.interval || 4" :cycle="orderedCycles[0]?.cycle_id" :reload="loadAll"/>
    <article v-if="current==='rooms'" class="card stack">
      <div class="row-between"><h2 class="card-title">群聊节奏 <small class="ds-meta">全局 · 近 14 天</small></h2>
        <label class="ds-lookup"><AppIcon name="search" :size="15"/><input v-model="roomFilter" type="search" placeholder="搜索群号" aria-label="搜索群号"/></label>
      </div>
      <div v-if="!profiles.length" class="ds-empty">没有对应的群聊数据。</div>
      <div class="ds-table-scroll" v-else><table class="ds-table"><thead><tr><th>群聊</th><th>当前状态</th><th>近 15 分钟</th><th>发出 / 可评分</th><th>确认接话</th><th>无活动</th><th>有活动未接话</th><th>明确拒绝</th><th>回应率</th><th>常活跃时段</th></tr></thead>
        <tbody><tr v-for="g in profiles" :key="g.umo"><td :title="g.umo"><b>{{shortRoom(g.umo)}}</b></td>
          <td><span class="badge" :class="g.fatigued?'badge-warn':'badge-accent'">{{g.fatigued?'暂缓打扰':'适合度 '+(g.score??'—')}}</span></td>
          <td>{{g.recent_15m??0}} 条</td><td>{{g.sent_14d??0}} / {{g.scored_14d??'—'}}</td><td>{{g.replied_14d??0}}</td>
          <td>{{g.no_activity_14d??'—'}}</td><td>{{g.no_direct_response_14d??'—'}}</td><td>{{g.negative_14d??0}}</td>
          <td>{{responseRate(g.replied_14d,g.scored_14d)}}</td>
          <td>{{g.active_hours?.map(h=>h+'时').join(' · ')||'—'}}</td></tr></tbody></table></div>
    </article>
    <article v-if="current==='reading'" class="card stack">
      <div class="row-between">
        <div class="ds-pillset"><button :aria-pressed="readingType==='threads'" @click="readingType='threads'">阅读进展 {{threads.length}}</button><button :aria-pressed="readingType==='intents'" @click="readingType='intents'">待办与意图 {{intents.length}}</button></div>
        <label class="ds-lookup"><AppIcon name="search" :size="15"/><input v-model="readingFilter" type="search" aria-label="搜索阅读与意图" placeholder="搜索话题、来源或状态"/></label>
      </div>
      <div class="ds-empty" v-if="!readingCount">暂无符合条件的记录。</div>
      <div v-else-if="readingType==='threads'" class="reading-list">
        <details v-for="t in matchedThreads.slice(readingOffset,readingOffset+pageSize)" :key="t.thread_id">
          <summary><span class="badge">{{displayName(t.status)}}</span> <b>{{t.title}}</b><small>{{displayName(t.origin)}} · {{t.progress?.entries?.length||0}} 次进展 · {{prettyMoment(t.last_advanced_at||t.updated_at,now)}}</small></summary>
          <p v-if="t.note">{{t.note}}</p><p v-for="(e,i) in t.progress?.entries" :key="i"><b>{{displayStage(e.stage)}}</b> · {{e.note}}</p>
        </details>
      </div>
      <div v-else class="reading-list">
        <details v-for="i in matchedIntents.slice(readingOffset,readingOffset+pageSize)" :key="i.intent_id">
          <summary><span class="badge">{{displayName(i.status)}}</span> <b>{{i.topic||i.draft_text||displayName(i.kind)}}</b><small>{{displayName(i.source)}} · {{displayName(i.kind)}} · {{shortRoom(i.target_umo)}}</small></summary>
          <p>{{i.draft_text}}</p><small class="ds-meta">{{i.intent_id}} · {{i.audience_scope || '未限定'}}<span v-if="i.next_consider_after"> · {{prettyMoment(i.next_consider_after,now)}} 后考虑</span></small>
        </details>
      </div>
      <div v-if="readingPages>1" class="ds-pager"><span>第 {{readingPage}} / {{readingPages}} 页</span>
        <button class="btn btn-sm" :disabled="readingPage===1" @click="readingPage--">上一页</button><button class="btn btn-sm" :disabled="readingPage===readingPages" @click="readingPage++">下一页</button>
      </div>
    </article>
  </section>
</template>
<style scoped src="./autonomy/overview.css"></style>


