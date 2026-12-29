import { type QueryKey, useQueryClient } from "@tanstack/react-query";
import { ApiError } from "../api/client.ts";
import type { components } from "../api/schema";
import { whileSessionLasts } from "../auth/sessionEnd.ts";
import { useToast } from "../components/Toast.tsx";
import { type TranslationKey, t } from "../i18n/index.ts";

type CommunityResponse = components["schemas"]["CommunityResponse"];

/**
 * Handles a 404 `not_found` on an action in the community settings. The API
 * answers it when another member has removed the item, and alike when the caller
 * is out of the community, so the caller's list of communities is read again
 * first. If the community is still in it, `gone` is toasted and `lists` are
 * read again. If not, that list alone turns the page into "Community not
 * found".
 *
 * Returns whether it handled the error.
 */
export function useOnItemGone(
  communityId: string,
): (error: unknown, gone: TranslationKey, lists: QueryKey[]) => boolean {
  const { showToast } = useToast();
  const queryClient = useQueryClient();
  return (error, gone, lists) => {
    if (!(error instanceof ApiError) || error.reason !== "not_found") {
      return false;
    }
    const answer = async () => {
      const queryKey = ["communities"];
      await whileSessionLasts(
        queryClient.refetchQueries({ queryKey, exact: true }),
      );
      const communities =
        queryClient.getQueryData<CommunityResponse[]>(queryKey);
      if (communities?.some((c) => c.id === communityId) === false) {
        return;
      }
      showToast(t(gone), "error");
      for (const list of lists) {
        void queryClient.invalidateQueries({ queryKey: list });
      }
    };
    void answer();
    return true;
  };
}
