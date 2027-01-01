import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { useState } from "react";
import { Link } from "react-router";
import { ApiError, api } from "../api/client.ts";
import { attachmentsKeys, groupsKeys } from "../api/communityQueryKeys.ts";
import { apiPath } from "../api/path.ts";
import type { components } from "../api/schema";
import { ActionButton } from "../components/ActionControl.tsx";
import { QueryStatus } from "../components/QueryStatus.tsx";
import { useToast } from "../components/Toast.tsx";
import { formatDateTime } from "../format.ts";
import { type TranslationKey, t } from "../i18n/index.ts";
import type { Can } from "../permissions/useCan.ts";
import { useOnForbidden } from "../permissions/useOnForbidden.ts";
import { classifyQueryResult } from "../queryState.ts";
import { serverKey } from "./serverKey.ts";

type GroupResponse = components["schemas"]["GroupResponse"];
type GameSessionResponse = components["schemas"]["GameSessionResponse"];

const SESSIONS_PAGE_SIZE = 20;

// `kind` is a free-form string on the wire; only op/whitelist have a localized
// label, anything else falls back to its raw value.
function kindLabel(kind: string): string {
  if (kind === "op") {
    return t("players.kind.op");
  }
  if (kind === "whitelist") {
    return t("players.kind.whitelist");
  }
  return kind;
}

// Map an attach/detach error to a specific message; otherwise generic.
function playerErrorMessage(error: unknown): TranslationKey {
  if (!(error instanceof ApiError)) return "players.error.generic";

  switch (error.reason) {
    case "server_unsettled":
      return "players.error.unsettled";
    case "server_not_stopped":
      return "players.error.serverMustBeStopped";
    case "server_busy":
      return "players.error.serverBusy";
    // The API's database is down, not the server's Worker.
    case "database_unavailable":
      return "common.databaseUnavailable";
  }

  switch (error.status) {
    case 503:
      return "players.error.workerUnavailable";
  }

  return "players.error.generic";
}

interface PlayersTabProps {
  communityId: string;
  serverId: string;
  can: Can;
}

// The groups and the sessions each follow their own read permission.
export function ServerPlayersTab({
  communityId,
  serverId,
  can,
}: PlayersTabProps) {
  return (
    <section className="players">
      {can("group:read") ? (
        <GroupsView communityId={communityId} serverId={serverId} can={can} />
      ) : (
        <p className="sub">{t("players.noRead")}</p>
      )}
      {can("session:read") && (
        <SessionsView communityId={communityId} serverId={serverId} />
      )}
    </section>
  );
}

function GroupsView({ communityId, serverId, can }: PlayersTabProps) {
  const { showToast } = useToast();
  const onForbidden = useOnForbidden();
  const queryClient = useQueryClient();

  const canManage = can("group:manage");

  const attached = useQuery({
    queryKey: attachmentsKeys.forServer(communityId, serverId),
    queryFn: ({ signal }) =>
      api.get(
        apiPath("/api/communities/{community_id}/servers/{server_id}/groups", {
          community_id: communityId,
          server_id: serverId,
        }),
        { signal },
      ),
  });

  // The attach picker's groups, read only when attachments can be managed.
  const community = useQuery({
    queryKey: groupsKeys.list(communityId),
    queryFn: ({ signal }) =>
      api.get(
        apiPath("/api/communities/{community_id}/groups", {
          community_id: communityId,
        }),
        { signal },
      ),
    enabled: canManage,
  });

  // Attach/detach changes the relation from both ends, so invalidate the whole
  // attachment prefix: this server's group list here and the group's server
  // list in CommunityGroupsTab. Not returned: the buttons are free at the
  // answer.
  const invalidate = () => {
    void queryClient.invalidateQueries({
      queryKey: attachmentsKeys.all(communityId),
    });
  };
  // This list without the group, and with it when it is attached. In the API's
  // order, so that no row moves when the list is read again.
  const showAttached = (group: GroupResponse, isAttached: boolean) =>
    queryClient.setQueryData<GroupResponse[]>(
      attachmentsKeys.forServer(communityId, serverId),
      (groups) =>
        groups
          ?.filter((g) => g.id !== group.id)
          .concat(isAttached ? group : [])
          .sort((a, b) => (a.id < b.id ? -1 : 1)),
    );
  const onError = (error: unknown) => {
    if (onForbidden(error)) {
      return;
    }
    // Another member may have deleted the group, removed it from the server, or
    // deleted the server. The page's own read tells of the last one; the
    // attachments are read again whatever the answer.
    if (error instanceof ApiError && error.reason === "not_found") {
      showToast(t("communitySettings.groups.attachmentGone"), "error");
      void queryClient.invalidateQueries({
        queryKey: groupsKeys.list(communityId),
      });
      void queryClient.invalidateQueries({
        queryKey: serverKey(communityId, serverId),
      });
      return;
    }
    showToast(t(playerErrorMessage(error)), "error");
  };

  const attach = useMutation({
    mutationFn: (group: GroupResponse) =>
      api.put(
        apiPath(
          "/api/communities/{community_id}/groups/{group_id}/servers/{server_id}",
          {
            community_id: communityId,
            group_id: group.id,
            server_id: serverId,
          },
        ),
      ),
    onSuccess: (_data, group) => {
      showAttached(group, true);
      showToast(t("players.attached"), "success");
    },
    onSettled: invalidate,
    onError,
  });

  const detach = useMutation({
    mutationFn: (group: GroupResponse) =>
      api.delete(
        apiPath(
          "/api/communities/{community_id}/groups/{group_id}/servers/{server_id}",
          {
            community_id: communityId,
            group_id: group.id,
            server_id: serverId,
          },
        ),
      ),
    onSuccess: (_data, group) => {
      showAttached(group, false);
      showToast(t("players.detached"), "success");
    },
    onSettled: invalidate,
    onError,
  });

  const attachedState = classifyQueryResult(attached);

  if (attachedState.kind === "pending") {
    return <QueryStatus>{t("players.loading")}</QueryStatus>;
  }
  // Error only when there is nothing to show: a failed background refetch keeps
  // `data`, so the cached list keeps rendering.
  if (attachedState.kind === "error") {
    return (
      <p className="field-error" role="alert">
        {t("players.loadError")}
      </p>
    );
  }

  const attachedGroups = attachedState.data;
  const attachedIds = new Set(attachedGroups.map((g) => g.id));
  const communityState = classifyQueryResult(community);
  const communityGroups = community.data ?? [];
  const candidates = communityGroups.filter((g) => !attachedIds.has(g.id));
  const busy = attach.isPending || detach.isPending;

  return (
    <>
      <div className="card">
        <h2>{t("players.heading")}</h2>
        {attachedGroups.length === 0 ? (
          <p className="sub">{t("players.empty")}</p>
        ) : (
          <ul className="group-list">
            {attachedGroups.map((group) => (
              <GroupRow
                key={group.id}
                group={group}
                action={
                  canManage ? (
                    <ActionButton
                      type="button"
                      className="btn sm danger"
                      disabled={busy}
                      onClick={() => detach.mutate(group)}
                    >
                      {t("players.detach")}
                    </ActionButton>
                  ) : null
                }
              />
            ))}
          </ul>
        )}
      </div>

      {canManage && (
        <div className="card">
          <h2>{t("players.attachHeading")}</h2>
          {communityState.kind === "pending" ? (
            // Until the community's groups resolve, the empty-state copy below
            // would misreport "no groups".
            <QueryStatus>{t("players.loading")}</QueryStatus>
          ) : communityState.kind === "error" ? (
            <p className="field-error" role="alert">
              {t("players.loadError")}
            </p>
          ) : candidates.length === 0 ? (
            <p className="sub">
              {communityGroups.length === 0
                ? t("players.attachNoGroups")
                : t("players.attachEmpty")}
            </p>
          ) : (
            <ul className="group-list">
              {candidates.map((group) => (
                <GroupRow
                  key={group.id}
                  group={group}
                  action={
                    <ActionButton
                      type="button"
                      className="btn sm"
                      disabled={busy}
                      onClick={() => attach.mutate(group)}
                    >
                      {t("players.attach")}
                    </ActionButton>
                  }
                />
              ))}
            </ul>
          )}
        </div>
      )}

      <p className="field-hint">
        {t("players.manageHint")}{" "}
        <Link to={`/communities/${communityId}/settings#groups`}>
          {t("players.manageLink")}
        </Link>
      </p>
    </>
  );
}

function sessionsKey(communityId: string, serverId: string, offset: number) {
  return ["sessions", communityId, serverId, offset] as const;
}

function sessionsUrl(
  communityId: string,
  serverId: string,
  offset: number,
): "/api/communities/{community_id}/servers/{server_id}/sessions" {
  const base = apiPath(
    "/api/communities/{community_id}/servers/{server_id}/sessions",
    { community_id: communityId, server_id: serverId },
  );
  const params = new URLSearchParams({
    limit: String(SESSIONS_PAGE_SIZE),
    offset: String(offset),
  });
  return `${base}?${params.toString()}` as "/api/communities/{community_id}/servers/{server_id}/sessions";
}

// Source badge for a session row. `source` is a free-form string on the wire
// (`java` / `bedrock` / `unspecified`). Bedrock's tooltip says that a flow
// session has no claimed username or UUID. An `unspecified` row has no recorded
// source, and it and any unexpected value stay neutral.
function sourceCell(source: string): ReactNode {
  if (source === "java") {
    return (
      <span className="badge source java">{t("sessions.source.java")}</span>
    );
  }
  if (source === "bedrock") {
    return (
      <span
        className="badge source bedrock"
        title={t("sessions.source.bedrockHint")}
      >
        {t("sessions.source.bedrock")}
      </span>
    );
  }
  return t("sessions.valueUnknown");
}

function SessionsView({
  communityId,
  serverId,
}: {
  communityId: string;
  serverId: string;
}) {
  const [offset, setOffset] = useState(0);

  const query = useQuery({
    queryKey: sessionsKey(communityId, serverId, offset),
    queryFn: ({ signal }) =>
      api.get(sessionsUrl(communityId, serverId, offset), { signal }),
  });
  const queryState = classifyQueryResult(query);

  const sessions: GameSessionResponse[] = query.data?.sessions ?? [];
  const hasPrev = offset > 0;
  // The answer carries no total, so the page after a full last one is empty.
  const hasNext = sessions.length === SESSIONS_PAGE_SIZE;

  return (
    <div className="card">
      <h2>{t("sessions.heading")}</h2>
      {queryState.kind === "pending" ? (
        <QueryStatus>{t("sessions.loading")}</QueryStatus>
      ) : /* Error only when there is nothing to show: a failed background
           refetch keeps `data`, so the cached list keeps rendering. */
      queryState.kind === "error" ? (
        <p className="field-error" role="alert">
          {t("sessions.loadError")}
        </p>
      ) : sessions.length === 0 ? (
        <p className="sub">
          {t(hasPrev ? "sessions.noMore" : "sessions.empty")}
        </p>
      ) : (
        <div className="sessions-scroll">
          <table className="sessions-table">
            <thead>
              <tr>
                <th>{t("sessions.col.source")}</th>
                <th>{t("sessions.col.hostname")}</th>
                <th>{t("sessions.col.playerIp")}</th>
                <th>{t("sessions.col.username")}</th>
                <th>{t("sessions.col.start")}</th>
                <th>{t("sessions.col.end")}</th>
              </tr>
            </thead>
            <tbody>
              {sessions.map((s) => (
                <tr key={s.id}>
                  <td>{sourceCell(s.source)}</td>
                  <td>{s.hostname ?? t("sessions.valueUnknown")}</td>
                  <td>{s.player_ip ?? t("sessions.valueUnknown")}</td>
                  <td>{s.username ?? t("sessions.valueUnknown")}</td>
                  <td>
                    {s.started_at !== null
                      ? formatDateTime(s.started_at)
                      : t("sessions.valueUnknown")}
                  </td>
                  <td>
                    {s.ended_at !== null
                      ? formatDateTime(s.ended_at)
                      : t("sessions.active")}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {/* Outside the states above, so that no page is a dead end. */}
      {(hasPrev || hasNext) && (
        <div className="pagination">
          <ActionButton
            type="button"
            className="btn sm"
            disabled={!hasPrev || query.isFetching}
            onClick={() => setOffset(Math.max(0, offset - SESSIONS_PAGE_SIZE))}
          >
            {t("sessions.prev")}
          </ActionButton>
          <ActionButton
            type="button"
            className="btn sm"
            disabled={!hasNext || query.isFetching}
            onClick={() => setOffset(offset + SESSIONS_PAGE_SIZE)}
          >
            {t("sessions.next")}
          </ActionButton>
        </div>
      )}
    </div>
  );
}

function GroupRow({
  group,
  action,
}: {
  group: GroupResponse;
  action: ReactNode;
}) {
  const kindClass: Record<string, string> = {
    op: "op",
    whitelist: "whitelist",
  };
  return (
    <li className="group-row">
      <span className="group-name">{group.name}</span>
      <span className={`badge kind ${kindClass[group.kind] ?? ""}`}>
        {kindLabel(group.kind)}
      </span>
      <span className="sub group-members">
        {group.players.length}{" "}
        {t("players.memberCount", { count: group.players.length })}
      </span>
      {action}
    </li>
  );
}
