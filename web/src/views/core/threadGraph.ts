import type { DecisionSnapshot } from "@/composables/decisionSnapshots";

export interface ThreadRuntime {
  enabled?: boolean;
  loaded?: boolean;
  version?: string;
  lookback?: number;
  seconds?: number;
}
export interface Recipient {
  source?: string;
  kind?: string;
  to?: string[];
  confidence?: number;
  evidence?: string[];
}
export type TopicLink = { kind: "fragment" | "answer"; parent: string; via?: string[] };
export interface GraphNode {
  msg_id: string;
  user_id?: string;
  sender_name?: string;
  text?: string;
  timestamp?: number;
  topic_id?: string;
  reply_to_id?: string;
  is_bot?: boolean;
  recipient?: Recipient;
  topic_link?: TopicLink;
}
export interface GraphPayload {
  umo?: string;
  nodes?: GraphNode[];
  edges?: Array<{ source: string; target: string; kind: string }>;
  topics?: Array<{ topic_id: string; state?: Record<string, unknown> }>;
}

export const outcomes = {
  link: ["接回原句", "补充了接话对象和对应的上文。"],
  actor: ["识别到人", "只确定接话对象，未定位具体原句。"],
  self: ["本人接续", "发言人在接着自己之前的话说。"],
  agree: ["判断一致", "与原有受话人判断一致。"],
  disagree: ["保留原判", "两种判断不同，沿用原来的接话对象。"],
  abstain: ["证据不足", "没有足够依据补充接话关系。"],
  outside: ["候选范围外", "没有采纳候选范围外的对象。"],
  protected: ["原判断优先", "保留原有的指向和对话边界。"],
  stale: ["上下文已变", "前文发生变化，本次结果已丢弃。"],
  busy: ["推断繁忙", "沿用原有判断。"],
  timeout: ["推断超时", "沿用原有判断。"],
  error: ["推断异常", "本次推断未生效。"],
  peer: ["补充对象", "图谱记录了接话对象，当前没有对应的原句证据。"],
  unknown: ["结果未识别", "仅展示已有记录。"],
} as const;
export type Status = keyof typeof outcomes;
export type Kind = "reply" | "mention" | "inferred_reply" | "link" | "self" | "hint" | "answer" | "plugin" | "weak";
export interface Info {
  status: Status;
  adopted: boolean;
  ms?: number;
  version?: string;
  parent?: string;
  hint?: string;
}
export type Vertex = GraphNode & {
  plugin?: boolean;
  actorOnly?: boolean;
  projected?: boolean;
  joinedByAgreement?: boolean;
  weak?: boolean;
  discussion: string;
  bridge: string[];
  snap?: DecisionSnapshot;
  info?: Info;
  author: string;
  recipients: string[];
  color: number;
  order: number;
  states: string[];
};
export interface Relation { source: string; target: string; kind: Kind }
export type Filter = "plugin" | "actor" | "all" | "model" | "adopted" | "hint";
const topicStates: Record<string, string> = {
  pending_question: "待回答", waiting_feedback: "等反馈", pending_correction: "待纠正",
  shared_joke: "共同玩笑", topic_closed: "已收尾",
};
type Trace = {
  version?: number;
  topic_link?: TopicLink;
  stage?: string;
  hint?: string;
  recipient?: Recipient;
  threadlm?: { version?: string; status?: string; ms?: number; parent?: string };
  state?: Record<string, unknown>;
};
type Route = { ongoing_bot_thread?: boolean; addressee_ids?: string[]; topic_id?: string; addressee_confidence?: number; bot_is_addressee?: boolean };
export function groupScope(umo: string) {
  return /^(?:group|[^:\s]+:group(?:message)?):[^:\s]+(?::[^:\s]+)*$/i.test(umo)
    && !/(?:^|:)(?:friendmessage|private(?:message)?)(?:$|:)/i.test(umo);
}
function traceOf(s?: DecisionSnapshot): Trace {
  const g = s?.decision_json?.graph as Trace | undefined;
  return s && groupScope(s.umo) && g?.version === 1 ? g : {};
}
function routeOf(s?: DecisionSnapshot) {
  return (s?.decision_json?.routing ?? {}) as Route;
}
function ids(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((id): id is string => typeof id === "string" && !!id) : [];
}
function snapshotRecipient(s?: DecisionSnapshot): Recipient | undefined {
  const g = traceOf(s);
  if (!g.recipient) return;
  const route = routeOf(s);
  return { ...g.recipient, to: ids(route.addressee_ids), confidence: route.addressee_confidence };
}
export function threadInfo(s?: DecisionSnapshot, live?: Recipient): Info | undefined {
  if (s && (!groupScope(s.umo) || s.reply_to_id || s.explicit_mention || s.explicit_reply_to_bot || s.mentioned_ids?.length)) return;
  const g = traceOf(s);
  const raw = g.threadlm;
  const recipient = live ?? snapshotRecipient(s);
  const peer = recipient?.source === "threadlm" && recipient.kind === "single" && ids(recipient.to).length === 1;
  const self = recipient?.source === "threadlm_self" && recipient.kind === "self" && !ids(recipient.to).length;
  if (!raw || typeof raw !== "object") {
    if (peer || self) return { status: self ? "self" : "peer", adopted: true };
    return;
  }
  const status = (typeof raw.status === "string" && Object.prototype.hasOwnProperty.call(outcomes, raw.status)
    ? raw.status : "unknown") as Status;
  const route = routeOf(s);
  const activeTargets = ids(live?.to), recordedTargets = ids(route.addressee_ids);
  const sameTarget = !route.bot_is_addressee && (!live || (live.source === g.recipient?.source &&
    activeTargets.length === recordedTargets.length && activeTargets.every((id,i) => id === recordedTargets[i])));
  if (!sameTarget) return;
  const adopted = sameTarget && ((peer && (status === "link" || status === "actor")) || (self && status === "self"));
  const refs = ids(g.recipient?.evidence);
  const parent = adopted && (status === "link" || status === "self") && refs.length === 1 ? refs[0] : undefined;
  const hint = sameTarget && g.stage === "threadlm_hint" && g.hint && typeof raw.parent === "string"
    && (status === "agree" || status === "self" || status === "link") ? raw.parent : undefined;
  return {
    status, adopted, parent, hint,
    ms: typeof raw.ms === "number" && raw.ms >= 0 && Number.isFinite(raw.ms) ? raw.ms : undefined,
    version: typeof raw.version === "string" ? raw.version : undefined,
  };
}
export function summary(info?: Info) {
  return info ? outcomes[info.status][0] : "";
}

function matchable(records: DecisionSnapshot[], scope: string) {
  const grouped = new Map<string, DecisionSnapshot>();
  const collisions = new Set<string>();
  for (const s of records) {
    if (!scope || s.umo !== scope || !s.msg_id) continue;
    const old = grouped.get(s.msg_id);
    if (old && old.decision_id !== s.decision_id) collisions.add(s.msg_id);
    grouped.set(s.msg_id, s);
  }
  for (const id of collisions) grouped.delete(id);
  return grouped;
}
export function snapshotGraph(records: DecisionSnapshot[], scope: string): GraphPayload {
  if (!groupScope(scope)) return {};
  const rows = [...matchable(records, scope).values()].sort((a,b) => a.decision_id - b.decision_id);
  return {
    umo: scope,
    nodes: rows.map((s) => ({
      msg_id: s.msg_id!, user_id: s.user_id, sender_name: s.sender_name,
      timestamp: s.created_at, topic_id: routeOf(s).topic_id, reply_to_id: s.reply_to_id,
      recipient: snapshotRecipient(s), topic_link: traceOf(s).stage === "topic_join" ? traceOf(s).topic_link : undefined,
    })),
  };
}
// Only exact image tokens count. "media" also covers voice, files, and text quoting an image.
const imageToken = /\[(?:图片(?:#\d+|\s+id=[^\s\]]+)?|动画表情|表情包|贴纸|CQ:image(?:,[^\]\r\n]*)?)\]/gi;
function withoutImages(text?: string) {
  if (typeof text!=="string") return;
  const words=text.replace(imageToken," ");
  if (words!==text) return words.trim();
}

export function buildGraph(data: GraphPayload | null, records: DecisionSnapshot[], scope: string) {
  const valid = !!scope && data?.umo === scope;
  const isGroup = groupScope(scope);
  const recent = valid && Array.isArray(data?.nodes) ? data.nodes.slice(-80) : [];
  const index = matchable(records, scope);
  const unique = new Set<string>(), dup = new Set<string>();
  for (const n of recent) {
    if (unique.has(n.msg_id)) dup.add(n.msg_id);
    unique.add(n.msg_id);
  }
  // Match before filtering so an image cannot disambiguate a duplicate ID.
  // Use snapshot text only for classification, never to replace masked or absent live text.
  const excludedImages=new Set<string>();
  const raw: GraphNode[]=[];
  for (const n of recent) {
    if (!n.msg_id || dup.has(n.msg_id)) continue;
    if (!isGroup) { raw.push(n); continue; }
    const words=withoutImages(n.text);
    const hidden=!n.text || /^\[正文已隐藏\s*·\s*\d+字\]$/.test(n.text);
    const row=hidden && !n.is_bot && n.user_id ? index.get(n.msg_id) : undefined;
    if (words==="" || (row && row.user_id===n.user_id && withoutImages(row.trigger_text)==="")) {
      excludedImages.add(n.msg_id);
      continue;
    }
    raw.push(words===undefined ? n : {...n,text:words});
  }
  const counts = new Map<string, number>();
  for (const n of raw) {
    if (n.topic_id) counts.set(n.topic_id,(counts.get(n.topic_id) || 0)+1);
  }
  const palette = new Map<string, number>();
  const vertices: Vertex[] = [];
  const people = new Map<string, string>();
  for (const n of raw) {
    const row = index.get(n.msg_id);
    const snap = !n.is_bot && row && n.user_id && n.user_id === row.user_id ? row : undefined;
    const g = traceOf(snap);
    const recipient = isGroup ? n.recipient : undefined;
    const info = isGroup && !n.is_bot && !n.reply_to_id ? threadInfo(snap, recipient) : undefined;
    const state = data?.topics?.find(t => t.topic_id === n.topic_id)?.state ?? g.state;
    const author = n.sender_name?.trim() || (n.is_bot ? "机器人" : "群友");
    if (n.user_id) people.set(n.user_id, author);
    // A singleton rooted in its own message ID is a fallback, not proof of a distinct topic.
    const rootOnly=n.topic_id===n.msg_id || (n.topic_id && excludedImages.has(n.topic_id));
    const tid = n.topic_id && (!rootOnly || (counts.get(n.topic_id) ?? 0)>1) ? n.topic_id : "";
    const join = isGroup && !n.reply_to_id && !n.is_bot && n.user_id && !snap?.reply_to_id &&
      !snap?.explicit_mention && !snap?.explicit_reply_to_bot && !snap?.mentioned_ids?.length &&
      !routeOf(snap).bot_is_addressee ? n.topic_link : undefined;
    const supported = join && typeof join.parent==="string" && join.parent && join.parent!==n.msg_id &&
      !dup.has(join.parent) && ((join.kind==="fragment" && recipient?.kind==="self" &&
        ["fragment","continuation","threadlm_self"].includes(recipient.source ?? "") && !ids(recipient.to).length) ||
        (join.kind==="answer" && recipient?.kind==="single" && recipient.source==="answer" &&
         ids(recipient.to).length===1 && recipient.to?.[0]!==n.user_id));
    if (tid && !palette.has(tid)) palette.set(tid, palette.size % 6);
    vertices.push({ ...n, recipient, snap, info, author, order: vertices.length, color: palette.get(tid) ?? -1,
      discussion: tid, bridge: [], topic_link: supported && tid ? join : undefined,
      recipients: ids(recipient?.to), states: Object.keys(topicStates).filter(k => state?.[k]).map(k => topicStates[k]!) });
  }
  const byId = new Map(vertices.map(n => [n.msg_id, n]));
  const links = new Map<string, Relation>();
  const recorded = valid && Array.isArray(data?.edges) ? data.edges : [];
  const quoted = new Set(recorded.filter(e=>e.kind==="reply" || e.kind==="mention").map(e=>e.target));
  function connect(source: string | undefined, target: string, kind: Kind) {
    const from = source && byId.get(source), to = byId.get(target);
    if (!from || !to || from.order >= to.order) return;
    if (kind === "link" || kind === "self" || kind === "hint" || kind==="answer") {
      if (!isGroup || from.is_bot || to.is_bot || to.reply_to_id || quoted.has(target) || !from.user_id || !to.user_id) return;
      const expected = kind === "self" || (kind === "hint" && to.info?.status === "self")
        ? to.user_id : to.recipients.length === 1 ? to.recipients[0] : "";
      if (from.user_id !== expected || ((kind === "link" || kind==="answer") && from.user_id === to.user_id)) return;
    }
    const key = from.order + "-" + to.order;
    if (!links.has(key)) links.set(key, { source: from.msg_id, target, kind });
  }
  for (const e of recorded) {
    if (e.kind === "reply") connect(e.source,e.target,"reply");
  }
  for (const n of vertices) connect(n.reply_to_id,n.msg_id,"reply");
  for (const n of vertices) {
    const link=n.topic_link;
    if (!link) continue;
    const parent=byId.get(link.parent);
    if (quoted.has(n.msg_id) || (parent && (parent.is_bot || parent.order>=n.order ||
        !parent.user_id || !n.user_id || parent.topic_id!==n.topic_id ||
        (link.kind==="fragment" ? parent.user_id!==n.user_id : parent.user_id===n.user_id || parent.user_id!==n.recipients[0])))) {
      n.topic_link=undefined;
      continue;
    }
    if (!parent) continue;
    connect(link.parent,n.msg_id,link.kind==="fragment" ? "self" : "answer");
    if (link.kind==="fragment") {
      // Keep intervening stickers in the view, without making the sticker itself a reply.
      n.bridge=ids(link.via).slice(0,2).filter(id=>{
        const bubble=byId.get(id);
        return bubble && bubble.user_id===n.user_id && !bubble.is_bot && !bubble.reply_to_id &&
          !quoted.has(id) && !bubble.discussion && bubble.order>parent.order && bubble.order<n.order;
      });
    }
  }
  for (const n of vertices) {
    if (!n.info || n.topic_link) continue;
    if (n.info.parent) connect(n.info.parent, n.msg_id, n.info.status === "self" ? "self" : "link");
    if (n.info.hint) connect(n.info.hint,n.msg_id,"hint");
  }
  for (const e of recorded) {
    if (e.kind === "mention" || e.kind === "inferred_reply") connect(e.source,e.target,e.kind);
  }
  // Join only the final recipient decision, never a ranking candidate. Live summaries
  // omit evidence, so require the snapshot and the live direction to agree.
  const strong = new Set(["answer","exchange","combined","llm"]);
  const soft = new Set(["pair","direction","adjacency","question","delayed"]);
  // A visible hint and a final recipient decision can describe the same message pair.
  // Keep a single arrow, but evaluate grouping independently of which arrow was drawn first.
  const corroborated = new Set<Relation>();
  const incoming = new Map([...links.values()].map(e=>[e.target,e]));
  const reserved = new Set(recorded.filter(e=>e.kind==="inferred_reply").map(e=>e.target));
  for (const n of vertices) {
    if (!isGroup || n.is_bot || !n.user_id || n.reply_to_id || quoted.has(n.msg_id)) continue;
    const s=n.snap, r=n.recipient, g=traceOf(s), route=routeOf(s);
    if (s?.reply_to_id || s?.explicit_mention || s?.explicit_reply_to_bot || s?.mentioned_ids?.length ||
        route.bot_is_addressee || route.ongoing_bot_thread) continue;
    const prior=incoming.get(n.msg_id);
    n.plugin=prior?.kind==="inferred_reply" || prior?.kind==="answer" ||
      (prior?.kind==="self" && n.topic_link?.kind==="fragment" && !n.info?.adopted);
    const source=r?.source ?? "";
    const dest=n.recipients[0];
    const single=r?.kind==="single" && n.recipients.length===1 && dest && dest!==n.user_id;
    const matches=single && g.recipient?.kind==="single" && g.recipient.source===source &&
      route.addressee_ids?.length===1 && route.addressee_ids[0]===dest;
    if (single && source==="threadlm" && n.info?.status==="actor" && n.info.adopted && !prior) n.actorOnly=true;
    if (!matches || (!strong.has(source) && !soft.has(source)) || n.topic_link || reserved.has(n.msg_id)) continue;
    const refs=g.recipient?.evidence;
    if (!Array.isArray(refs) || !refs.length) {
      if (!prior) n.actorOnly=true;
      continue;
    }
    if (refs.length!==1 || typeof refs[0]!=="string" || (r?.evidence && (r.evidence.length!==1 || r.evidence[0]!==refs[0]))) continue;
    const from=byId.get(refs[0]);
    if (!from || from.is_bot || from.user_id!==dest || from.order>=n.order) continue;
    if (prior) {
      if (prior.kind==="hint" && prior.source===from.msg_id) {
        n.plugin=true;
        n.weak=soft.has(source);
        if (strong.has(source) && n.info?.status==="agree" && g.hint===from.topic_id &&
            (!route.topic_id || route.topic_id===n.topic_id)) {
          corroborated.add(prior);
        }
      }
      continue;
    }
    n.plugin=true;
    n.weak=soft.has(source);
    connect(from.msg_id,n.msg_id,n.weak?"weak":"plugin");
  }

  // A graph-only row assignment cannot affect routing, training or subsequent turns.
  // Keep existing topic roots intact, including roots referenced by later messages.
  const edges=[...links.values()];
  const anchors=new Map(edges
    .filter(e=>["plugin","link","self"].includes(e.kind) || corroborated.has(e))
    .map(e=>[e.target,e]));
  for (const n of vertices) {
    const e=anchors.get(n.msg_id);
    if (!isGroup || !e || n.discussion || n.topic_link || !n.snap || n.info?.status==="disagree") continue;
    const parent=byId.get(e.source)!;
    if (parent.is_bot || n.is_bot || n.snap.explicit_mention || routeOf(n.snap).bot_is_addressee || routeOf(n.snap).ongoing_bot_thread) continue;
    if (parent.states.includes(topicStates.topic_closed!) || n.states.includes(topicStates.topic_closed!)) continue;
    const id=parent.discussion || parent.msg_id;
    if (!parent.discussion && palette.has(id)) continue;
    if (corroborated.has(e)) {
      // Promote only a successful projection. Preserve info.hint for provenance and filters.
      e.kind="plugin";
      n.joinedByAgreement=true;
    }
    if (!palette.has(id)) { palette.set(id,palette.size%6); counts.set(id,0); }
    for (const v of [parent,n]) {
      if (v.discussion) continue;
      v.discussion=id;
      v.color=palette.get(id)!;
      v.projected=true;
      counts.set(id,(counts.get(id)??0)+1);
    }
  }
  // A shared speaker alone never establishes a discussion.
  const topics = Array.from(palette, ([id, color], i) => ({
    id, color, count: counts.get(id)!,
    label: /^[\u3400-\u9fff]{1,5}$/.test(id) ? id : "话题 " + (i + 1),
  }));
  const pending = vertices.filter(n => !n.discussion).length;
  return { vertices, byId, people, topics, pending, edges, excludedImages };
}

export function inFilter(node: Vertex, mode: Filter) {
  if (mode === "plugin") return !!node.plugin;
  if (mode === "actor") return !!node.actorOnly;
  if (mode === "adopted") return !!node.info?.adopted;
  if (mode === "model") return !!node.info;
  if (mode === "hint") return !!node.info?.hint || !!node.weak;
  return true;
}

// Empty string selects all messages. Null is the unassigned row, outside the topic ID space.
export function inTopic(n: Vertex, topic: string | null) {
  return topic === "" || n.discussion === (topic ?? "");
}

// Layout is local to each topic. Interleaved messages never occupy space in another row.
type Slot = {x:number; y:number; radius:number; column:number};
function edgePath(a:Slot, b:Slot, riseLimit:number, width:number) {
  const dx=b.x-a.x;
  const gap=Math.abs(dx);
  const dir=dx<0 ? -1 : 1;
  if (a.y===b.y) {
    const span=Math.max(1,Math.abs(b.column-a.column));
    const offset=Math.min(gap*.2,a.radius*.72);
    const lift=Math.min(riseLimit, a.radius+Math.min(6,gap*.09)+Math.log2(span)*5);
    const y=a.y-lift;
    return ["M",a.x+dir*offset,a.y-a.radius*.8,
      "C",a.x+dx*.3,y,b.x-dx*.3,y,b.x-dir*offset,b.y-b.radius-1].join(" ");
  }
  // Horizontal tangents keep arrowheads clear of the labels below each node.
  const h=Math.abs(b.y-a.y);
  if (gap>a.radius+b.radius+48) {
    const start=a.x+dir*(a.radius+2);
    const end=b.x-dir*(b.radius+4);
    const reach=dir*Math.min(Math.abs(end-start)*.46,32+h*.55);
    return ["M",start,a.y,"C",start+reach,a.y,end-reach,b.y,end,b.y].join(" ");
  }
  // Nearby columns share a side lane. S reflects the first handle at the midpoint.
  const side=a.x+b.x<=width ? 1 : -1;
  const start=a.x+side*(a.radius+2);
  const end=b.x+side*(b.radius+4);
  const outer=side>0 ? Math.max(start,end) : Math.min(start,end);
  const lane=Math.max(0,Math.min(width,outer+side*Math.min(30,h*.3)));
  const mid=(a.y+b.y)/2;
  const handle=(b.y-a.y)*.29;
  return ["M",start,a.y,"C",lane,a.y,lane,mid-handle,lane,mid,
    "S",lane,b.y,end,b.y].join(" ");
}

export function layoutGraph(model: ReturnType<typeof buildGraph>, mode: Filter, topic: string | null, width: number) {
  const matches = model.vertices.filter(n => inFilter(n,mode) && inTopic(n,topic));
  const focus = new Set(matches.map(n => n.msg_id));
  const keep = new Set(focus);
  for (const e of model.edges) if (focus.has(e.target)) keep.add(e.source);
  for (const n of matches) for (const mid of n.bridge) keep.add(mid);
  const visible = model.vertices.filter(n => keep.has(n.msg_id));
  const members = new Map<string,Vertex[]>();
  for (const n of visible) {
    const list=members.get(n.discussion) ?? [];
    list.push(n);
    members.set(n.discussion,list);
  }
  const w = Math.max(1, Math.floor(width));
  const tall = members.size <= 4;
  const compact = members.size > 7;
  const rowHeight = compact ? 55 : tall ? 90 : 75;
  const center = compact ? 25 : tall ? 38 : 29;
  const margin = Math.min(40,w*.22);
  // Share a chronological axis. Separate neighbors only where a topic gets crowded.
  const rank=new Map(visible.map((n,i)=>[n.msg_id,i]));
  const extent=w-2*margin;
  const rows = [...model.topics,{id:"",color:-1,label:"未归属",count:model.pending}]
    .filter(t => members.has(t.id))
    .map((t,index) => {
      const entries=members.get(t.id)!;
      const count=entries.length;
      const spacing=Math.min(72,extent/Math.max(1,count-1));
      const xs:number[]=[];
      for (const [i,n] of entries.entries()) {
        const ideal=margin+extent*rank.get(n.msg_id)!/Math.max(1,visible.length-1);
        const left=i ? xs[i-1]!+spacing : margin;
        const right=w-margin-(count-i-1)*spacing;
        xs.push(Math.min(right,Math.max(left,ideal)));
      }
      const radius=Math.min(compact ? 8 : 10,spacing*.30);
      const top=index*rowHeight;
      const labelEvery=Math.max(1, Math.ceil(68/spacing));
      return {...t,index,count,xs,spacing,top,y:top+center,radius,labelEvery,entries};
    });
  const levels=new Map(rows.map(r=>[r.id,r]));
  // Retain chronological order for "latest", regardless of which row owns it.
  const nodes=visible.map(n=>{
    const row=levels.get(n.discussion)!;
    const column=row.entries.indexOf(n);
    const x=row.xs[column]!;
    return {...n,x,y:row.y,column,level:row.index,top:row.top,count:row.count,label:row.label,
      radius:row.radius, hitWidth:Math.min(68,row.spacing), spacing:row.spacing,
      labelEvery:row.labelEvery,context:!focus.has(n.msg_id)};
  });
  const pos=new Map(nodes.map(n=>[n.msg_id,n]));
  const edges=model.edges.flatMap(e=>{
    const a=pos.get(e.source),b=pos.get(e.target);
    if (!a || !b || b.context) return [];
    return [{...e,path:edgePath(a,b,center-4,w),color:b.color,small:b.spacing<28 || a.spacing<28}];
  });
  return {nodes,edges,rows,width:w,center,rowHeight,height:rows.length*rowHeight,
    viewportHeight:Math.min(rows.length,12)*rowHeight,compact,matches:matches.length};
}

type Layout = ReturnType<typeof layoutGraph>;
type Placed = Layout["nodes"][number];
export function adjacentNode(view: Layout, n: Placed, dx:number, dy:number) {
  const row=view.rows[n.level+dy];
  if (!row) return;
  const index=dy ? row.xs.reduce((best,x,i)=>Math.abs(x-n.x)<Math.abs(row.xs[best]!-n.x)?i:best,0)
    : n.column+dx;
  return row.entries[index]?.msg_id;
}

export function showCaption(n: Placed, selected?: Placed) {
  if (n.labelEvery===1 || selected?.msg_id===n.msg_id) return true;
  if (selected?.level===n.level && Math.abs(n.x-selected.x)<68) return false;
  return (n.count-1-n.column)%n.labelEvery===0;
}
