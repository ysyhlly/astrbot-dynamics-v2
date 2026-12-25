import assert from "node:assert/strict";
import test from "node:test";
import {
  buildSnapshotReplayPayload,
  createDefaultCounterfactual,
  type CounterfactualDraft,
  type DecisionSnapshot,
} from "../src/composables/decisionSnapshots.ts";

const snapshot: DecisionSnapshot = {
  decision_id: 17, umo: "test:GroupMessage:7", action: "ignore",
  reply_to_sender_id: "b", reply_to_sender_name: "乙", reply_to_text: "原文",
  mentioned_ids: ["a"], explicit_reply_to_bot: false, explicit_mention: false,
};
const base = { decision_id: 17, umo: snapshot.umo, sample_reply: "示例" };

function payload(change: Partial<CounterfactualDraft>) {
  return buildSnapshotReplayPayload({
    snapshot, counterfactual: { ...createDefaultCounterfactual(snapshot), ...change }, sampleReply: " 示例 ",
  });
}

test("L10 quote text and bot mention controls each send only their own field", () => {
  for (const replyToText of ["原文", "新原文", ""]) {
    assert.deepEqual(payload({ enableReplyToText: true, replyToText }), { ...base, override_reply_to_text: replyToText });
  }
  for (const explicitMention of [true, false]) {
    assert.deepEqual(payload({ enableExplicitMention: true, explicitMention }), {
      ...base, override_explicit_mention: explicitMention,
    });
  }
  assert.deepEqual(snapshot.mentioned_ids, ["a"]);
});

test("L10 changing or clearing an author cannot carry the old name into a new quote", () => {
  for (const replyToSenderId of ["c", ""]) {
    assert.deepEqual(payload({ enableReplyToSender: true, replyToSenderId }), {
      ...base, override_reply_to_sender_id: replyToSenderId,
    });
  }
  assert.deepEqual(payload({ enableReplyToSender: true, replyToSenderId: "c", replyToSenderName: "丙" }), {
    ...base, override_reply_to_sender_id: "c", override_reply_to_sender_name: "丙",
  });
});

test("L10/L11 parameter-only replay does not synthesize platform overrides", () => {
  const result = buildSnapshotReplayPayload({
    snapshot, counterfactual: createDefaultCounterfactual(snapshot), sampleReply: "示例",
    draftConfig: { decision_provider: "B" },
  });
  assert.deepEqual(result, { ...base, draft_config: { decision_provider: "B" } });
});
