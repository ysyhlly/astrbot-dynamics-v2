import test from "node:test";
import assert from "node:assert/strict";
import { mockModelCenter } from "../src/api/mockModelCenter.ts";
import { choices, copyForm, countLinked, sameForm, selected, type Snapshot, type Preview } from "../src/views/core/modelCenter.ts";

const page = () => mockModelCenter("model-center",{}) as Snapshot;

test("记忆可跟随主模型、后台或独立提供商，原设置不会被修改", () => {
  const info=page(), form=copyForm(info.form);
  const task=info.tasks.find(t=>t.role==="background")!;
  assert(sameForm(info.form,form));
  assert.equal(countLinked(info.tasks,form),4);
  form.background="b";
  assert(!sameForm(info.form,form));
  assert.equal(selected(task,form),"b");
  form.links[task.key]="main";
  assert.equal(selected(task,form),info.form.main);
  form.links[task.key]="fixed:other/catalog";
  assert.equal(selected(task,form),"other/catalog");
  form.links[task.key]="native";
  assert.equal(selected(task,form),task.native);
  assert.equal(countLinked(info.tasks,form),3);
  assert.equal(info.form.links[task.key],"follow");
});

test("识图只允许具备本地视觉能力的提供商，未知结构化能力保留提示空间", () => {
  const info=page();
  assert.deepEqual(choices(info,"vision").map(p=>p.id),["demo-local"]);
  assert.equal(choices(info,"background").length,2);
  info.pools.chat[0]!.structured=false;
  assert.equal(choices(info,"background").length,1);
  assert.equal(choices(info,"main").length,2);
  assert.equal(choices(info,"decision")[0]!.id,"demo-judge");
  assert.equal(choices(info,"embedding")[0]!.id,"demo-embed");
});

test("切换前保留向量、重排和原生抉择，管理页预览只读", () => {
  const info=page(), form=copyForm(info.templates[1]!.form);
  const changes=mockModelCenter("model-center/preview",{form,revision:info.revision}) as Preview;
  assert(changes.changes.length>0);
  assert(!changes.changes.some(t=>t.before!==t.after && ["rerank","embedding","decision"].includes(t.role)));
  assert.deepEqual(page(),info);
  assert.throws(()=>mockModelCenter("model-center/apply",{form,revision:info.revision,confirm:true}));
  assert.deepEqual(page(),info);
});

test("模拟演示里保存方案、切换、撤销和旧版本冲突可重现", () => {
  const info=page(), form=copyForm(info.templates[1]!.form);
  const draft = {form,revision:info.revision,confirm:true,name:"节省"};
  const saved = mockModelCenter("model-center/presets",draft) as Snapshot;
  assert.deepEqual(saved.presets["节省"],form);
  assert(!saved.active);
  assert.throws(()=>mockModelCenter("model-center/presets",draft));
  const switcher=(action:string)=>{
    const data={form,revision:page().revision,action};
    const view=mockModelCenter("model-center/preview",data) as Preview;
    return mockModelCenter("model-center/apply",{...data,confirm:true,ticket:view.ticket}) as Snapshot;
  };
  assert.equal(switcher("switch").form.background,"demo-local");
  assert(!switcher("undo").active);
});
