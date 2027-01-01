/**
 * A modpack's loader as the user knows it, in the Modpack tab's version list
 * and toasts (WEBUI_SPEC.md 6.3). A pack's index names a loader by its
 * dependency id (`fabric-loader`), Modrinth's version list by its loader id
 * (`fabric`). An id not named here shows as it came.
 */
const LOADER_NAMES: ReadonlyMap<string, string> = new Map([
  ["fabric-loader", "Fabric"],
  ["fabric", "Fabric"],
  ["forge", "Forge"],
  ["neoforge", "NeoForge"],
  ["quilt-loader", "Quilt"],
  ["quilt", "Quilt"],
]);

export function loaderName(id: string): string {
  return LOADER_NAMES.get(id) ?? id;
}
