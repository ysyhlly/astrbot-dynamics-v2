import assert from "node:assert/strict";
import test from "node:test";
import { checkLabel } from "../src/views/visual/characterCheck.ts";

test("任务完成不能代替角色核对，旧网关错误和未知状态可读", () => {
  assert.match(checkLabel(null), /未核对/);
  assert.match(checkLabel({status:"unknown", reason:"check_failed:ValueError"}), /未核对.*授权/);
  assert.match(checkLabel({status:"unknown", message:"角色未核对。Astra 仅支持回复。"}), /未核对.*Astra/);
  assert.match(checkLabel({status:"skipped"}), /未核对/);
  assert.match(checkLabel({status:"unknown", reason:"partial_image_check"}), /未核对完整/);
});

test("只对全部已核对且无冲突的通过结果显示通过", () => {
  const pass = {status:"pass", issues:[], checked_images:2, total_images:2};
  assert.equal(checkLabel(pass), "角色核对通过");
  assert.equal(checkLabel({...pass, status:"mismatch", issues:["发色"]}), "角色外观不一致");
  assert.match(checkLabel({...pass, issues:["发色"]}), /未核对/);
  assert.match(checkLabel({...pass, checked_images:1}), /未核对/);
  assert.match(checkLabel({...pass, checked_images:0, total_images:0}), /未核对/);
});
