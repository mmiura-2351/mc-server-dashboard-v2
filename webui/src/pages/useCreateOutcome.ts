import { useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router";
import { useToast } from "../components/Toast.tsx";
import { t } from "../i18n/index.ts";
import { dashboardPath } from "../routes.ts";
import { serversKey } from "./useCommunityEvents.ts";
import { useMountedRef } from "./useMountedRef.ts";

/**
 * What a form of the create wizard does with the answer to its request
 * (WEBUI_SPEC.md 6.3). A creation can take minutes and the user may have left
 * the form by then: the answer then moves nobody, and shows as a toast.
 */
export function useCreateOutcome(communityId: string) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const mounted = useMountedRef();

  /** Open the server the request made. */
  function openServer(serverId: string) {
    if (mounted.current) {
      navigate(`${dashboardPath(communityId)}/servers/${serverId}`);
    } else {
      queryClient.invalidateQueries({ queryKey: serversKey(communityId) });
    }
  }

  return {
    openServer,
    /** Open the server created as `name`, or say that it was created. */
    openCreated(serverId: string, name: string) {
      if (!mounted.current) {
        showToast(t("serverCreate.created", { name }), "success");
      }
      openServer(serverId);
    },
    /** `setError`, which shows a refusal beside its field. */
    fieldError(setError: (message: string) => void) {
      return (message: string) =>
        mounted.current ? setError(message) : showToast(message, "error");
    },
  };
}
