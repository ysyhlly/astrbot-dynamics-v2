import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { panel, flush } from "./test_audit_panel_harness.ts";

const packages = {
  core: "chat_dynamics", memory: "dynamics_memory", world: "dynamics_world",
  visual: "visual_media", steam: "steam_monitor", game_wiki: "game_wiki",
};

test("常用设置限量展示，全部可用参数可从分类找到，规划项不参与搜索", async () => {
  for (const [id, pkg] of Object.entries(packages)) {
    const schema = JSON.parse(readFileSync(new URL("../../packages/" + pkg + "/config_schema.json", import.meta.url), "utf8"));
    const p = panel(() => ({...schema, config: {}}));
    const {state: s} = p.setup("ConfigConsoleView");
    await s.loadPluginConfig(id);
    s.activePluginId.value = id;
    const shown = () => s.visibleGroups.value.flatMap((g:any) =>
      g.blocks.flatMap((b:any) => b.items.map((i:any) => i.key)));
    assert.ok(shown().length > 0 && shown().length <= 8, id);
    const keys = [];
    for (const g of s.sidebarGroups.value) {
      s.chooseGroup(g.id);
      await flush();
      s.selectedTopic.value = "*";
      keys.push(...shown());
    }
    const all = schema.groups.flatMap((g:any) => g.items);
    assert.deepEqual(keys.sort(), all.filter((i:any)=>!i.planned).map((i:any)=>i.key).sort(), id);
    const planned = all.find((i:any)=>i.planned);
    if (planned) {
      s.searchQuery.value = planned.key;
      assert.ok(!shown().includes(planned.key));
    }
    p.dispose();
  }
});

test("搜索跨模块匹配进阶项，切换模块保留关键词，并可返回常用设置", async () => {
  const p = panel(() => ({config:{},groups:[{id:"learning",title:"学习",items:[
    { key:"feedback_emoji_custom_weights", tier:"advanced", label:"表情权重" },
    { key:"learning_enabled", label:"学习" },
  ]}]}));
  const {state:s} = p.setup("ConfigConsoleView");
  await s.loadPluginConfig("memory");
  s.searchQuery.value = "表情 权重";
  assert.equal(s.modules.value.find((m:any)=>m.id==="memory").hits,1);
  await s.switchPlugin("memory");
  assert.equal(s.visibleGroups.value[0].blocks[0].items[0].key,"feedback_emoji_custom_weights");
  s.clearSearch();
  assert.equal(s.visibleGroups.value[0].blocks[0].items[0].key,"learning_enabled");
  p.dispose();
});

test("旧配置链接与直接打开的模块设置共用一个编辑器", () => {
  for (const id of ["core","memory","world","steam"]) {
    const p = panel();
    const nav = p.load("composables/consoleNavigation");
    const win = {location:{hash:"#dynamics/"+id+"/config"}, history:{replaceState(){}},addEventListener(){}, removeEventListener(){}};
    const stop = nav.startNavigation(win,()=>true,false);
    assert.equal(nav.activeTabId.value,"__config_console__");
    assert.equal(nav.position.value.sub,id);
    stop();
    p.dispose();
  }
});
