import assert from "node:assert/strict";
import test from "node:test";
import { describeBackup, describeSlotResults, parseBackup } from "../src/views/core/coreBackup.ts";

const decider = "chat.decider";
const horizon = "world.horizon_source";
const requested = { [decider]: "still-loading" };

test("F03/R12 待注册时只有内置回退能视作已核验", () => {
  for (const active of ["builtin", "previous"]) {
    const report = describeSlotResults(requested, requested, [
      { slot_id: decider, active, mode: "single", candidates: [] } as any,
    ]);
    assert.equal(report.verified, active === "builtin");
    assert.match(report.lines.join(" "), /等待加载/);
    if (active !== "builtin") assert.match(report.lines.join(" "), /待核实/);
  }
});

test("B06/F03 备份中显式 null 或空白的提供方不可静默删除", () => {
  for (const extra of [{ group_profiles: null }, { slot_selections: null },
    { slot_selections: { [horizon]: ["ok", " "] } }, { config: null, group_profiles: {} }]) {
    assert.throws(() => parseBackup(JSON.stringify({ config: { shadow_mode: false }, ...extra })));
  }
  assert.deepEqual(parseBackup('{"group_profiles":{}}'), { group_profiles: {} });
});

test("B06/F03 明示清空群覆盖和保留空策略列表的差异", () => {
  const text = describeBackup({ group_profiles: {}, slot_selections: {} }, []);
  assert.match(text, /清空全部群覆盖/);
  assert.match(text, /槽位.*保持/);
});
