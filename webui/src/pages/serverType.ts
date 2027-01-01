import type { TranslationKey } from "../i18n/index.ts";

/**
 * Whether a server type's managed content is mods in `mods/` rather than
 * plugins in `plugins/`, mirroring the backend mapping
 * (servers/domain/plugin.py). The content tab's label, the Files notice and the
 * Plugins tab's nouns and Side column all read it.
 */
export function isModLoader(serverType: string): boolean {
  return (
    serverType === "fabric" ||
    serverType === "forge" ||
    serverType === "neoforge"
  );
}

/** Server types that do not support plugins/mods (no backend support). */
export const PLUGIN_UNSUPPORTED_TYPES = new Set(["vanilla"]);

/** The loader-aware label key for the content tab (Mods vs Plugins). */
export function pluginTabLabelKey(serverType: string): TranslationKey {
  return isModLoader(serverType)
    ? "serverDetail.tab.mods"
    : "serverDetail.tab.plugins";
}
