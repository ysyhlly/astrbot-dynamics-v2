export interface GallerySession {
  group_id?: string;
  is_private?: boolean;
  scope_key?: string;
  umo?: string;
}

const groupUmo = /^([^:]+):(?:group|groupmessage):([^:]+)$/i;

function isGroupTarget(value: string) {
  if (!value || value.length > 128 || /[\s*?,，;/\\\x00-\x1f]/.test(value)) return false;
  if (/^(global|public|private|group|all)$/i.test(value)) return false;
  if (!value.includes(":") || /^group:[^:]+$/i.test(value)) return true;
  const match = groupUmo.exec(value);
  return Boolean(match && !match[2].endsWith("_"));
}

export function galleryScope(form: { scope_mode: string; origin_scope: string }) {
  if (form.scope_mode !== "group") return { scope_mode: form.scope_mode };
  const origin = form.origin_scope.trim();
  if (!isGroupTarget(origin)) throw new Error("群聊限定需要有效的目标群，请选择群聊或填写群号。");
  return { scope_mode: "group", origin_scope: origin };
}

export function galleryGroupOptions(sessions: GallerySession[]): string[] {
  const groups = new Set<string>();
  for (const session of sessions) {
    const id = String(session.group_id || "").trim();
    if (session.is_private || !id || id.includes(":") || !isGroupTarget(id)) continue;
    const key = (session.scope_key || session.umo || id).trim();
    if (!isGroupTarget(key)) continue;
    const match = groupUmo.exec(key);
    if (match) {
      // Some host sessions end in sender_group. Offer only the group and instance.
      if (match[2] === id || match[2].endsWith("_" + id)) {
        const group = match[1] + ":GroupMessage:" + id;
        if (isGroupTarget(group)) groups.add(group);
      }
    } else if (key === id || key === "group:" + id) {
      groups.add(key);
    }
  }
  return [...groups];
}
