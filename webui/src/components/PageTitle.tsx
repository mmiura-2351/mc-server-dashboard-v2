import { t } from "../i18n/index.ts";
import { useActiveCommunity } from "../permissions/ActiveCommunityProvider.tsx";

/**
 * The browser tab's title, `<page>[ · <tab>][ · <community>] — <app>`
 * (WEBUI_SPEC.md Section 5). A part not given is left out, so the shortest
 * title is the app name. React moves the `<title>` into the document's head:
 * render one at a time, as the browser shows only the first.
 */
export function PageTitle({
  page,
  tab,
  community,
}: {
  page?: string;
  tab?: string;
  community?: string;
}) {
  const parts = [page, tab, community].filter((part) => part !== undefined);
  const app = t("app.title");
  return (
    <title>{parts.length === 0 ? app : `${parts.join(" · ")} — ${app}`}</title>
  );
}

/**
 * The title of a page of the community `communityId`, the URL's. The community
 * is named once the caller's list holds it, and never by its id.
 */
export function CommunityPageTitle({
  communityId,
  page,
  tab,
}: {
  communityId: string;
  page?: string;
  tab?: string;
}) {
  const { communities } = useActiveCommunity();
  return (
    <PageTitle
      page={page}
      tab={tab}
      community={communities?.find((c) => c.id === communityId)?.name}
    />
  );
}
