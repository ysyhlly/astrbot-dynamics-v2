import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { createSSRApp } from "vue";
import { parse } from "vue/compiler-sfc";
import { renderToString } from "vue/server-renderer";

const source = readFileSync(new URL("../src/views/memory/MemoryFeedbackPanel.vue", import.meta.url), "utf8");
const { descriptor, errors } = parse(source);
const script = descriptor.scriptSetup!.content;

test("M16: render panel counts independently from the raw feedback inventory", async () => {
  assert.deepEqual(errors, []);
  const template = descriptor.template!.content;
  const start = template.indexOf('<div class="kpi-strip');
  const end = template.indexOf("<FeedbackReview ", start);
  assert.ok(start >= 0 && end > start);
  const app = createSSRApp({
    template: template.slice(start, end),
    setup: () => ({
      DEFAULT_EXPORT_LIMIT: 5000,
      formatRate: () => "0%",
      stats: {
        total: 70, evaluated: 40, eligible_evaluated: 20, timing_miss: 9,
        rl_dpo_ready: 3, rl_kto_ready: 12, rl_sft_ready: 5, rl_decision_ready: 7,
      },
    }),
  });
  app.component("AppIcon", { render: () => null });
  const rendered = (await renderToString(app)).replace(/<[^>]*>/g, " ").replace(/\s+/g, " ");
  for (const label of ["已评估 40 / 共 70", "DPO 3", "KTO 12", "SFT 5", "决策 7"]) {
    assert.ok(rendered.includes(label), label);
  }
});

test("M16: offer the decision export with the same reviewed defaults as the stats API", () => {
  assert.match(script, /value:\s*"decision_timing"/);
  assert.match(script, /DEFAULT_EXPORT_LIMIT\s*=\s*5000/);
  assert.match(script, /limit:\s*DEFAULT_EXPORT_LIMIT/);
  assert.match(script, /reviewedOnly\s*=\s*ref\(true\)/);
  assert.match(script, /reviewed_only:\s*reviewedOnly.value/);
  assert.match(script, /allow_synthetic_rewrite:\s*!reviewedOnly.value/);
});
