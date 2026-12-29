/** Offline preview, uses no host settings or stored provider credentials. */
import type { Model, ModelForm, Role, Snapshot, Task } from "../views/core/modelCenter";
import { selected } from "../views/core/modelCenter.ts";

function model(id: string, name: string, local = false): Model {
  return { id, model: name, local, registered:local, vision:local, candidate:null,
    images:local, tools:true, structured:local ? true : null};
}
function task(module:string,group:string,field:string,label:string,role:Role,native="demo-chat"): Task {
  return {key:module+"."+field, module,group,field,label,role,native,before:native,after:native,managed:false};
}
const tasks = [
  task("chat_dynamics","核心","reply_provider","群聊回复","main"),
  task("chat_dynamics","核心","private_reply_provider_id","私聊回复","main"),
  task("chat_dynamics","核心","decision_provider","Jev 接话判断","decision","demo-judge"),
  task("chat_dynamics","核心","vision_provider","群聊识图","vision","demo-local"),
  task("dynamics_memory","记忆","feedback_eval_provider_id","反馈提炼","background"),
  task("dynamics_memory","记忆","embedding_provider_id","记忆向量","embedding","demo-embed"),
  task("dynamics_memory","记忆","rerank_provider_id","记忆重排","rerank","demo-rerank"),
  task("dynamics_world","世界","narrative_provider_id","作息与叙事","background"),
  task("visual_media","视觉","vision_provider_id","表情审核","vision","demo-local"),
];
const original:ModelForm={ main:"demo-chat",background:"",vision:"",decision:"",embedding:"",rerank:"",local_text:false,
  links:Object.fromEntries(tasks.slice(1).map(t=>[t.key,"follow"])) };
let active: {title:string;form:ModelForm;preferredMain?:string}|undefined;
let previous: typeof active;
let serial=0;
const presets:Record<string,ModelForm> = Object.create(null);
function read():Snapshot {
  const form=active?.form ?? original;
  const main = form.local_text ? active?.preferredMain || original.main : form.main;
  return structuredClone({
    revision:String(serial),title:active?.title ?? "各插件原配置",active:!!active,
    previous:previous?.title??"",form, suggested:original, presets,protected:false,
    roles:{main:"主聊天",background:"后台分析",vision:"本地识图",decision:"原生抉择",embedding:"向量",rerank:"重排"},
    pools:{chat:[model("demo-chat","示例聊天模型"),model("demo-local","示例本地模型",true)],
      decision:[model("demo-judge","Jev")],embedding:[model("demo-embed","示例向量模型")],rerank:[model("demo-rerank","示例重排")]},
    templates:[
      {id:"quality",title:"质量优先",form:{...form,main,background:"",local_text:false},missing:[]},
      {id:"economy",title:"性价比优先",form:{...form,main,background:"demo-local",local_text:false},missing:[]},
      {id:"local",title:"全本地文本",form:{...form,main:"demo-local",background:"",local_text:true},missing:[]},
    ],
    warnings:[],options:{},tasks:tasks.map(t=>({...t,before:selected(t,form)})), repeated:4,participation:"jev",routing:"rerank"
  });
}
export function mockModelCenter(action:string, raw:unknown) {
  if(action==="model-center")return read();
  const req=raw as {revision:string;action?:string;form:ModelForm;template?:string;name:string;confirm?:boolean;ticket?:string};
  const info=read();
  if(req.revision!==info.revision)throw Error("请重新读取模型清单。");
  if(action.endsWith("/presets") && req.confirm){
    if(req.action==="delete")delete presets[req.name];
    else presets[req.name]=structuredClone(req.form);
    serial++;
    return read();
  }
  const next=req.action==="release"?undefined:req.action==="undo"?previous:{
    preferredMain: req.form.local_text ? active?.preferredMain || info.form.main : req.form.main,
    title:info.templates.find(t=>t.id===req.template)?.title ?? "自定义",form:req.form};
  const form=next?.form??original;
  const ticket="preview-"+serial;
  if(action.endsWith("/preview"))return {
    changes:info.tasks.map(t=>({...t,after:selected(t,form),managed:!!next})).filter(t=>t.after!==t.before||!active||!next),
    notes:["演示模式仅修改本页临时数据。"],blocked:[],ticket,title:next?.title??"各插件原配置",
    action:req.action??"switch",embedding_change:false,local_text:form.local_text
  };
  if(action.endsWith("/apply")&&req.ticket===ticket&&req.confirm){
    previous=req.action==="undo"?undefined:active??{title:"各插件原配置",form:original};
    active=next?.title==="各插件原配置"?undefined:structuredClone(next);
    serial++;
    return read();
  }
  throw Error("请预览后确认切换。");
}
