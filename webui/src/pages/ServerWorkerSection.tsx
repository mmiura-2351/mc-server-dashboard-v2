/**
 * Server detail — the Worker the server is pinned to.
 *
 * A card in the Settings tab, shown only to a platform admin who holds
 * server:update: the pin's routes also need `worker:manage`, which only the
 * platform-admin flag gives, and members do not see the fleet. The select
 * lists Automatic and each Worker of `GET /workers`; a pin that list does not
 * carry still shows, as not connected. Apply sends `PUT …/worker`, with `null`
 * for Automatic, and is held with the reason unless the server is at rest and
 * released, which the API requires.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useId, useState } from "react";
import { ApiError, api } from "../api/client.ts";
import { apiPath } from "../api/path.ts";
import type { components } from "../api/schema";
import { useCurrentUser } from "../auth/useCurrentUser.ts";
import { ActionButton } from "../components/ActionControl.tsx";
import { useToast } from "../components/Toast.tsx";
import { shortId, workerLoad, workerStatusLabel } from "../format.ts";
import { type TranslationKey, t } from "../i18n/index.ts";
import { useOnForbidden } from "../permissions/useOnForbidden.ts";
import { serverSettingsErrorPresentation } from "./serverSettingsErrorPresentation.ts";
import {
  atRestWriteRefusal,
  finalSnapshotRefusal,
  normalizeState,
  serverAssignedKey,
} from "./serverState.ts";

type ServerResponse = components["schemas"]["ServerResponse"];

function pinKey(communityId: string, serverId: string) {
  return ["server-worker", communityId, serverId] as const;
}

export function ServerWorkerSection({
  server,
  communityId,
  canUpdate,
}: {
  server: ServerResponse;
  communityId: string;
  /** Whether a loaded permission set allows `server:update`. */
  canUpdate: boolean;
}) {
  const isAdmin = useCurrentUser().data?.is_platform_admin === true;
  if (!isAdmin || !canUpdate) {
    return null;
  }
  return <WorkerPin server={server} communityId={communityId} />;
}

function WorkerPin({
  server,
  communityId,
}: {
  server: ServerResponse;
  communityId: string;
}) {
  const { showToast } = useToast();
  const onForbidden = useOnForbidden();
  const queryClient = useQueryClient();
  const heldId = useId();
  // The Worker id picked in the select, "" for Automatic, or undefined while
  // the select shows the current pin.
  const [choice, setChoice] = useState<string | undefined>(undefined);

  const path = apiPath(
    "/api/communities/{community_id}/servers/{server_id}/worker",
    { community_id: communityId, server_id: server.id },
  );
  const pinQuery = useQuery({
    queryKey: pinKey(communityId, server.id),
    queryFn: ({ signal }) => api.get(path, { signal }),
  });
  // The admin Workers page's query, so the two share one cache entry.
  const workersQuery = useQuery({
    queryKey: ["workers"],
    queryFn: ({ signal }) => api.get("/api/workers", { signal }),
  });

  const refusal = finalSnapshotRefusal(server.final_snapshot_refusal);
  const writeRefusal = atRestWriteRefusal(
    normalizeState(server.observed_state),
    normalizeState(server.desired_state),
    server.assigned_worker_id !== null,
  );
  const holdReason: TranslationKey | null =
    writeRefusal === null
      ? null
      : writeRefusal === "server_assigned"
        ? serverAssignedKey(refusal)
        : "serverDetail.worker.notAtRest";

  const apply = useMutation({
    mutationFn: (workerId: string | null) =>
      api.put(path, { body: JSON.stringify({ worker_id: workerId }) }),
    onSuccess: (saved) => {
      queryClient.setQueryData(pinKey(communityId, server.id), saved);
      setChoice(undefined);
      showToast(t("serverDetail.worker.saved"), "success");
    },
    onError: (error) => {
      if (onForbidden(error)) {
        return;
      }
      const { key } = serverSettingsErrorPresentation(
        error instanceof ApiError ? error.reason : undefined,
        refusal,
      );
      showToast(t(key), "error");
    },
  });

  // Rendered only once both reads have data: Apply before the pin loads would
  // send a choice made against no pin, and a pin read before the list loads
  // would show as not connected.
  if (pinQuery.isPending || workersQuery.isPending) {
    return null;
  }
  if (pinQuery.data === undefined || workersQuery.data === undefined) {
    return (
      <div className="card form-card">
        <h2>{t("serverDetail.worker.heading")}</h2>
        <p className="field-error">{t("serverDetail.worker.loadError")}</p>
      </div>
    );
  }

  const pin = pinQuery.data.worker_id;
  const workers = workersQuery.data.workers;
  const current = pin ?? "";
  const selected = choice ?? current;
  // The pin, and a choice not applied yet, that /workers does not list: each
  // still shows as an option, so the select shows what Apply sends.
  const unlisted = [...new Set([current, selected])].filter(
    (id) => id !== "" && !workers.some((w) => w.id === id),
  );

  return (
    <div className="card form-card">
      <h2>{t("serverDetail.worker.heading")}</h2>
      <label className="field">
        {t("serverDetail.worker.label")}
        <select
          aria-label={t("serverDetail.worker.label")}
          value={selected}
          onChange={(e) => setChoice(e.target.value)}
        >
          <option value="">{t("serverDetail.worker.automatic")}</option>
          {unlisted.map((id) => (
            <option key={id} value={id}>
              {t("serverDetail.worker.notConnected", { id: shortId(id) })}
            </option>
          ))}
          {workers.map((w) => (
            <option key={w.id} value={w.id}>
              {t("serverDetail.worker.option", {
                id: shortId(w.id),
                status: workerStatusLabel(w.status, t),
                load: workerLoad(w.assigned_count, w.capabilities.max_servers),
              })}
            </option>
          ))}
        </select>
      </label>
      <ul className="field-hint hint-list">
        <li>{t("serverDetail.worker.hintAutomatic")}</li>
        <li>{t("serverDetail.worker.hintPinned")}</li>
        <li>{t("serverDetail.worker.hintAdmins")}</li>
      </ul>
      {holdReason !== null && (
        <p className="field-hint" id={heldId}>
          {t(holdReason)}
        </p>
      )}
      <ActionButton
        type="button"
        className="btn primary"
        disabled={
          selected === current || apply.isPending || holdReason !== null
        }
        aria-describedby={holdReason !== null ? heldId : undefined}
        onClick={() => apply.mutate(selected === "" ? null : selected)}
      >
        {t("serverDetail.worker.apply")}
      </ActionButton>
    </div>
  );
}
