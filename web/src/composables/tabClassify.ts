import type { PluginCapability, TabSpec } from "@/types/sdk";

/**
 * Determines whether a tab belongs to an official plugin.
 * Prefers the owning plugin's `official` flag from `capabilities.plugins`,
 * falling back to `tab.kind === "official"` when plugin metadata is unavailable.
 */
export function isOfficialPluginTab(
  tab: TabSpec,
  plugins: readonly PluginCapability[],
): boolean {
  const owner = plugins.find((p) => p.plugin_id === tab.plugin_id);
  if (owner) return owner.official === true;
  return tab.kind === "official";
}

export function partitionSidebarTabs(
  tabs: readonly TabSpec[],
  plugins: readonly PluginCapability[],
): { officialTabs: TabSpec[]; extensionTabs: TabSpec[] } {
  const officialTabs: TabSpec[] = [];
  const extensionTabs: TabSpec[] = [];
  for (const tab of tabs) {
    if (isOfficialPluginTab(tab, plugins)) {
      officialTabs.push(tab);
    } else {
      extensionTabs.push(tab);
    }
  }
  return { officialTabs, extensionTabs };
}
