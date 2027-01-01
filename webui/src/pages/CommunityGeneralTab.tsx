import { useMutation, useQueryClient } from "@tanstack/react-query";
import { type RefObject, useId, useState } from "react";
import { useNavigate } from "react-router";
import { ApiError, api } from "../api/client.ts";
import { MAX_NAME_LENGTH, nameFits } from "../api/limits.ts";
import { apiPath } from "../api/path.ts";
import type { components } from "../api/schema";
import { ActionButton } from "../components/ActionControl.tsx";
import { ConfirmDialog } from "../components/ConfirmDialog.tsx";
import { FieldError, fieldErrorProps } from "../components/FieldError.tsx";
import { useToast } from "../components/Toast.tsx";
import { type TranslationKey, t } from "../i18n/index.ts";
import { useActiveCommunity } from "../permissions/ActiveCommunityProvider.tsx";
import type { Permissions } from "../permissions/useCan.ts";
import { useOnForbidden } from "../permissions/useOnForbidden.ts";
import { LANDING_PATH } from "../routes.ts";

type CommunityResponse = components["schemas"]["CommunityResponse"];

function renameErrorMessage(error: unknown): TranslationKey {
  if (error instanceof ApiError) {
    if (error.reason === "name_taken") {
      return "communitySettings.general.nameTaken";
    }
    if (error.reason === "invalid_name") {
      return "communitySettings.general.invalidName";
    }
  }
  return "communitySettings.general.saveError";
}

// General tab (WEBUI_SPEC.md 6.10): rename (gated `community:update`) and
// delete (typed-confirm with the community name, gated `community:delete`).
export function CommunityGeneralTab({
  community,
  permissions,
  pageMounted,
}: {
  community: CommunityResponse;
  permissions: Permissions;
  // Whether this community's settings are still open, on any of their tabs.
  pageMounted: RefObject<boolean>;
}) {
  const { showToast } = useToast();
  const onForbidden = useOnForbidden();
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const { setCommunityId } = useActiveCommunity();

  const [name, setName] = useState(community.name);
  const [confirmOpen, setConfirmOpen] = useState(false);

  // Each control is held, or hidden, until a loaded permission set allows it.
  const canUpdate =
    permissions.status === "loaded" && permissions.can("community:update");
  const canDelete =
    permissions.status === "loaded" && permissions.can("community:delete");
  const nameOk = nameFits(name);
  const nameErrorId = useId();

  const rename = useMutation({
    mutationFn: () =>
      api.patch(
        apiPath("/api/communities/{community_id}", {
          community_id: community.id,
        }),
        { body: JSON.stringify({ name }) },
      ),
    onSuccess: () => {
      showToast(t("communitySettings.general.saved"), "success");
      queryClient.invalidateQueries({ queryKey: ["communities"] });
    },
    onError: (error) => {
      if (onForbidden(error)) {
        return;
      }
      showToast(t(renameErrorMessage(error)), "error");
    },
  });

  const remove = useMutation({
    mutationFn: () =>
      api.delete(
        apiPath("/api/communities/{community_id}", {
          community_id: community.id,
        }),
      ),
    onSuccess: () => {
      showToast(t("communitySettings.general.deleted"), "success");
      // Drop the deleted community from the cached list before leaving for the
      // landing: until the refetch lands, the landing and the active community
      // read that list, and a stale entry sends the caller back to it.
      queryClient.setQueryData<CommunityResponse[]>(["communities"], (list) =>
        list?.filter((c) => c.id !== community.id),
      );
      queryClient.invalidateQueries({ queryKey: ["communities"] });
      if (pageMounted.current) {
        setCommunityId(null);
        // Leave at once: a Back before the landing rendered would keep this
        // page, with the deleted community on it.
        navigate(LANDING_PATH, { flushSync: true });
      }
    },
    onError: (error) => {
      setConfirmOpen(false);
      if (onForbidden(error)) {
        return;
      }
      // The API never deletes a community that still holds servers, so say what
      // to do instead of "try again".
      showToast(
        t(
          error instanceof ApiError && error.reason === "community_has_servers"
            ? "communitySettings.general.deleteHasServers"
            : "communitySettings.general.deleteError",
        ),
        "error",
      );
    },
  });

  return (
    <section className="settings">
      <div className="card form-card">
        <h2>{t("communitySettings.general.heading")}</h2>
        <label className="field">
          {t("communitySettings.general.nameLabel")}
          <input
            type="text"
            aria-label={t("communitySettings.general.nameLabel")}
            aria-required
            {...fieldErrorProps(!nameOk && nameErrorId)}
            value={name}
            disabled={!canUpdate}
            onChange={(e) => setName(e.target.value)}
          />
          {!nameOk && (
            <FieldError id={nameErrorId}>
              {t("common.nameTooLong", { max: MAX_NAME_LENGTH })}
            </FieldError>
          )}
        </label>
        <ActionButton
          type="button"
          className="btn primary"
          disabled={
            !canUpdate ||
            rename.isPending ||
            name.trim().length === 0 ||
            !nameOk
          }
          onClick={() => rename.mutate()}
        >
          {t("communitySettings.general.save")}
        </ActionButton>
      </div>

      {canDelete && (
        <div className="card danger-zone">
          <h2>{t("communitySettings.general.dangerHeading")}</h2>
          <div className="row">
            <div>
              <strong>{t("communitySettings.general.deleteTitle")}</strong>
              <div className="desc">
                {t("communitySettings.general.deleteDesc")}
              </div>
            </div>
            <button
              type="button"
              className="btn danger"
              onClick={() => setConfirmOpen(true)}
            >
              {t("communitySettings.general.deleteButton")}
            </button>
          </div>
        </div>
      )}

      <ConfirmDialog
        open={confirmOpen}
        title={t("communitySettings.general.deleteDialogTitle")}
        body={t("communitySettings.general.deleteDialogBody")}
        confirmPhrase={community.name}
        confirmLabel={t("communitySettings.general.deleteConfirm")}
        promptLabel={t("communitySettings.general.deletePrompt")}
        onConfirm={() => remove.mutate()}
        onClose={() => setConfirmOpen(false)}
      />
    </section>
  );
}
