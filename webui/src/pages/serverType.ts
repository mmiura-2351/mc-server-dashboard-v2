/**
 * Whether a server type's managed content is mods in `mods/` rather than
 * plugins in `plugins/`, mirroring the backend mapping
 * (servers/domain/plugin.py, #1320). The content tab's label, the Files notice
 * and the Plugins tab's nouns and Side column all read it.
 */
export function isModLoader(serverType: string): boolean {
  return (
    serverType === "fabric" ||
    serverType === "forge" ||
    serverType === "neoforge"
  );
}
