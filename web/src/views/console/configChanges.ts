import { isSecretKey, stripConfigMetaKeys, toPlainCloneable, unwrapWorld } from "@/api/urls";

type Values = Record<string, unknown>;
interface EditableState {
  baseline: Values;
  draft: Values;
  defaults: Values;
  modifiedKeys: string[];
  secretSetFlags: Record<string, boolean>;
  secretMaskedMap: Record<string, string>;
}
interface Buffers {
  listBuffers: Record<string, string>;
  jsonBuffers: Record<string, string>;
  jsonErrors: Record<string, string>;
}

export function captureFields(
  plugin: string, state: EditableState, keys: string[], secrets: ReadonlySet<string>, buffers: Buffers,
) {
  const fields = new Set(keys.map(key => key.endsWith("__clear") ? key.slice(0, -7) : key));
  return [...fields].map(key => {
    const bufferKey = `${plugin}:${key}`;
    return {
      key, bufferKey, secret: isSecretKey(key, secrets),
      value: toPlainCloneable(state.draft[key]),
      clear: state.draft[key + "__clear"] === true,
      list: buffers.listBuffers[bufferKey],
      json: buffers.jsonBuffers[bufferKey],
    };
  });
}

export type SubmittedFields = ReturnType<typeof captureFields>;

function sameValue(left: unknown, right: unknown): boolean {
  if (Object.is(left, right)) return true;
  if (Array.isArray(left) || Array.isArray(right)) {
    return Array.isArray(left) && Array.isArray(right) && left.length === right.length &&
      left.every((value, i) => sameValue(value, right[i]));
  }
  if (!left || !right || typeof left !== "object" || typeof right !== "object") return false;
  const a = left as Values, b = right as Values;
  return Object.keys(a).length === Object.keys(b).length && Object.keys(a).every(key =>
    Object.prototype.hasOwnProperty.call(b, key) && sameValue(a[key], b[key]));
}

function responseFields(raw: unknown, secrets: Set<string>) {
  const data = unwrapWorld<{ config?: Values; values?: Values; modified_keys?: string[] }>(raw);
  const config = data.config ?? data.values ?? data;
  if (!config || typeof config !== "object" || Array.isArray(config)) return;
  const stripped = stripConfigMetaKeys(config, secrets);
  return {
    ...stripped,
    modified: Array.isArray(data.modified_keys) ? new Set(data.modified_keys) : undefined,
    has: (key: string) => Object.prototype.hasOwnProperty.call(stripped.config, key)
      || Object.prototype.hasOwnProperty.call(stripped.secretSetFlags, key),
  };
}

// Both the write receipt and the subsequent GET may contain a full schema.
// Only the fields covered by this operation may move the local baseline.
export function reconcileFields(
  state: EditableState, fields: SubmittedFields, buffers: Buffers, read: unknown, receipt?: unknown,
) {
  const secrets = new Set(fields.filter(f => f.secret).map(f => f.key));
  const fresh = responseFields(read, secrets);
  const acknowledged = responseFields(receipt, secrets);
  const missing: SubmittedFields = [];
  const conflicts: string[] = [];
  const modified = new Set(state.modifiedKeys);
  let readFailed = read == null || !fresh;
  for (const field of fields) {
    const { key, bufferKey, secret } = field;
    const unchanged = JSON.stringify(state.draft[key]) === JSON.stringify(field.value)
      && (state.draft[key + "__clear"] === true) === field.clear
      && buffers.listBuffers[bufferKey] === field.list && buffers.jsonBuffers[bufferKey] === field.json;
    const result = fresh?.has(key) ? fresh : acknowledged;
    if (!fresh?.has(key)) readFailed = true;

    // Never retain acknowledged secret input or replay its __clear marker.
    // A newer input belongs to the next edit and must survive the readback.
    if (secret && unchanged) {
      state.draft[key] = "";
      delete state.draft[key + "__clear"];
    }
    if (!result?.has(key)) {
      missing.push(secret ? { ...field, value: "", clear: false } : field);
      continue;
    }
    const value = secret ? "" : result.config[key];
    const conflict = fresh?.has(key) && acknowledged?.has(key) && (secret
      ? fresh.secretSetFlags[key] !== acknowledged.secretSetFlags[key]
      : !sameValue(fresh.config[key], acknowledged.config[key]));
    if (conflict) conflicts.push(key);
    state.baseline[key] = toPlainCloneable(value);
    if (unchanged && !conflict) {
      state.draft[key] = toPlainCloneable(value);
      delete buffers.listBuffers[bufferKey];
      delete buffers.jsonBuffers[bufferKey];
      delete buffers.jsonErrors[bufferKey];
    }
    if (secret) {
      state.secretSetFlags[key] = result.secretSetFlags[key] ?? false;
      if (result.secretMaskedMap[key]) state.secretMaskedMap[key] = result.secretMaskedMap[key];
      else delete state.secretMaskedMap[key];
    }
    const customized = result.modified?.has(key) ?? (secret ? state.secretSetFlags[key]
      : key in state.defaults && JSON.stringify(state.defaults[key]) !== JSON.stringify(value));
    if (customized) modified.add(key);
    else modified.delete(key);
  }
  state.modifiedKeys = [...modified];
  return { missing, readFailed, conflicts };
}
