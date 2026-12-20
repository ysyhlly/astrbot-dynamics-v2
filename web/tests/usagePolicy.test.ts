import test from "node:test";
import assert from "node:assert/strict";
import { channels, makeDraft, money, serialize, type Settings } from "../src/views/core/usagePolicy.ts";

const settings: Settings = {
  global: { tokens: 0, cost: 3 },
  per_umo: { tokens: 400, cost: 0 },
  overrides: { "qq:group:1": { tokens: 12, cost: 1 }, "qq:group:2": { tokens: 30, cost: 2 } },
  near_ratio: 0.8, cooldown_seconds: 300,
  prices: [
    { provider_id: "p", model: "m", input: 2, output: 8 },
    { provider_id: "q", model: "m", input: 1, output: 3, cached: 0 },
  ],
};

test("完整往返保留未填与零缓存价格，编辑不污染其他会话或模型", () => {
  const draft = makeDraft(settings);
  assert.deepEqual(serialize(draft), settings);
  draft.overrides[0].tokens = 50;
  draft.prices[0].cached = 0.1;
  const result = serialize(draft);
  assert.equal(result.overrides["qq:group:1"].tokens, 50);
  assert.equal(result.prices[0].cached, 0.1);
  assert.equal(settings.overrides["qq:group:1"].tokens, 12);
  assert.equal(settings.prices[0].cached, undefined);
  assert.deepEqual(result.prices[1], settings.prices[1]);
  assert.deepEqual(result.overrides["qq:group:2"], settings.overrides["qq:group:2"]);
});

test("重复 UMO 和模型组合不能覆盖已有行", () => {
  const draft = makeDraft(settings);
  draft.overrides.push({ ...draft.overrides[0] });
  assert.throws(() => serialize(draft), /UMO/);
  draft.overrides.pop();
  draft.prices[1].provider_id = "p";
  assert.throws(() => serialize(draft), /价目表/);
});

test("预算与单价边界同后端", () => {
  for (const change of [
    { near_ratio: 0 }, { near_ratio: 1 }, { cooldown_seconds: 86401 }, { cooldown_seconds: 0.5 },
    { global: { tokens: 1.2, cost: 0 } }, { per_umo: { tokens: 0, cost: -1 } },
    { prices: [{ ...settings.prices[0], cached: NaN }] }, { prices: [{ ...settings.prices[0], output: Infinity }] },
    { prices: [{ ...settings.prices[0], model: " m" }] },
  ]) assert.throws(() => serialize(makeDraft({ ...settings, ...change })));
});

test("未知、极小金额与零元明确区分", () => {
  assert.equal(money(null), "未知");
  assert.equal(money(0), "¥0");
  assert.equal(money(1e-8), "< ¥0.000001");
});

test("前后台分开汇总，历史未分类不归入前台，缺价不计为零", () => {
  const row = { model: "m", provider_id: "p", locality: "local" as const, call_type: "chat",
    calls: 1, total_tokens: 12, estimated_cost: null, unknown_cost_calls: 1 };
  const result = channels([
    { ...row, background: null }, { ...row, background: false }, { ...row, background: true },
    { ...row, background: true, estimated_cost: 0.2, unknown_cost_calls: 0 },
  ]);
  assert.deepEqual(result.map(r => [r.name, r.total_tokens, r.estimated_cost, r.unknown_cost_calls]),
    [["前台",12,null,1], ["后台",24,0.2,1], ["未分类",12,null,1]]);
});
