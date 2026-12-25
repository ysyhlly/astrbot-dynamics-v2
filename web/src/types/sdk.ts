/**
 * Exact TypeScript contracts for Dynamics SDK v2 (SDK_API_VERSION = "2.0").
 * Mirrors docs/ARCHITECTURE_V2.md and packages/chat_dynamics/sdk/.
 */

export interface PluginCapability {
  plugin_id: string;
  version: string;
  title: string;
  description: string;
  official: boolean;
  api_prefix: string;
  healthy: boolean;
  slots_provided: string[];
}

export type TabKind = "official" | "schema" | "iframe";

export interface SchemaCardField {
  key: string;
  label: string;
  unit?: string;
}

export interface SchemaTableColumn {
  key: string;
  label: string;
}

export interface SchemaFormField {
  name: string;
  label: string;
  type: "text" | "number" | "boolean" | "select" | "textarea" | "password";
  default?: string | number | boolean;
  placeholder?: string;
  options?: Array<string | { label: string; value: string }>;
  required?: boolean;
  help?: string;
}

export interface SchemaActionButton {
  label: string;
  method?: "POST" | "PUT" | "DELETE" | "GET";
  endpoint: string;
  variant?: "primary" | "default" | "danger";
  payload?: Record<string, unknown>;
  confirm?: string;
}

export interface SchemaCardsSection {
  id: string;
  type: "cards";
  title?: string;
  description?: string;
  endpoint: string;
  fields: SchemaCardField[];
}

export interface SchemaTableSection {
  id: string;
  type: "table";
  title?: string;
  description?: string;
  endpoint: string;
  items_key?: string;
  columns: SchemaTableColumn[];
}

export interface SchemaFormSection {
  id: string;
  type: "form";
  title?: string;
  description?: string;
  endpoint: string;
  submit_method?: "POST" | "PUT" | "PATCH";
  fields: SchemaFormField[];
}

export interface SchemaActionsSection {
  id: string;
  type: "actions";
  title?: string;
  description?: string;
  buttons: SchemaActionButton[];
}

export type SchemaSection =
  | SchemaCardsSection
  | SchemaTableSection
  | SchemaFormSection
  | SchemaActionsSection;

export interface SchemaTabDocument {
  version?: string;
  title?: string;
  description?: string;
  sections: SchemaSection[];
}

export interface TabSpec {
  tab_id: string;
  plugin_id: string;
  title: string;
  kind: TabKind;
  icon: string;
  order: number;
  api_prefix: string;
  schema: SchemaTabDocument | null;
  iframe_url: string;
  static_mounts: Record<string, string>;
}

export interface CapabilitiesPayload {
  sdk_version: string;
  plugins: PluginCapability[];
  tabs: TabSpec[];
  static_mounts: Record<string, string>;
}

export interface SlotCandidateSnapshot {
  provider_id: string;
  plugin_id: string;
  label: string;
  description: string;
  is_builtin: boolean;
  healthy: boolean;
  circuit_open: boolean;
  error_count: number;
  last_error: string;
}

export interface SlotSnapshot {
  slot_id: string;
  title: string;
  description: string;
  owner: string;
  mode: "single" | "multi";
  active: string | string[];
  pending?: string[];
  candidates: SlotCandidateSnapshot[];
}

export interface SlotsPayload {
  sdk_version: string;
  slots: SlotSnapshot[];
}

export interface SlotUpdateResponse {
  sdk_version: string;
  slot: SlotSnapshot;
}
