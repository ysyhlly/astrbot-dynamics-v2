/// <reference lib="es2022.intl" />
import { groupScope, type Relation, type Vertex } from "./threadGraph.ts";

export type TopicBrief = {
  title: string;
  sentence: string;
  /** Messages quoted in the sentence, in reading order. */
  parts: { id:string; lead:string; quote:string }[];
};

type Line = {
  node: Vertex;
  words: string;
  question: boolean;
  parts: string[];
};

const hidden = /\[(?:正文已隐藏|内容已隐藏|消息已隐藏|已撤回|已删除|已屏蔽)[^\]]*\]/u;
const noise = /^(?:那个|这个|哦哦|没事|确实|我也|太好了|行吧|嗯嗯|好嘞|笑死我了|说得对|不知道啊|知道了|没有|没了|[啊哦嗯噢唔嗷哈嘿嘻呵哎诶好行对呀哇嘛呢吧啦哟呃额草笑唉嗯嘤]+|收到|看看|好的|好吧|可以|谢谢|就是|没错|是的|是吗|原来如此|怎么了|然后呢|什么|笑死|不知道|[6８8]+|ok(?:ay)?|[h哈a]+|233+|\+1)$/iu;
const ask = /[?？]|(?:谁|几点|几时|什么时候|何时|怎么|为什么|多少钱|多少[元块]|在哪|哪儿|哪里|哪天|有没有|要不要|会不会|能不能|是不是|如何|[吗么嘛呢])$/u;
const interrogative = /几点|什么时候|为何|为什么|多少钱|哪天|哪[里儿]|怎样|如何|怎么[办弄用]|能不能|会不会|要不要|有没有|是不是/u;
const revision = /改(?:成|到|为|在|了|期|口)|不对[，,]|更正|说错|延期|取消|推迟|提前到|最终|定在|以.+为准|不去了|来不了|不用等/u;
const update = /确定|最后|还是不行|已经|搞定|解决|恢复|失败|重启|暂定|别去|不用了/u;
const detail = /\d|(?:[零〇两一二三四五六七八九十百千万]+(?:[点块元天时分万千百]|半))|[东南西北]门|[口站]见|集合|出发|改到/u;
const stop = new Set("我们 你们 他们 这个 那个 什么 怎么 为什么 这样 那样 可以 就是 不是 还是 然后 自己 真的 觉得 那么 现在 已经 大家 一个 一下 一起 有点 可能 今天 昨天 明天 刚才 时候 之前 之后 还有 比较 先把 到了 那些 这些 说的 对于 其实 感觉 一直 最近 不行 起来 看看 知道 多少 几点 没有 还有 直接 原来 里面 试试 那就 刚刚 所以 应该 一样 问题 好像 多少 已经 不是 用的 比如 的是 那个 比如 如果 因为 一下子 说的 打开 下周 周五 什么时候 的是 想问".split(" "));

const segmenter = typeof Intl !== "undefined" && typeof Intl.Segmenter === "function"
  ? new Intl.Segmenter("zh-CN", {granularity:"word"}) : undefined;

export function maskedText(text?: string) {
  return typeof text==="string" && hidden.test(text);
}

function clean(text?: string): string {
  if (typeof text!=="string" || maskedText(text)) return "";
  return text
    .replace(/[\u0000-\u001f\u007f\u200b-\u200f\u202a-\u202e\u2066-\u2069]+/gu," ")
    .replace(/\[(?:CQ:[^\]]*|图片[^\]]*|表情包?|语音|视频|动画表情|贴纸|文件|转发消息|合并转发|引用消息[^\]]*)\]/giu," ")
    .replace(/(?:https?:\/\/|www\.)[^\s，。！？]+|(?:^|\s)[@＠]\S+|\b\d{7,}\b/giu," ")
    .replace(/[「」『』]/gu,"")
    .replace(/\s+/gu," ").trim();
}

function short(text:string, limit:number) {
  const chars=Array.from(text);
  return chars.length<=limit ? text : chars.slice(0,limit-1).join("").replace(/[，、：,.\s]+$/u,"")+"…";
}

function trimEnd(text:string) {
  return text.replace(/[\s。！!？?，,、~～…]+$/u,"").trim();
}

function tokens(text:string): string[] {
  const words=segmenter
    ? Array.from(segmenter.segment(text)).filter(x=>x.isWordLike).map(x=>x.segment)
    : text.match(/[\p{L}\p{N}]{2,10}/gu) ?? [];
  return words.filter(w=>w.length>=2 && !stop.has(w) && !/^\d+$/u.test(w));
}

function phrase(text:string) {
  return trimEnd(text)
    .replace(/^(?:(?:大家|各位|麻烦|请问|问一下|有没有人知道|有人知道|想问下|我想问|你们觉得|我觉得|我想|咱们|你们|你|我|先把|那个|这个|最近|刚买的|新买的)[，, ]*)+/u,"")
    .replace(/(?:可以吗|好不好|好了吗|怎么样|一下|试试|看看|[吗呢啊吧嘛呀哦])$/u,"").trim();
}

// Keep phrases intact. A question can name a topic, but never supplies its answer.
function heading(line: Line, frequency: Map<string,number>) {
  const focus=line.words.split(/[，,。？！!?、]/u).map(phrase).filter(Boolean);
  const text=focus.find(c=>interrogative.test(c)) ?? focus[0] ?? "";
  const facets:[RegExp,string][]=[
    [/(?:大概|要|花|买成|买了|买的|卖|值|是)?(?:多少钱|多少[块元]|什么价|什么价格|多贵)/u,"价格"],
    [/(?:是|在|要)?(?:几点钟?|什么时候|何时|几时|哪天)/u,"时间"],
    [/(?:在|到|去)?(?:哪儿|哪里|什么地方)/u,"地点"],
  ];
  if(line.question) for(const [cue,facet] of facets){
    if(!cue.test(text))continue;
    const subject=phrase(text.replace(cue,"")).replace(/[的是]+$/u,"");
    if(subject && subject.length<=7 && !/^(?:明天|今天|周末|晚上|早上)$/u.test(subject))
      return subject.endsWith(facet)?subject:subject+facet;
  }
  const compact=text.replace(/(?:要不要|想不想|会不会|能不能|可不可以|一起|是不是|有没有)/gu,"")
    .replace(/^.*(?:用的是什么|用的哪种|用的哪款)/u,"")
    .replace(/^(?:刚刚|有个|刚才|好像|是不是)/u,"")
    .replace(/(?:到啦|到了|[啊呢吧嘛])$/u,"").trim();
  const metric=compact.match(/^(.{1,7}?)(?:的)?(延迟|速度|温度|价格|带宽|帧率)(?:是|为|有|只|大概|约|\s*\d)/u);
  if(metric)return metric[1]!.replace(/^(?:这轮|这次|刚测的)\s*/u,"").trim()+metric[2]!;
  const invitation=compact.match(/(?:去|出去)([^，,。]{2,7})$/u);
  const topic=compact.match(/^(.{2,9}?)(?:该怎么|怎么|为什么|改到|改成|改为|取消|延迟是|是[0-9])/u);
  const opening=compact.match(/(?:新开了?|新出了?|换了)(?:家|个|台|一[个家台])?(.{2,8})$/u);
  if(opening)return opening[1]!;
  if(topic && topic[1]!.length>2)return topic[1]!.replace(/^(?:群里)?这个/u,"").replace(/的$/u,"");
  if(compact.length>=2 && Array.from(compact).length<=9 && !noise.test(compact))return compact;
  if(invitation)return invitation[1]!.replace(/^吃个/u,"吃");
  const key=line.parts.filter(w=>w.length<=10 && !/^[\d.]+/u.test(w))
    .sort((a,b)=>(frequency.get(b)!-frequency.get(a)!) || b.length-a.length)[0];
  if(key){
    const chunk=compact.slice(compact.indexOf(key)).split(/(?:怎么|为什么|好像|但是|还是|一下|一直|已经|需要|试试|看看|的时候|不能|可以|应该|了|吗|呢)/u)[0]!;
    if(compact.includes(key) && chunk.length>=2 && Array.from(chunk).length<=9)return chunk;
    return key;
  }
  return short(text,10);
}

function excerpt(line: Line) {
  return "「"+short(trimEnd(line.words),24)+"」";
}

function speaker(line: Line) {
  const name=clean(line.node.sender_name);
  return name && !/^\d+$/u.test(name) ? short(name,7) : "群友";
}

function describe(lines: Line[], edges: Relation[]): TopicBrief | undefined {
  if(!lines.length || !lines.some(l=>/\p{L}/u.test(l.words) && trimEnd(l.words).length>1))return;
  const freq=new Map<string,number>();
  for (const line of lines) for (const token of new Set(line.parts))
    freq.set(token,(freq.get(token)??0)+1);
  const direct=new Map<string,string>();
  for(const e of edges) if(e.kind==="reply" || e.kind==="answer") direct.set(e.target,e.source);
  const linked=new Map(edges.filter(e=>["link","plugin","self"].includes(e.kind)).map(e=>[e.target,e.source]));
  const parents=new Set(direct.values());
  const rank=(line:Line,i:number)=>{
    const overlap=line.parts.reduce((v,p)=>v+Number((freq.get(p)??0)>1),0);
    return Math.min(4,overlap)+Math.min(3,line.words.length/6)+Number(i===0)*3+
      Number(line.question)*2+Number(parents.has(line.node.msg_id))*2-
      Number(/^(?:那|所以|真的|什么|会不会|好吧|还是|是不是|对[，,])/u.test(line.words))*3;
  };
  let start=0;
  for(let i=1;i<lines.length;i++){
    if(rank(lines[i]!,i)>rank(lines[start]!,start)) start=i;
  }
  const main=lines[start]!;
  const title=short(heading(main,freq),10);
  if(!title || noise.test(title) || !/[\p{L}\p{N}]/u.test(title))return;
  let other:Line|undefined, best=-Infinity;
  for(const [i,l] of lines.entries()){
    if(i===start) continue;
    const response=direct.get(l.node.msg_id)===main.node.msg_id;
    const correction=i>start && !l.question && revision.test(l.words);
    const score=Number(correction)*10+Number(response)*6+Number(i>start)*3+Number(update.test(l.words))*4+
      Number(linked.get(l.node.msg_id)===main.node.msg_id)*3+
      Number(detail.test(l.words))*2+Number(l.question!==main.question)*1.5+
      Math.min(1.5,l.words.length/8)+i/lines.length;
    if(score>best){best=score;other=l;}
  }
  const [first,last]=other && other.node.order<main.node.order ? [other,main] : [main,other];
  const parts=[{id:first.node.msg_id,lead:speaker(first)+(first.question?"问":"说"),quote:excerpt(first)}];
  if(last){
    const same=first.node.user_id && first.node.user_id===last.node.user_id;
    const reply=direct.get(last.node.msg_id)===first.node.msg_id;
    const verb=last.question?(same?"又问":"问"):revision.test(last.words)?"随后说":same?"补充说":reply?"回复":"提到";
    parts.push({id:last.node.msg_id,lead:(same?"":speaker(last))+verb,quote:excerpt(last)});
  }
  return {title,parts,sentence:parts.map(p=>p.lead+p.quote).join("，")+"。"};
}

/** Only summarize text available in the selected local view. Never join via names or quotes. */
export function topicBriefs(
  nodes: readonly Vertex[], edges: Relation[], scope: string, mode:"live"|"replay",
): Map<string,TopicBrief> {
  const out=new Map<string,TopicBrief>();
  if(!groupScope(scope))return out;
  const groups=new Map<string,Map<string,Line>>();
  for(const n of nodes){
    if(!n.discussion)continue;
    const s=n.snap;
    const matched=s && s.umo===scope && s.msg_id===n.msg_id && n.user_id && s.user_id===n.user_id;
    const raw=mode==="live" ? n.text : matched && typeof s.trigger_text==="string" ? s.trigger_text.slice(0,120) : undefined;
    const text=clean(typeof raw==="string"?raw.slice(0,240):undefined);
    if(!text)continue;
    const clauses=text.split(/(?<=[。！？!?])\s*/u);
    const useful=clauses.filter(c=>trimEnd(c).length>1 && !noise.test(trimEnd(c)));
    const words=useful.find(c=>revision.test(c)) ?? useful.find(c=>ask.test(c)) ?? useful[0] ?? clauses[0] ?? "";
    const key=trimEnd(words).toLowerCase();
    if(!/[\p{L}\p{N}]/u.test(key) || noise.test(key))continue;
    if(!groups.has(n.discussion))groups.set(n.discussion,new Map());
    const group=groups.get(n.discussion)!;
    if(!group.has(key))group.set(key,{node:n,words,question:ask.test(words)||interrogative.test(words),parts:tokens(words)});
  }
  for(const [id,group] of groups){
    const brief=describe([...group.values()],edges);
    if(brief)out.set(id,brief);
  }
  return out;
}

