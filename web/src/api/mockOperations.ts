/** Explicit offline demo only. All changes are volatile. */
import type { Launch, Inputs, Profile } from "../views/core/launch";
import type { Settings } from "../views/core/usagePolicy";
import { mockGroupWork } from "./mockGroupWork.ts";
import { mockModelCenter } from "./mockModelCenter.ts";
const rooms = ["qq:group:10086","qq:group:20480"];
const initial: Launch = {
  recommended:"enhanced",new_install:false,previous:null,
  selected:{presence_knob:"sensible",shadow_mode:false,reply_provider:"demo-chat",decision_provider:"demo-judge",takeover_groups:["10086","20480"]},
  profiles:[
    {id:"light",title:"点名才回",hint:"一个聊天模型即可。仅在直接招呼时参与。",missing:[]},
    {id:"standard",title:"自然群聊",hint:"用聊天模型判断是否接话。旁听判断也会消耗额度。",missing:[]},
    {id:"enhanced",title:"独立决策",hint:"分别使用抉择与重排服务，支持多人讨论归属。",missing:[]},
    {id:"local",title:"本地对话",hint:"核心群聊文字只交给本机模型。",missing:[]},
  ],
  pools:{
    chat:[{id:"demo-chat",model:"示例聊天模型",local:false},{id:"demo-local",model:"示例本地模型",local:true}],
    decision:[{id:"demo-judge",model:"示例抉择模型",local:true}],rerank:[{id:"demo-rerank",model:"示例重排模型",local:true}],
    embedding:[{id:"demo-embed",model:"示例向量模型",local:true}],stt:[]
  },
  warnings:[{level:"warning",code:"missing_rerank",message:"当前没有选择重排服务，部分讨论归属将沿用规则。"}],
  platforms:[{id:"qq",name:"aiocqhttp",label:"QQ OneBot",running:true,status:"running",verified:false,
    capabilities:{image:"conditional",record:"conditional",video:"conditional",file:"conditional",nodes:"conditional"}}],
  tools:["astr_kb_search","memory_recall","query_group_chronicle","query_group_social"].map(name=>
    ({name,source:"host",access:"read",egress:"local",active:true,cost:"medium",requires_authorization:true})),
};
let state = structuredClone(initial);
let previous = structuredClone(initial);
let models: Profile[] = [];
let version=0;
let prices: Settings = {global:{tokens:0,cost:0},per_umo:{tokens:0,cost:0},near_ratio:.8,cooldown_seconds:300,overrides:{},prices:[]};
export function mockOperations(method:string, path:string, raw:unknown) {
  const [url,qs] = path.split("?");
  if(!url?.startsWith("/api/dynamics/core/")) return;
  const action=url.substring("/api/dynamics/core/".length);
  const umo=new URLSearchParams(qs).get("umo") || "";
  const request=(raw||{}) as Inputs & {profiles:Profile[];settings:Settings;revision:string};
  const revision="demo"+version;
  if(action==="model-center" || action.startsWith("model-center/")) return mockModelCenter(action, raw);
  if(action==="group-work") return mockGroupWork(umo);
  if(action==="matrix") return {total:2,items:rooms.map((umo,i)=>({
    umo,group_id:umo.split(":")[2],bound:true,live:true,takeover_enabled:true,shadow_mode:false,is_private:false,
    turns:i?15:42,replies:i?3:11,reply_rate:i?.2:.262,presence_knob:"sensible",vibe_mode:i?"chill_fade":"fast_banter",
    msg_per_min:i?1.2:8.4,cooldown_remaining_s:0,rate_series:[2,3,4,5,3,4,3,4]
  }))};
  if(action==="health") return {healthy:true,warnings:state.warnings};
  if(action==="launch") return structuredClone(state);
  if(action==="local-models"){
    if(method==="POST"){models=structuredClone(request.profiles);version++;}
    return {profiles:structuredClone(models),revision:"demo"+version};
  }
  if(action==="launch/undo"){state=structuredClone(previous);version++;return structuredClone(state);}
  if(action==="launch/apply"||action==="launch/preview"){
    const assignments: Record<string,string|boolean|string[]> = {presence_knob:request.mode==="light"?"ghost":"sensible",
      shadow_mode:request.shadow,reply_provider:request.chat,participation_backend:request.mode==="enhanced"?"jev":"llm",
      core_local_text:request.mode==="local"};
    if(request.group) assignments.takeover_groups=[...(state.selected.takeover_groups as string[]),request.group];
    const keys:Record<string,string>={presence_knob:"参与程度",shadow_mode:"仅观察",reply_provider:"回复模型",
      participation_backend:"接话判断",core_local_text:"核心文本仅限本机",takeover_groups:"指定群"};
    const title=state.profiles.find(p=>p.id===request.mode)?.title||"离线演示";
    if(action==="launch/preview")return {revision,title,notes:["离线演示只会临时更改示例数据。"],
      changes:Object.entries(assignments).filter(([k,v])=>state.selected[k]!==v)
      .map(([key,after])=>({key,after,before:state.selected[key],label:keys[key]}))};
    previous=structuredClone(state);version++;
    state={...state,selected:{...state.selected,...assignments},warnings:[],previous:{title,revision,at:Date.now()/1000}};
    return structuredClone(state);
  }
  if(action==="usage-policy"){
    if(method==="POST"){version++;prices=structuredClone(request.settings);}
    const summary={calls:0,total_tokens:0,estimated_cost:null,unknown_cost_calls:0,messages:0,message_coverage:"tracked",
      tokens_per_1k_messages:null,cost_per_1k_messages:null,reported_tokens:0,estimated_tokens:0,
      unknown_usage_calls:0,cached_tokens:0,cache_known_calls:0,cache_hit_ratio:null};
    const daily=(limit:Settings["global"])=>({...limit,used_tokens:0,used_cost:null,unknown_cost_calls:0,ratio:0,
      state:limit.tokens||limit.cost?"normal":"unlimited"});
    return {revision:"demo"+version,settings:structuredClone(prices),report:{
      day:new Date().toISOString().slice(0,10),umo,summary,by_model:[],
      by_umo:rooms.filter(id=>!umo||id===umo).map(id=>({...summary,umo:id,budget:daily(prices.overrides[id]||prices.per_umo)})),
      budgets:{global:daily(prices.global),umo:umo?daily(prices.overrides[umo]||prices.per_umo):null}}};
  }
  if(action==="quality-sample"){
    const empty={total:0,reviewed:0,errors:0,coverage:null,error_rate:null,label_counts:{}};
    return {date:new Date().toISOString().slice(0,10),population:empty,sample:empty,items:[],show_content:false,warning:"离线演示未连接真实样本。"};
  }
}
