/**
 * Types and pure helpers for Reproducible Decision Snapshot Replay & Silence/Reply Labeling.
 * Framework-agnostic so both Vue views and Node unit tests share the exact same contract logic.
 */

export type DecisionLabelValue =
  | ""
  | "should_have_replied"
  | "wrong_target"
  | "should_not_reply"
  | "good_reply"
  | "good_silence";

export interface DecisionLabelSpec {
  value: Exclude<DecisionLabelValue, "">;
  label: string;
  tone: "danger" | "warn" | "accent" | "info";
  description: string;
}

export const DECISION_LABEL_SPECS: readonly DecisionLabelSpec[] = [
  {
    value: "should_have_replied",
    label: "该接却没接",
    tone: "danger",
    description: "该回合本应参与回复，但决策选择了沉默或自弃",
  },
  {
    value: "wrong_target",
    label: "接错人",
    tone: "danger",
    description: "误判了引用目标或对话对象（如把群友互相引用当成在问机器人）",
  },
  {
    value: "should_not_reply",
    label: "不该插嘴",
    tone: "warn",
    description: "不合时宜地强行介入群聊，破坏了原本对话节奏",
  },
  {
    value: "good_reply",
    label: "接得对",
    tone: "accent",
    description: "准确识别对话对象与时机并自然回复",
  },
  {
    value: "good_silence",
    label: "沉默得对",
    tone: "info",
    description: "恰当保持旁听或自弃，未打扰群聊",
  },
] as const;

export const DECISION_LABEL_MAP: Record<string, DecisionLabelSpec> = Object.fromEntries(
  DECISION_LABEL_SPECS.map((spec) => [spec.value, spec]),
);

export interface SnapshotHistoryItem {
  topic_id?: string;
  thread_id?: string;
  id?: string;
  msg_id?: string;
  user_id?: string;
  sender_name?: string;
  text?: string;
  is_bot?: boolean;
  reply_to_id?: string;
  timestamp?: number;
}

export interface DecisionSnapshot {
  content_hidden?: boolean;
  graph_review_revision?: number;
  graph_review?: {topic: string; recipient: string; expected_ref: string; revision: number} | null;
  decision_id: number;
  id?: number;
  umo: string;
  msg_id?: string;
  user_id?: string;
  sender_name?: string;
  trigger_text?: string;
  reply_to_id?: string;
  reply_to_sender_id?: string;
  reply_to_sender_name?: string;
  reply_to_text?: string;
  explicit_mention?: boolean;
  explicit_reply_to_bot?: boolean;
  mentioned_ids?: string[];
  history_window?: SnapshotHistoryItem[];
  vibe_mode?: string;
  mpm?: number;
  plugin_decision_blocks?: unknown;
  decision_json?: Record<string, unknown>;
  action: string;
  label?: string;
  label_note?: string;
  labeled_at?: number | null;
  created_at?: number;
}

export interface CounterfactualDraft {
  enableReplyToSender: boolean;
  replyToSenderId: string;
  replyToSenderName: string;
  enableReplyToText: boolean;
  replyToText: string;
  enableExplicitReplyToBot: boolean;
  explicitReplyToBot: boolean;
  enableExplicitMention: boolean;
  explicitMention: boolean;
  enableVibeMode: boolean;
  vibeMode: string;
}

export function createDefaultCounterfactual(snapshot?: DecisionSnapshot | null): CounterfactualDraft {
  return {
    enableReplyToSender: false,
    replyToSenderId: snapshot?.reply_to_sender_id || "",
    replyToSenderName: snapshot?.reply_to_sender_name || "",
    enableReplyToText: false,
    replyToText: snapshot?.reply_to_text || "",
    enableExplicitReplyToBot: false,
    explicitReplyToBot: Boolean(snapshot?.explicit_reply_to_bot),
    enableExplicitMention: false,
    explicitMention: Boolean(snapshot?.explicit_mention),
    enableVibeMode: false,
    vibeMode: snapshot?.vibe_mode || "chill_fade",
  };
}

export function countActiveOverrides(cf: CounterfactualDraft): number {
  let count = 0;
  if (cf.enableReplyToSender) count += 1;
  if (cf.enableReplyToText) count += 1;
  if (cf.enableExplicitReplyToBot) count += 1;
  if (cf.enableExplicitMention) count += 1;
  if (cf.enableVibeMode) count += 1;
  return count;
}

export function formatDecisionAction(action?: string, shouldReply?: boolean): {
  text: string;
  badgeClass: string;
} {
  const act = String(action || "").trim().toLowerCase();
  if (act === "ambient_self_skip" || act === "skip" || act === "[skip]") {
    return { text: "[SKIP] 自弃", badgeClass: "badge-terracotta" };
  }
  if (act === "wait") {
    return { text: "等待补全", badgeClass: "badge-warn" };
  }
  if (act === "reply" || shouldReply === true) {
    return { text: "参与回复", badgeClass: "badge-accent" };
  }
  return { text: "保持旁听", badgeClass: "" };
}

export function formatPluginBlocksSummary(raw: unknown): Array<{ key: string; summary: string }> {
  if (!raw) return [];
  if (typeof raw === "string") {
    const trimmed = raw.trim();
    return trimmed ? [{ key: "plugin_context", summary: trimmed }] : [];
  }
  if (Array.isArray(raw)) {
    return raw
      .map((item, idx) => {
        if (typeof item === "string") {
          return { key: `block_${idx + 1}`, summary: item };
        }
        if (item && typeof item === "object") {
          const rec = item as Record<string, unknown>;
          const key = String(rec.plugin_id || rec.source || rec.key || rec.name || `block_${idx + 1}`);
          const text = rec.summary ?? rec.text ?? rec.content ?? rec.value ?? rec;
          return {
            key,
            summary: typeof text === "string" ? text : JSON.stringify(text),
          };
        }
        return { key: `block_${idx + 1}`, summary: String(item) };
      })
      .filter((x) => x.summary.trim().length > 0);
  }
  if (typeof raw === "object") {
    return Object.entries(raw as Record<string, unknown>)
      .map(([k, v]) => ({
        key: k,
        summary: typeof v === "string" ? v : JSON.stringify(v),
      }))
      .filter((x) => x.summary.trim().length > 0 && x.summary !== "{}" && x.summary !== "[]");
  }
  return [];
}

export function buildSnapshotReplayPayload(params: {
  snapshot: DecisionSnapshot;
  counterfactual: CounterfactualDraft;
  sampleReply: string;
  draftConfig?: Record<string, unknown>;
}): Record<string, unknown> {
  const { snapshot, counterfactual, sampleReply, draftConfig } = params;
  const payload: Record<string, unknown> = {
    decision_id: snapshot.decision_id ?? snapshot.id,
    umo: snapshot.umo || undefined,
    sample_reply: sampleReply.trim() || undefined,
  };
  if (draftConfig && Object.keys(draftConfig).length > 0) {
    payload.draft_config = draftConfig;
  }
  if (counterfactual.enableReplyToSender) {
    const id = counterfactual.replyToSenderId.trim();
    const name = counterfactual.replyToSenderName.trim();
    payload.override_reply_to_sender_id = id;
    if (id && name && name !== snapshot.reply_to_sender_name?.trim()) {
      payload.override_reply_to_sender_name = name;
    }
  }
  if (counterfactual.enableReplyToText) {
    payload.override_reply_to_text = counterfactual.replyToText;
  }
  if (counterfactual.enableExplicitReplyToBot) {
    payload.override_explicit_reply_to_bot = Boolean(counterfactual.explicitReplyToBot);
  }
  if (counterfactual.enableExplicitMention) {
    payload.override_explicit_mention = Boolean(counterfactual.explicitMention);
  }
  if (counterfactual.enableVibeMode) {
    payload.override_vibe_mode = counterfactual.vibeMode;
  }
  return payload;
}
