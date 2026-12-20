import test from "node:test";
import assert from "node:assert/strict";
import { adjacentNode, showCaption, buildGraph, snapshotGraph, layoutGraph, groupScope, threadInfo, summary } from "../src/views/core/threadGraph.ts";
import { handleMockRequest } from "../src/api/mock.ts";

const scope = "qq:group:10086";
function sample() {
  const request = (path:string) => handleMockRequest("GET","/api/dynamics/core/"+path+"?umo="+encodeURIComponent(scope)) as any;
  const data = request("graph"), records = request("decision-snapshots").items;
  const row = (id:number) => records.find((r:any)=>r.msg_id==="demo-"+id);
  return {data,records,row,graph:()=>buildGraph(data,records,scope)};
}

test("ThreadLM graph uses the authoritative group and exact speaker for snapshot joins",()=>{
  const {data,records,graph,row}=sample();
  assert(groupScope("bot:GroupMessage:group-a"));
  assert(groupScope("group:g"));
  for (const scope of ["", "a:FriendMessage:b", "a:GroupMessage:x:private", "a:PrivateMessage:b"]) {
    assert(!groupScope(scope));
    assert.equal(snapshotGraph(records,scope).nodes,undefined);
    const m=buildGraph({...data,umo:scope},records,scope);
    assert(!m.vertices.some(n=>n.info));
    assert(!m.edges.some(e=>["link","hint","self"].includes(e.kind)));
  }
  assert.equal(buildGraph({...data,umo:"other:group:g"},records,scope).vertices.length,0);
  row(2).umo="qq:group:elsewhere"; row(5).user_id="mismatch";
  for (const i of [2,5]) assert.equal(graph().byId.get("demo-"+i)?.snap,undefined);
  assert(!graph().edges.some(e=>e.target==="demo-2" || e.target==="demo-5"));
  assert.equal(graph().byId.get("demo-2")?.info?.status,"peer");
});

test("ThreadLM adds traceable edges but actor-only and weak topic clues stay separate",()=>{
  const {graph,row}=sample();
  const m=graph();
  assert.deepEqual(m.edges.map(e=>e.kind).sort(),["hint","inferred_reply","link","link","reply","self"]);
  assert.equal(m.vertices.filter(n=>n.info?.adopted).length,4);
  assert.equal(m.vertices.filter(n=>n.info).length,7);
  assert.equal(m.byId.get("demo-7")?.info?.status,"actor");
  assert(!m.edges.some(e=>e.target==="demo-7"));
  assert(m.edges.some(e=>e.kind==="hint"&&e.source==="demo-0"&&e.target==="demo-9"));
  assert.equal(threadInfo(row(9))?.adopted,false);
  assert.equal(summary(threadInfo(row(9))),"判断一致");
  assert.equal(threadInfo(row(5))?.parent,"demo-2");
  assert.equal(threadInfo(row(2))?.ms,5);
  assert.equal(threadInfo(row(3)),undefined);
});

test("ThreadLM never fabricates a line to a missing, ambiguous, future, redirected or bot node",()=>{
  const {data,graph,records,row}=sample();
  const link=()=>graph().edges.find(e=>e.kind==="link" && e.target==="demo-2");
  assert(link());
  const trace=row(2).decision_json.graph;
  for (const evidence of [[],["old"],["demo-1"],["demo-0","demo-1"],["demo-3"],["demo-2"]]) {
    trace.recipient.evidence=evidence;
    assert(!link());
  }
  trace.recipient.evidence=["demo-0"];
  data.nodes[0].is_bot=true; assert(!link()); data.nodes[0].is_bot=false;
  data.nodes[2].recipient.to=["redirected"];assert(!link());data.nodes[2].recipient.to=["小林"];
  row(2).decision_json.routing.bot_is_addressee=true;assert(!link());row(2).decision_json.routing.bot_is_addressee=false;
  records.push({...row(2),decision_id:10001});assert(!link());records.pop();
  data.nodes.push({...data.nodes[0]});assert(!link());data.nodes.pop();
  data.edges.push({source:"demo-1",target:"demo-2",kind:"reply"});
  assert(!link());
  assert(graph().edges.some(e=>e.target==="demo-2" && e.kind==="reply"));
});

test("ThreadLM preserves explicit quotes and keeps fallback when an unrelated edge exists",()=>{
  const {data,row,graph}=sample();
  data.nodes[2].reply_to_id="demo-0";
  assert.equal(graph().byId.get('demo-2')?.info,undefined);
  assert.deepEqual(graph().edges.filter(e=>e.target==='demo-2'),[{source:"demo-0",target:"demo-2",kind:"reply"}]);
  for (const properties of [{explicit_mention:true},{reply_to_id:"x"},{mentioned_ids:["u"]},{explicit_reply_to_bot:true}]) {
    assert(!threadInfo({...row(2),...properties}));
  }
});

test("ThreadLM can inspect a historical decision without importing text or persisting new data",()=>{
  const {data,records}=sample();
  const original=JSON.stringify({data,records});
  const past=snapshotGraph(records,scope);
  const model=buildGraph(past,records,scope);
  assert(model.edges.some(e=>e.kind==="self"));
  assert(model.edges.some(e=>e.kind==="hint"));
  assert(!past.nodes?.some(n=>n.text));
  assert.equal(model.vertices[model.vertices.length-1]?.msg_id,"demo-11");
  assert.equal(original,JSON.stringify({data,records}));
});

test("Filter retains only proven context and supports dense small-screen layouts",()=>{
  const {data,graph}=sample();
  const view=layoutGraph(graph(),"adopted","",370);
  assert.equal(view.matches,4);
  assert.equal(view.nodes.filter(n=>n.context).length,2);
  assert.equal(layoutGraph(graph(),"hint","",320).nodes.length,2);
  assert.equal(layoutGraph(graph(),"all","出游",768).matches,5);
  assert.equal(layoutGraph(graph(),"all","missing",768).matches,0);
  data.nodes.unshift(...Array.from({length:88},(_,i)=>({msg_id:"n"+i,topic_id:"t"+i})));
  const large=layoutGraph(graph(),"all","",880);
  assert.equal(large.nodes.length,80);
  assert.equal(large.viewportHeight,12*large.rowHeight);
  assert(large.height>large.viewportHeight);
  assert.equal(large.rows.length,71);
  assert.equal(new Set(large.nodes.map(n=>n.y)).size,large.rows.length);
  assert(large.nodes.every((node,i)=>node.x>=40 && node.x<large.width && (!node.column || node.x>large.nodes.slice(0,i).reverse().find(n=>n.level===node.level)!.x)));
  assert(large.edges.every(e=>!e.path.includes("NaN")));
});

test("Safety and load failures are diagnostics, never inferred replies",()=>{
  const {row}=sample();
  for (const status of ["disagree","abstain","protected","timeout","outside","stale","busy","error","toString"]) {
    const snap=structuredClone(row(2));
    snap.decision_json.graph.threadlm={status,parent:"demo-0",ms:0};
    const info=threadInfo(snap);
    assert(info && !info.adopted && !info.parent && !info.hint && info.ms===0);
    assert.equal(info.status,status==="toString"?"unknown":status);
  }
  assert.equal(threadInfo({ ...row(2), decision_json: {} }),undefined);
});
test("Interleaved topics never share a row, including after a palette cycle and selection",()=>{
  const nodes=Array.from({length:28},(_,i)=>({msg_id:"m"+i,topic_id:"t"+(i%14),user_id:"same"}));
  const m=buildGraph({umo:scope,nodes},[],scope);
  for (const width of [120,380,1440]) {
    const v=layoutGraph(m,"all","",width);
    assert.equal(v.rows.length,14);
    assert.equal(new Set(v.nodes.map(n=>n.y)).size,14);
    for(let i=0;i<14;i++) {
      assert.equal(v.nodes[i].y,v.nodes[i+14].y);
      assert.equal(v.rows[i].count,2);
      assert.equal(v.rows[i].id,"t"+i);
    }
    assert(v.nodes.every((n,i)=>n.y>0 && n.y+n.radius<v.height && (i<14 ? n.x>0 && n.x<v.width : n.x>v.nodes[i-14].x)));
    const single=layoutGraph(m,"all","t12",width);
    assert.equal(single.rows[0].label,v.rows[12].label);
    assert.equal(single.rows[0].color,v.rows[12].color);
    assert.equal(single.rows.length,1);
  }
});

function dialogue() {
  return [
    {msg_id:"a",user_id:"u",topic_id:"a",text:"明天几点出发？"},
    {msg_id:"b",user_id:"v",topic_id:"b",text:"准备明早六点去爬山"},
    {msg_id:"s",user_id:"v",topic_id:"s",text:"[图片]"},
    {msg_id:"c",user_id:"v",topic_id:"b",text:"会不会有点早？",
      topic_link:{kind:"fragment",parent:"b",via:["s"]},recipient:{kind:"self",source:"fragment",to:[]}},
    {msg_id:"d",user_id:"w",topic_id:"a",text:"九点半",
      topic_link:{kind:"answer",parent:"a"},recipient:{kind:"single",source:"answer",to:["u"]}},
    {msg_id:"e",user_id:"q",topic_id:"b",reply_to_id:"b"},
    {msg_id:"f",user_id:"u",topic_id:"f"},
    {msg_id:"g",user_id:"v"},
  ] as any[];
}

test("Singleton fallbacks share only a visual row. Stickers never fabricate topic membership",()=>{
  const data={umo:scope,nodes:dialogue()};
  const start=JSON.stringify(data);
  const m=buildGraph(data,[],scope),v=layoutGraph(m,"all","",800);
  assert.deepEqual(m.topics.map(t=>[t.id,t.count]),[["a",2],["b",3]]);
  assert.deepEqual(v.rows.map(t=>t.id),["a","b",""]);
  assert.equal(m.pending,2);
  assert(!m.byId.has("s"));
  assert.deepEqual(v.edges.map(e=>e.kind).sort(),["answer","reply","self"]);
  assert(!v.edges.some(e=>e.source==="s"||e.target==="s"));
  const selected=layoutGraph(m,"all","b",450);
  assert.equal(selected.matches,3);
  assert.deepEqual(selected.nodes.filter(n=>n.context).map(n=>n.msg_id),[]);
  assert.equal(new Set(selected.nodes.filter(n=>!n.context).map(n=>n.y)).size,1);
  assert.equal(selected.rows.length,1);
  const pending=layoutGraph(m,"all",null,450);
  assert.deepEqual(pending.nodes.map(n=>n.msg_id),["f","g"]);
  assert.equal(pending.edges.length,0);
  assert.equal(JSON.stringify(data),start);
});

test("Missing topics, gaps in sampled history and missing originals do not produce made-up arcs",()=>{
  const rows=dialogue().map((n,i)=>({
    ...n,decision_id:i+1,umo:scope,trigger_text:"never display",
    decision_json:{routing:{topic_id:n.topic_id,addressee_ids:n.recipient?.to??[]},
      graph:{version:1,stage:n.topic_link?"topic_join":"rules",recipient:n.recipient,topic_link:n.topic_link}}
  }));
  const review=(items:any[])=>buildGraph(snapshotGraph(items,scope),items,scope);
  const m=review(rows);
  assert.equal(m.topics.length,2);
  assert.deepEqual(m.edges.map(e=>e.kind).sort(),["answer","reply","self"]);
  assert(!m.vertices.some(n=>n.text));
  const short=review(rows.slice(2));
  assert(short.byId.get("c")?.topic_link);
  assert.equal(short.edges.length,0);
  rows[3].decision_json.graph.stage="rules";
  assert(!review(rows).byId.get("c")?.topic_link);
  const only=buildGraph({umo:scope,nodes:[{msg_id:"s",topic_id:"s"},{msg_id:"x"}]},[],scope);
  assert.equal(only.topics.length,0);
  assert.equal(layoutGraph(only,"all","",400).rows.length,1);
  assert.equal(layoutGraph(only,"model","",400).rows.length,0);
});

test("Joins respect speaker identity, direction, explicit mentions, duplicates, and topic evidence",()=>{
  for (const k of ["speaker","topic","parent","duplicate","bot","source","recipient","quote","mention","private","future"]) {
    const nodes=dialogue(),edges:any[]=[];
    if(k==="speaker")nodes[1].user_id="else";
    if(k==="topic")nodes[1].topic_id="else";
    if(k==="parent")nodes[3].topic_link.parent="c";
    if(k==="duplicate")nodes.push({...nodes[1]});
    if(k==="bot")nodes[1].is_bot=true;
    if(k==="source")nodes[3].recipient.source="mention";
    if(k==="recipient")nodes[3].recipient.to=["other"];
    if(k==="quote")nodes[3].reply_to_id="a";
    if(k==="mention")edges.push({source:"a",target:"c",kind:"mention"});
    if(k==="future")nodes.reverse();
    const umo=k==="private"?"qq:FriendMessage:p":scope;
    const m=buildGraph({umo,nodes,edges},[],umo);
    assert(!m.byId.get("c")?.topic_link,k);
    assert(!m.edges.some(e=>e.kind==="self"),k);
  }
  const nodes=dialogue();
  nodes[4].recipient.to=["unrelated"];
  assert(!buildGraph({umo:scope,nodes},[],scope).edges.some(e=>e.kind==="answer"));
});

test("A reference can cross rows without merging them and filtered context remains distinct",()=>{
  const {data,graph}=sample();
  data.nodes[9].topic_id=data.nodes[9].msg_id;
  const m=graph(),v=layoutGraph(m,"hint","",345);
  assert.equal(v.matches,1);
  assert.equal(v.rows.length,2);
  assert.notEqual(v.nodes[0].y,v.nodes[1].y);
  assert.equal(v.nodes[1].discussion,"");
  assert.equal(v.edges[0].kind,"hint");
  const path=v.edges[0].path.split(" ");
  assert.equal(Number(path[2]),v.nodes[0].y);
  assert.equal(Number(path[path.length-1]),v.nodes[1].y);
  assert(!path.includes("NaN"));
  assert.deepEqual(path.filter(token=>isNaN(Number(token))),["M","C"]);
  assert.equal(Number(path[5]),v.nodes[0].y);
  assert.equal(Number(path[7]),v.nodes[1].y);
  assert.equal(v.nodes[0].context,true);
});

test("Only full rows compress, retaining selection and chronological navigation",()=>{
  const nodes=Array.from({length:80},(_,i)=>({msg_id:"m"+i,topic_id:i===0||i===7?"short":"long"}));
  const model=buildGraph({umo:scope,nodes},[],scope);
  for(const width of [120,320,1440]){
    const v=layoutGraph(model,"all","",width);
    assert.equal(v.width,width);
    assert.equal(v.nodes.length,80);
    assert(v.nodes[0].x<=v.nodes[1].x+1e-6);
    assert.equal(v.rows[0].spacing,layoutGraph(model,"all","short",width).rows[0].spacing);
    assert(v.rows[1].spacing<v.rows[0].spacing);
    assert.equal(adjacentNode(v,v.nodes[0],1,0),"m7");
    assert.equal(adjacentNode(v,v.nodes[1],0,-1),"m0");
    const long=v.nodes.filter(n=>n.level===1);
    assert(long.every((n,i)=>n.x>0 && n.x<width && (!i || n.x>long[i-1].x)));
    for(const picked of long){
      const labels=long.filter(n=>showCaption(n,picked));
      assert(labels.includes(picked));
      assert(labels.every((n,i)=>!i || n.x-labels[i-1].x>=68-1e-6));
    }
  }
});

function exchange(source="exchange"){
  const nodes:any[]=[{msg_id:"a",user_id:"u",topic_id:"a"},
    {msg_id:"b",user_id:"v",topic_id:"b",recipient:{source,kind:"single",to:["u"]}}];
  const snap:any={umo:scope,decision_id:1,msg_id:"b",user_id:"v",decision_json:{
    graph:{version:1,recipient:{source,kind:"single",evidence:["a"]}},
    routing:{topic_id:"b",addressee_ids:["u"]}}};
  const records=[{...snap,decision_id:0,msg_id:"a",user_id:"u",decision_json:{routing:{topic_id:"a"}}},snap];
  const edges:any[]=[];
  return {nodes,snap,records,edges,run:()=>buildGraph({umo:scope,nodes,edges},records,scope)};
}
test("Only grounded single-target evidence projects a graph row and leaves decisions intact",()=>{
  for(const source of ["answer","exchange","llm","combined","direction","pair","question","delayed","adjacency"]){
    const {nodes,records,run}=exchange(source);
    const before=JSON.stringify([nodes,records]);
    const weak=!["answer","exchange","llm","combined"].includes(source);
    for(const m of [run(),buildGraph(snapshotGraph(records,scope),records,scope)]){
      assert.deepEqual(m.edges,[{source:"a",target:"b",kind:weak?"weak":"plugin"}]);
      assert.equal(m.pending,weak?2:0);
      assert.equal(m.topics[0]?.count,weak?undefined:2);
      assert.equal(layoutGraph(m,"plugin","",360).matches,1);
      assert.equal(layoutGraph(m,"hint","",360).matches,weak?1:0);
    }
    assert.equal(JSON.stringify([nodes,records]),before);
  }
});
test("Conflicts, explicit recipients and unsafe references cannot create evidence links",()=>{
  for(const key of ["author","target","bot","quote","at","scope","source","multi","future","duplicate","missing","mention","ongoing","unknown"]){
    const {nodes,snap,records,edges,run}=exchange();
    if(key==="author")snap.user_id="other";
    if(key==="target")nodes[0].user_id="other";
    if(key==="bot")nodes[0].is_bot=true;
    if(key==="quote")nodes[1].reply_to_id="a";
    if(key==="at")snap.explicit_mention=true;
    if(key==="scope")snap.umo="else";
    if(key==="source")nodes[1].recipient.source="llm";
    if(key==="multi")snap.decision_json.graph.recipient.evidence=["a","c"];
    if(key==="future")nodes.reverse();
    if(key==="duplicate")records.push({...snap,decision_id:2});
    if(key==="missing")nodes.shift();
    if(key==="mention")edges.push({source:"a",target:"b",kind:"mention"});
    if(key==="ongoing")snap.decision_json.routing.ongoing_bot_thread=true;
    if(key==="unknown")snap.decision_json.graph.recipient.source=nodes[1].recipient.source="insufficient";
    const m=run();
    assert(!m.edges.some(e=>["plugin","weak"].includes(e.kind)),key);
    assert(!m.vertices.some(n=>n.projected),key);
  }
  const {nodes,run}=exchange();
  nodes[1].topic_id="established";
  assert.equal(run().vertices[1].discussion,"established");
  const model=sample().graph();
  assert.equal(layoutGraph(model,"actor","",360).matches,2);
  assert(!model.edges.some(e=>e.target==="demo-7"));
});

test("Interleaved discussions follow time across the canvas with a shared baseline per topic",()=>{
  const model=sample().graph();
  const v=layoutGraph(model,"all","",1240);
  assert(v.nodes.every((n,i)=>!i || n.x>v.nodes[i-1].x));
  assert(v.rows[0].xs[0]<v.rows[1].xs[0]);
  for(const row of v.rows){
    const points=v.nodes.filter(n=>n.level===row.index);
    assert(points.every(n=>n.y===row.y));
    assert.deepEqual(points.map(n=>n.x),row.xs);
    for(const n of points){
      const below=v.rows[row.index+1];
      if(!below)continue;
      const next=v.nodes.find(x=>x.msg_id===adjacentNode(v,n,0,1))!;
      assert.equal(Math.abs(next.x-n.x),Math.min(...below.xs.map(x=>Math.abs(x-n.x))));
    }
  }
});

function hintedExchange(source="exchange") {
  const fixture=exchange(source);
  Object.assign(fixture.snap.decision_json.graph,{
    stage:"threadlm_hint",hint:"a",threadlm:{status:"agree",parent:"a"}
  });
  return fixture;
}

test("A corroborated hint groups the same original once in live and replay views",()=>{
  for(const source of ["answer","exchange","combined","llm"]){
    const {nodes,records,run}=hintedExchange(source);
    const before=JSON.stringify([nodes,records]);
    for(const m of [run(),buildGraph(snapshotGraph(records,scope),records,scope)]){
      assert.deepEqual(m.edges,[{source:"a",target:"b",kind:"plugin"}]);
      assert.equal(m.byId.get("b")?.info?.hint,"a");
      assert.equal(m.byId.get("b")?.info?.adopted,false);
      assert.equal(m.byId.get("b")?.joinedByAgreement,true);
      assert.equal(m.pending,0);
      assert.deepEqual(m.topics.map(t=>[t.id,t.count]),[["a",2]]);
      for(const mode of ["plugin","hint","model"] as const){
        const v=layoutGraph(m,mode,"a",345);
        assert.equal(v.matches,1);
        assert.equal(v.rows.length,1);
        assert.equal(v.nodes.length,2);
        assert(v.nodes[0].context && !v.nodes[1].context);
        assert.equal(v.edges.length,1);
      }
    }
    assert.equal(JSON.stringify([nodes,records]),before);
  }
});

test("ThreadLM agreement alone cannot promote weak, ambiguous or conflicting evidence",()=>{
  for(const source of ["direction","adjacency","pair","question","delayed"]){
    const m=hintedExchange(source).run();
    assert.equal(m.pending,2);
    assert.equal(m.edges[0]?.kind,"hint");
    assert(m.byId.get("b")?.weak);
  }
  for(const key of ["other-parent","recipient","topic","snapshot-topic","duplicate","ambiguous","no-evidence",
      "quote","mention","bot","ongoing","blocked","closed","redirected","reserved","existing","root","already-linked"]){
    const {nodes,records,snap,edges,run}=hintedExchange();
    const {graph,routing}=snap.decision_json;
    if(key==="other-parent"){
      nodes.unshift({msg_id:"x",user_id:"u",topic_id:"a"});
      graph.recipient.evidence=["x"];
    }
    if(key==="recipient")nodes[1].recipient.to=["else"];
    if(key==="topic")graph.hint="different";
    if(key==="snapshot-topic")routing.topic_id="established";
    if(key==="duplicate")records.push({...snap,decision_id:9});
    if(key==="ambiguous")graph.recipient.evidence=["a","x"];
    if(key==="no-evidence")graph.recipient.evidence=[];
    if(key==="quote")nodes[1].reply_to_id="a";
    if(key==="mention")edges.push({source:"a",target:"b",kind:"mention"});
    if(key==="bot")nodes[0].is_bot=true;
    if(key==="ongoing")routing.ongoing_bot_thread=true;
    if(key==="blocked")snap.explicit_mention=true;
    if(key==="closed")graph.state={topic_closed:true};
    if(key==="redirected")nodes[1].recipient.evidence=["else"];
    if(key==="reserved")edges.push({source:"a",target:"b",kind:"inferred_reply"});
    if(key==="existing")routing.topic_id=nodes[1].topic_id="separate";
    if(key==="root")nodes.push({msg_id:"c",user_id:"w",topic_id:"b",reply_to_id:"b"});
    if(key==="already-linked")routing.topic_id=nodes[1].topic_id="a";
    const m=run();
    assert(!m.vertices.some(n=>n.projected || n.joinedByAgreement),key);
    assert(!m.edges.some(e=>e.kind==="plugin"),key);
    if(key==="root")assert.equal(m.byId.get("b")?.discussion,"b");
    if(key==="existing")assert.equal(m.byId.get("b")?.discussion,"separate");
    if(key==="quote")assert.equal(m.edges[0].kind,"reply");
    if(key==="mention")assert.equal(m.edges[0].kind,"mention");
  }
});

test("Multiple answers to the same original attach to its established topic in order",()=>{
  const {nodes,records,snap,run}=hintedExchange();
  nodes[0].topic_id="previous";
  snap.decision_json.graph.hint="previous";
  for(let i=2;i<=5;i++){
    const msg_id="reply-"+i;
    nodes.push({...nodes[1],msg_id,topic_id:msg_id});
    const row=structuredClone(snap);
    row.decision_json.routing.topic_id=msg_id;
    records.push({...row,msg_id,decision_id:i});
  }
  const m=run();
  assert.equal(m.topics.length,1);
  assert.equal(m.topics[0].count,6);
  assert(m.vertices.every(v=>v.discussion==="previous"));
  assert.equal(m.edges.length,5);
  assert(m.edges.every(e=>e.kind==="plugin" && e.source==="a"));
});

test("Image-only group messages disappear before topic counts and links, captions stay",()=>{
  const pictures=["[图片]"," [图片]\n[图片] ","[图片#2]","[图片 id=hidden]","[CQ:image,file=x.jpg]","[动画表情]","[贴纸]","[表情包]"];
  const nodes:any[]=pictures.map((text,i)=>({msg_id:"pic"+i,user_id:"u",text,topic_id:"pic0"}));
  nodes.push({msg_id:"caption",topic_id:"pic0",user_id:"v",text:"[图片] 这是什么？ [图片]",reply_to_id:"pic0"},
    {msg_id:"word",topic_id:"word",user_id:"u",text:"这里有图片吗"},
    {msg_id:"audio",topic_id:"word",user_id:"u",text:"[语音]"},
    {msg_id:"face",topic_id:"word",user_id:"u",text:"[表情]"},
    {msg_id:"doc",topic_id:"word",user_id:"u",text:"[文件]"},
    {msg_id:"literal",topic_id:"word",user_id:"u",text:"[图片说明]"});
  const edges=[{source:"pic0",target:"caption",kind:"reply"},{source:"pic0",target:"word",kind:"inferred_reply"}];
  const before=JSON.stringify(nodes);
  const m=buildGraph({umo:scope,nodes,edges},[],scope);
  assert.equal(m.excludedImages.size,pictures.length);
  assert.equal(m.vertices.length,6);
  assert.equal(m.byId.get("caption")?.text,"这是什么？");
  assert.equal(m.byId.get("caption")?.discussion,"");
  assert.equal(m.byId.get("caption")?.reply_to_id,"pic0");
  assert.deepEqual(m.topics.map(t=>[t.id,t.count]),[["word",5]]);
  assert.equal(m.edges.length,0);
  assert.equal(m.pending,1);
  assert.equal(layoutGraph(m,"all","",300).matches,6);
  assert.equal(JSON.stringify(nodes),before);
  const priv="qq:FriendMessage:v";
  assert.equal(buildGraph({umo:priv,nodes},[],priv).vertices.length,nodes.length);
});

test("Replay and masked graphs classify only the same message and never reveal snapshot text",()=>{
  const rows:any[]=["[图片]","[图片] hidden caption","引用图片的文字","[视频]"].map((trigger_text,i)=>({
    umo:scope,decision_id:i+1,msg_id:"s"+i,user_id:"u",trigger_text,reply_to_text:"[图片]",reply_to_id:i===2?"s0":"",
    decision_json:{graph:{version:1,recipient:{kind:"unknown",source:"media"}},routing:{topic_id:"s"+i}}
  }));
  const snapshots=snapshotGraph(rows,scope);
  const nodes=snapshots.nodes!.map(n=>({...n,text:"[正文已隐藏 · 4字]"}));
  const replay=buildGraph(snapshots,rows,scope),live=buildGraph({umo:scope,nodes},rows,scope);
  assert.deepEqual(replay.vertices.map(n=>n.msg_id),["s1","s2","s3"]);
  assert.deepEqual(live.vertices.map(n=>n.msg_id),["s1","s2","s3"]);
  assert(!replay.vertices.some(n=>n.text));
  assert(live.vertices.every(n=>n.text==="[正文已隐藏 · 4字]"));
  assert.equal(live.edges.length,0);
  for(const records of [[],[{...rows[0],umo:"other"}],[{...rows[0],user_id:"other"}],[...rows,{...rows[0],decision_id:999}]]){
    assert.equal(buildGraph({umo:scope,nodes},records,scope).vertices.length,4);
  }
  nodes[0].text="实时文字";
  assert.equal(buildGraph({umo:scope,nodes},rows,scope).vertices.length,4);
  assert.equal(rows[0].trigger_text,"[图片]");
});

test("Images cannot turn into reply anchors, context bubbles or a duplicate-ID winner",()=>{
  const {nodes,records,run}=hintedExchange();
  nodes[0].text="[图片]";
  const m=run();
  assert.equal(m.edges.length,0);
  assert.equal(m.pending,1);
  assert.equal(layoutGraph(m,"model","",320).nodes.length,1);
  assert(!m.vertices[0].projected);
  assert.equal(buildGraph({umo:scope,nodes:[...nodes,{...nodes[0],text:"重复编号"}]},records,scope).edges.length,0);
  const all=buildGraph({umo:scope,nodes:nodes.map(n=>({...n,text:"[图片]"}))},records,scope);
  assert.equal(all.vertices.length+all.edges.length+all.pending+all.topics.length,0);
  assert(!layoutGraph(all,"all","",330).rows.length);
});


import { topicBriefs } from "../src/views/core/topicBrief.ts";

test("Each local title and sentence uses only its topic, with clickable question and answer sources",()=>{
  const m=buildGraph({umo:scope,nodes:dialogue()},[],scope);
  const before=JSON.stringify(m.vertices);
  const b=topicBriefs(m.vertices,m.edges,scope,"live");
  assert.equal(b.size,2);
  assert(!b.has(""));
  assert.equal(b.get("a")?.title,"明天出发时间");
  assert.deepEqual(b.get("a")?.parts.map(p=>p.id),["a","d"]);
  assert.match(b.get("a")!.sentence,/九点半/);
  assert(!/爬山|明早六点|图片/.test(b.get("a")!.sentence));
  assert(!/九点半/.test(b.get("b")!.sentence));
  for(const [id,v] of b)for(const part of v.parts)assert.equal(m.byId.get(part.id)?.discussion,id);
  assert.equal(JSON.stringify(m.vertices),before);
  assert.equal(topicBriefs(m.vertices,m.edges,"qq:FriendMessage:u","live").size,0);
});

function briefSample(words:string[]){
  const nodes=words.map((text,i)=>({msg_id:"x"+i,user_id:"u"+i,sender_name:"群友"+i,
    topic_id:"t",text,reply_to_id:i===1?"x0":""}));
  const model=buildGraph({umo:scope,nodes},[],scope);
  return topicBriefs(model.vertices,model.edges,scope,"live").get("t");
}

test("Topic briefs prefer a correction over the earlier time and ignore filler or repeats",()=>{
  const b=briefSample(["嗯嗯","周末几点出发？","九点半，地铁口见。","更正，改到十点半了。","哈哈哈","收到"]);
  assert.match(b!.sentence,/十点半/);
  assert.doesNotMatch(b!.sentence,/九点半|哈哈哈|收到|嗯嗯/);
  assert.equal(briefSample(["你显卡买了多少钱？","两千六，二手的","价格挺合适的"])?.title,"显卡价格");
  const c=briefSample(["明天服务器几点重启？","晚上八点","改到九点了"]);
  assert.match(c!.sentence,/改到九点/);
  assert(!c!.sentence.includes("八点"));
  const d=briefSample(["还要继续吗？","还要继续吗？","好嘞"]);
  assert.equal(d!.parts.length,1);
  assert(!/决定|同意|确定|回复/.test(d!.sentence));
});

test("No titles for hidden bodies, image-only rows, pure reactions or private snapshots",()=>{
  for(const words of [["[正文已隐藏 · 7字]","[消息已隐藏]"],["[图片]","[贴纸]"],
      ["哈哈哈","嗯嗯","收到"],["[语音]","[表情]","🌿"],
      ["https://example.org/should-never-be-shown","[CQ:at,qq=12345678]"]]){
    assert.equal(briefSample(words),undefined);
  }
  const mixed=briefSample(["[图片] 周末几点出发？","[图片] 九点半"]);
  assert.match(mixed!.sentence,/九点半/);
  assert.doesNotMatch(mixed!.sentence,/图片/);
  const {data,records}=sample();
  for(const s of records)s.trigger_text="should-not-leak";
  for(const n of data.nodes)n.text="[正文已隐藏 · 2字]";
  const m=buildGraph(data,records,scope);
  assert.equal(topicBriefs(m.vertices,m.edges,scope,"live").size,0);
});

test("Replay only uses matching visible trigger snippets and never quoted bodies or later text",()=>{
  const rows:any[]=["周六什么时候出发？","七点整，西门见。"].map((trigger_text,i)=>({
    umo:scope,decision_id:i+1,msg_id:"s"+i,user_id:"u"+i,trigger_text:trigger_text+" ".repeat(125)+"PRIVATE",
    reply_to_id:i?"s0":"",reply_to_text:"PRIVATE",history_window:[{text:"PRIVATE"}],decision_json:{routing:{topic_id:"group"}}
  }));
  const m=buildGraph(snapshotGraph(rows,scope),rows,scope);
  assert.equal(topicBriefs(m.vertices,m.edges,scope,"live").size,0);
  const b=topicBriefs(m.vertices,m.edges,scope,"replay").get("group")!;
  assert.match(b.sentence,/七点整/);
  assert(!JSON.stringify(b).includes("PRIVATE"));
  assert(!m.vertices.some(n=>n.text));
  assert.equal(topicBriefs(m.vertices,m.edges,"qq:group:other","replay").size,0);
  rows[0].user_id="changed";
  assert.doesNotMatch(topicBriefs(m.vertices,m.edges,scope,"replay").get("group")!.sentence,/周六/);
});

test("Briefs respect topic filters, weak cross-references, long input and the 80-message limit",()=>{
  const nodes=Array.from({length:82},(_,i)=>({msg_id:"m"+i,topic_id:i%2?"odd":"even",user_id:"u",
    text:i<2?"PRIVATE":i%2?"明天晚上订了两份外卖":"地铁站"+("很近".repeat(200))}));
  const m=buildGraph({umo:scope,nodes},[],scope);
  const v=layoutGraph(m,"all","even",320);
  const b=topicBriefs(v.nodes,v.edges,scope,"live");
  assert.equal(b.size,1);
  assert(!b.has("odd"));
  const brief=b.get("even")!;
  assert(Array.from(brief.title).length<=10);
  assert(Array.from(brief.sentence).length<=80);
  assert.doesNotMatch(brief.sentence,/PRIVATE|外卖/);
  assert(!brief.title.includes("\uFFFD"));
});

