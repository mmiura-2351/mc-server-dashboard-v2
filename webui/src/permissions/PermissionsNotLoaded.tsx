import { t } from "../i18n/index.ts";
import type { Permissions } from "./useCan.ts";

/**
 * What a page shows in place of what the permission set decides, until the set
 * is loaded (WEBUI_SPEC.md 7.3): the page's own loading line, or a load error
 * with a retry. Never a denial, which only a loaded set can give.
 */
export function PermissionsNotLoaded({
  permissions,
  loading,
}: {
  permissions: Exclude<Permissions, { status: "loaded" }>;
  loading: string;
}) {
  if (permissions.status === "loading") {
    return <p className="sub">{loading}</p>;
  }
  return (
    <p className="field-error" role="alert">
      {t("permissions.loadError")}{" "}
      <button type="button" className="btn" onClick={permissions.retry}>
        {t("shell.communitiesRetry")}
      </button>
    </p>
  );
}
