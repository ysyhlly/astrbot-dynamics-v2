import assert from "node:assert/strict";
import test, { type TestContext } from "node:test";
import { flush, panel } from "./test_audit_panel_harness.ts";

const legacy = {
  game_id: "orchard", name: "果园", aliases: ["果树", "Orchard"], appid: 456,
  extra: { revision: 2 },
  sources: [{
    api_url: "https://orchard.example/w/api.php", page_base: "https://orchard.example/wiki/",
    source_id: "orchard:first", label: "资料站", lang: "multi", kind: "mediawiki",
    is_esports: false, extra: ["keep"],
  }],
};
const other = { id: "island", name: "海岛", url: "https://island.example/wiki/" };
const row = { game_id: legacy.game_id, name: legacy.name, custom_index: 0 };

function editor(t: TestContext, props: Record<string, unknown>, json = "[]") {
  const config = { custom_wikis_json: json, default_max_chars: 5000 };
  const p = panel(({ method, path, data }) => {
    assert.equal(path, "/api/dynamics/wiki/config");
    if (method === "POST") {
      if (data.expected_custom_wikis_json !== config.custom_wikis_json) {
        return { ok: false, error: "自定义 Wiki 已被其他人修改" };
      }
      config.custom_wikis_json = data.config.custom_wikis_json;
    }
    return { ok: true, config: { ...config } };
  });
  t.after(p.dispose);
  const component = p.setup("../components/WikiGameEditor", props);
  return { ...p, ...component, config, games: () => JSON.parse(config.custom_wikis_json) };
}

test("添加游戏保留已接入条目，保存别名、AppID 与有序的多个 Wiki 后回读", async t => {
  const json = JSON.stringify([other], null, 2);
  const p = editor(t, { action: "add" }, json);
  await p.mount();
  const draft = p.state.draft.value;
  draft.name = " 星露谷物语 ";
  draft.aliases = "星露谷， Stardew Valley、星露谷, SV";
  draft.steamAppid = "413150";
  draft.sources[0].url = " https://stardew.example/zh/wiki/ ";
  p.state.addSource();
  Object.assign(draft.sources[1], { url: "https://stardew.example/wiki/", label: "英文社区", lang: "en" });
  await Promise.all([p.state.save(), p.state.save()]);
  assert.deepEqual(p.calls.map(call => call.method), ["GET", "POST", "GET"]);
  assert.deepEqual(p.calls[1].data, { config: { custom_wikis_json: p.config.custom_wikis_json }, expected_custom_wikis_json: json });
  const [existing, game] = p.games();
  assert.deepEqual(existing, other);
  assert.ok(game.id && game.id !== other.id);
  assert.deepEqual(game, {
    id: game.id, name: "星露谷物语", aliases: ["星露谷", "Stardew Valley", "SV"], steam_appid: "413150",
    sources: [
      { url: "https://stardew.example/zh/wiki/", lang: "zh" },
      { url: "https://stardew.example/wiki/", label: "英文社区", lang: "en" },
    ],
  });
  assert.deepEqual(p.events, [["saved"]]);
});

test("编辑旧版游戏保留旧键、数值 AppID、API 前缀及游戏和来源的附加字段", async t => {
  const p = editor(t, { action: "edit", row }, JSON.stringify([legacy, other]));
  await p.mount();
  const draft = p.state.draft.value;
  assert.equal(draft.steamAppid, "456");
  assert.equal(draft.sources[0].url, legacy.sources[0].api_url);
  draft.name = "新果园";
  draft.sources[0].label = "新资料站";
  await p.state.save();
  assert.deepEqual(p.games(), [
    { ...legacy, name: "新果园", sources: [{ ...legacy.sources[0], label: "新资料站" }] }, other,
  ]);
  assert.deepEqual(p.events, [["saved"]]);
});

for (const confirmed of [false, true]) {
  test(confirmed ? "确认删除后只移除目标游戏" : "取消删除时关闭编辑器且不写入", async t => {
    const p = editor(t, { action: "delete", row }, JSON.stringify([legacy, other]));
    const mounted = p.mount();
    await flush();
    assert.equal(p.confirmState.open, true);
    assert.equal(p.confirmState.target, legacy.name);
    assert.deepEqual(p.calls.map(call => call.method), ["GET"]);
    p.resolveConfirm(confirmed);
    await mounted;
    assert.deepEqual(p.games(), confirmed ? [other] : [legacy, other]);
    assert.equal(p.calls.filter(call => call.method === "POST").length, Number(confirmed));
    assert.deepEqual(p.events, [[confirmed ? "saved" : "close"]]);
  });
}

test("为预设追加 Wiki 使用原游戏 ID，并保留内置来源", async t => {
  const builtin = { game_id: "terraria", name: "泰拉瑞亚", is_builtin: true };
  const p = editor(t, { action: "extend", row: builtin, builtinsEnabled: true });
  await p.mount();
  p.state.draft.value.sources[0].url = "https://terraria.example/wiki/";
  await p.state.save();
  assert.deepEqual(p.games(), [{
    id: builtin.game_id, name: builtin.name, include_builtin_sources: true,
    sources: [{ url: "https://terraria.example/wiki/", lang: "zh" }],
  }]);
  assert.deepEqual(p.events, [["saved"]]);
});

test("保存时配置冲突不会覆盖他人编辑，也不会误报成功", async t => {
  const json = JSON.stringify([legacy]);
  const p = editor(t, { action: "edit", row }, json);
  await p.mount();
  p.state.draft.value.name = "我的更改";
  p.config.custom_wikis_json = JSON.stringify([legacy, other]);
  await p.state.save();
  assert.equal(p.calls[1].data.expected_custom_wikis_json, json);
  assert.deepEqual(p.games(), [legacy, other]);
  assert.match(p.state.error.value, /其他人修改/);
  assert.equal(p.state.saving.value, false);
  assert.deepEqual(p.events, []);
});

test("损坏的配置或失效的行索引禁止写入", async t => {
  for (const json of ["[{", "{}", "[null]", JSON.stringify([other, legacy])]) {
    const p = editor(t, { action: "edit", row }, json);
    await p.mount();
    assert.equal(p.state.ready.value, false);
    assert.ok(p.state.error.value);
    await p.state.save();
    assert.deepEqual(p.calls.map(call => call.method), ["GET"]);
    assert.deepEqual(p.events, [["close"]]);
    assert.equal(p.config.custom_wikis_json, json);
  }
});

test("仅显示百科配置的文字修复提示", async t => {
  const p = panel(() => ({ items: [], warnings: ["第 2 款游戏的 sources 必须是数组。", {}] }));
  t.after(p.dispose);
  const tab = {
    plugin_id: "game_wiki", tab_id: "game_wiki", api_prefix: "/api/dynamics/wiki",
    schema: { sections: [{ id: "games", type: "table", endpoint: "/api/dynamics/wiki/sources" }] },
  };
  const view = p.setup("../components/SchemaTabRenderer", { tab, isOfficial: true });
  await view.mount();
  await flush();
  assert.deepEqual(view.state.wikiWarnings(), ["第 2 款游戏的 sources 必须是数组。"]);
});
