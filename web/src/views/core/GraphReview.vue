<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { apiGet, apiPost } from "@/api/client";
import { downloadTextFile } from "@/composables/useSafety";
import type { DecisionSnapshot } from "@/composables/decisionSnapshots";

import { groupScope, outcomes, threadInfo } from "./threadGraph";

type Review = { topic: string; recipient: string; expected_ref: string; revision: number };
type Trace = {
  version: number; source?: string; stage?: string; quote?: string; parent?: string;
  thread_id?: string; candidates?: string[]; hint?: string; hint_score?: number;
  first?: number; second?: number; state?: Record<string, unknown>;
};
type Route = {
  topic_id?: string; topic_confidence?: number; addressee_ids?: string[];
  bot_is_addressee?: boolean; addressee_confidence?: number; reason?: string;
};
const props = defineProps<{ snapshot: DecisionSnapshot; apiPrefix: string; busy: boolean }>();
const decision = computed(() => props.snapshot.decision_json || {});
const route = computed(() => (decision.value.routing || {}) as Route);
const graph = computed(() => (decision.value.graph || {}) as Trace);
const eligible = computed(() => graph.value.version === 1 && groupScope(props.snapshot.umo));
const model = computed(() => threadInfo(props.snapshot));
const review = ref<Review | null>(null);
const revision = ref(0);
const emit = defineEmits<{ stored:[id:number,review:Review|null,revision:number] }>();
const target = ref("");
const topic = ref("");
const refId = ref("");
const counts = ref({ reviewed: 0, uncertain: 0 });
const saving = ref(false);
const exporting = ref(false);
const note = ref("");
const error = ref("");
const options: Record<string, string> = {
  correct: "话题正确", new: "应另开话题", missed: "漏接旧话题", wrong: "串到其他话题", uncertain: "暂时无法判断",
};
const recipients: Record<string, string> = {
  correct: "对象正确", bot: "应指向 Bot", other: "应指向其他成员", room: "应为公开闲聊", uncertain: "暂时无法判断",
};
const source: Record<string,string> = {
  quote: "明确引用", continuation: "本人续句", lexical: "文字重合", rerank: "话题重排",
  llm: "模型归属", new: "未匹配旧话题", none: "归属未定", answer: "问答接续",
};
const stages: Record<string,string> = {
  topic_join: "沿用上文话题",
  threadlm_hint: "ThreadLM 话题参考", rules: "规则判断", few_candidates: "不足两个候选", accepted: "已采纳重排", rerank_rejected: "重排未提供有效匹配",
  rerank_error: "重排不可用", rerank_hint: "仅供回复参考", lexical_hint: "弱相关线索",
  low_score: "分数不足", ambiguous: "候选接近", llm: "模型判断",
};
const status: Record<string,string> = {
  pending_question:"待回答", waiting_feedback:"等反馈", pending_correction:"待纠正", shared_joke:"共同玩笑", topic_closed:"已收尾",
};
const quoteNames:Record<string,string>={platform:"平台回执已关联",node:"图内引用",missing:"未找到原节点",outside_window:"超出窗口"};
const flags = computed(() => Object.entries(status).filter(([k]) => graph.value.state?.[k]).map(([,v])=>v));
const candidateIds = computed(() => Array.from(new Set([...(graph.value.candidates || []),
    ...(props.snapshot.history_window || []).map(h=>h.topic_id || "")])).filter(id=>id && id!==route.value.topic_id));
function topicTitle(id: string) {
  const history = props.snapshot.history_window || [];
  const h = [...history].reverse().find(item => item.topic_id === id && item.text?.trim());
  if (!h) return id + " · 历史窗口外";
  return id + " · " + (h.sender_name || "成员") + "「" + h.text!.trim().slice(0, 32) + "」";
}
const correcting = computed(()=> topic.value === "wrong" || topic.value === "missed");
const score = (n?:number) => typeof n === "number" && Number.isFinite(n) ? n.toFixed(3) : "—";
function restore(r:Review|null,rev=0) {
  revision.value=rev || r?.revision || 0;
  review.value=r;
  topic.value=r?.topic || "";
  target.value=r?.recipient || "";
  refId.value=r?.expected_ref || "";
}
let statsRequest = 0;
async function stats(){
  const request = ++statsRequest;
  const s=props.snapshot.umo;
  try {
    const res=await apiGet<{reviewed:number;uncertain:number}>(props.apiPrefix+"/graph-review/stats",{umo:s});
    if(props.snapshot.umo===s && request===statsRequest) counts.value=res;
  } catch { if(props.snapshot.umo===s && request===statsRequest) error.value="审核统计读取失败。"; }
}
watch(()=>[props.snapshot.decision_id,props.snapshot.graph_review,props.snapshot.graph_review_revision,props.busy] as const,()=>{
  if(saving.value && props.snapshot.graph_review_revision===revision.value) return;
  restore(props.snapshot.graph_review || null,props.snapshot.graph_review_revision);
  note.value=error.value="";
  if(eligible.value && !props.busy) void stats();
},{immediate:true});
async function save(clear=false){
  if(saving.value||props.busy||!eligible.value) return;
  const {decision_id,umo}=props.snapshot;
  saving.value=true; error.value=note.value="";
  try{
    const res=await apiPost<{ok:boolean;review:Review|null;revision:number}>(props.apiPrefix+"/graph-review/label",{
      decision_id,umo,revision:revision.value,
      ...(clear?{clear:true}:{topic:topic.value,recipient:target.value,expected_ref:correcting.value?refId.value:""}),
    });
    if(!res.ok) throw new Error("未收到保存回执");
    if(props.snapshot.decision_id!==decision_id) return;
    restore(res.review,res.revision);
    emit("stored",decision_id,res.review,res.revision);
    note.value=clear?"已撤销本条审核。":"已保存到本机。";
    await stats();
  }catch(e){error.value=String(e);}
  finally{saving.value=false;}
}
async function download(){
  if (exporting.value || !eligible.value) return;
  exporting.value=true; error.value=note.value="";
  const scope=props.snapshot.umo;
  try{
    const out=await apiGet<{format:string;total:number;items:unknown[]}>(props.apiPrefix+"/graph-review/export",{umo:scope});
    if(scope!==props.snapshot.umo) return;
    if(out.format!=="graph-review-v1"||!Array.isArray(out.items))throw new Error("归属导出格式错误");
    if(!out.total){note.value="还没有可导出的明确标注。";return;}
    downloadTextFile("dialogue-review-"+new Date().toISOString().slice(0,10)+".json", JSON.stringify(out,null,2),"application/json;charset=utf-8");
    note.value="已导出本群 "+out.total+" 条人工审核结果。";
  }catch(e){error.value=String(e);}
  finally{exporting.value=false;}
}
</script>

<template>
  <section class="graph-check card-subtle" aria-label="对话归属审核">
    <div class="gc-title"><strong>对话归属审核</strong><span class="muted" v-if="eligible">本群已审 {{ counts.reviewed }} 条，含待定 {{ counts.uncertain }} 条</span></div>
    <p class="muted" v-if="!eligible">仅对新增的群聊归属快照开放。旧记录与私聊不进入评估集。</p>
    <template v-else>
      <div class="gc-facts">
        <div>话题依据<b>{{ source[graph.source || ''] || "规则" }} · {{ score(route.topic_confidence) }}</b></div>
        <div>接收对象<b>{{ route.bot_is_addressee ? 'Bot' : route.addressee_ids?.length ? '其他成员' : '未指定' }} · {{ score(route.addressee_confidence) }}</b></div>
        <div>候选 {{ graph.candidates?.length ?? 0 }} 个<b>{{ stages[graph.stage || ''] || '规则判断' }}</b></div>
      </div>
      <p v-if="model" class="gc-state">
        <strong>ThreadLM {{ model.version }} · {{ outcomes[model.status][0] }}</strong>
        <span v-if="model.ms!=null"> · {{ model.ms }} ms</span>
        <span v-if="model.adopted"> · 已采纳</span>
        <span v-if="model.parent"> · 对应原句 #{{ model.parent }}</span>
        <span v-if="model.hint"> · 提供一条话题参考</span>
        <br />{{ outcomes[model.status][1] }}
      </p>
      <p class="mono">话题 {{ graph.source==="new" && route.topic_id===snapshot.msg_id ? '当时未匹配' : route.topic_id || '—' }}　线程 {{ graph.thread_id || '—' }}</p>
      <p v-if="graph.quote || graph.parent">{{ quoteNames[graph.quote || ''] || '关联上文' }}　{{ graph.parent || '—' }}</p>
      <p v-if="graph.first != null">重排前两名　{{ score(graph.first) }} / {{ score(graph.second) }}</p>
      <p v-if="graph.hint && !model?.hint">候选参考话题 {{ graph.hint }} · {{ score(graph.hint_score) }}，只在准备回复时筛选</p>
      <p v-if="flags.length" class="gc-state">{{ flags.join(" · ") }}</p>
      <div class="gc-form">
        <label>话题是否正确
          <select v-model="topic" class="select" :disabled="saving || busy">
            <option value="" disabled>选择话题判断</option><option v-for="(v,k) in options" :key="k" :value="k">{{ v }}</option>
          </select>
        </label>
        <label>接收对象是否正确
          <select v-model="target" class="select" :disabled="saving || busy">
            <option value="" disabled>选择对象判断</option><option v-for="(v,k) in recipients" :key="k" :value="k">{{ v }}</option>
          </select>
        </label>
      </div>
      <label v-if="correcting">应接回的话题
        <select v-model="refId" class="select" :disabled="saving || busy">
          <option value="">未列出或暂不指定</option><option v-for="id in candidateIds" :key="id" :value="id">{{ topicTitle(id) }}</option>
        </select>
      </label>
      <p class="muted" v-if="correcting && refId">{{ topicTitle(refId) }}</p>
      <div class="gc-actions">
        <button type="button" class="btn btn-primary btn-sm" :disabled="!topic || !target || busy || saving" @click="save(false)">{{ review ? '更新归属标注' : '保存归属标注' }}</button>
        <button v-if="review" class="btn btn-sm" type="button" :disabled="busy || saving" @click="save(true)">撤销本条</button>
        <button class="btn btn-sm" type="button" :disabled="busy || saving || exporting" @click="download">导出本群匿名特征</button>
      </div>
      <p class="muted">与下方的参与决策标注分开保存。人工标注在快照轮换后保留。待定项不导出，导出文件不含原文、编号或时间。</p>
      <p role="status" v-if="note" class="gc-state">{{ note }}</p>
      <p role="alert" v-if="error">{{ error }}</p>
    </template>
  </section>
</template>

<style scoped>
.graph-check{display:grid;scroll-margin-top:76px;gap:10px;min-width:0;line-height:1.6;font-size:12.5px;overflow-wrap:anywhere}
.gc-title,.gc-actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap;justify-content:space-between}
.gc-title strong{font-size:14px}
.gc-actions{justify-content:flex-start}
.gc-facts,.gc-form{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(148px,100%),1fr));gap:8px}
.gc-facts div{padding:9px 11px;background:var(--ds-card,rgba(100,145,132,.075));border:1px solid var(--ds-border);border-radius:8px;min-width:0}
.gc-facts b,.graph-check label{display:grid;gap:4px;min-width:0}
.graph-check .select{width:100%;min-width:0;max-width:100%}
.graph-check p{margin:0}
.gc-state{color:var(--ds-accent,#277855)}
[role="alert"]{color:var(--ds-danger,#b34939)}
</style>

