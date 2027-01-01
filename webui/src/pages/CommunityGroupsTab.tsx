import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { useId, useReducer, useState } from "react";
import { ApiError, api } from "../api/client.ts";
import { attachmentsKeys, groupsKeys } from "../api/communityQueryKeys.ts";
import { MAX_NAME_LENGTH, nameFits } from "../api/limits.ts";
import { apiPath } from "../api/path.ts";
import type { components } from "../api/schema";
import { ActionButton } from "../components/ActionControl.tsx";
import {
  FieldError,
  type FormError,
  fieldErrorProps,
} from "../components/FieldError.tsx";
import { Modal } from "../components/Modal.tsx";
import { SimpleConfirmDialog } from "../components/SimpleConfirmDialog.tsx";
import { useToast } from "../components/Toast.tsx";
import { type TranslationKey, t } from "../i18n/index.ts";
import type { Can } from "../permissions/useCan.ts";
import {
  useOnForbidden,
  useOnForbiddenRead,
} from "../permissions/useOnForbidden.ts";
import { classifyQueryResult, type QueryResultState } from "../queryState.ts";
import { useOnItemGone } from "./useOnItemGone.ts";

type GroupResponse = components["schemas"]["GroupResponse"];
type PlayerResponse = components["schemas"]["PlayerResponse"];
type ServerResponse = components["schemas"]["ServerResponse"];

// `kind` is a free-form string on the wire; only op/whitelist have a localized
// label (matching ServerPlayersTab), anything else falls back to its raw value.
function kindLabel(kind: string): string {
  if (kind === "op") {
    return t("communitySettings.groups.kind.op");
  }
  if (kind === "whitelist") {
    return t("communitySettings.groups.kind.whitelist");
  }
  return kind;
}

const KIND_CLASS: Record<string, string> = {
  op: "op",
  whitelist: "whitelist",
};

// Map a create/rename/add-player/lookup rejection to a specific message;
// otherwise the generic one.
function groupErrorMessage(error: unknown): TranslationKey {
  if (error instanceof ApiError) {
    if (error.reason === "group_name_exists") {
      return "communitySettings.groups.errNameTaken";
    }
    if (error.reason === "invalid_group_name") {
      return "communitySettings.groups.errInvalidName";
    }
    if (error.reason === "invalid_player") {
      return "communitySettings.groups.errInvalidPlayer";
    }
    if (error.reason === "player_not_found") {
      return "communitySettings.groups.errPlayerNotFound";
    }
    if (error.reason === "player_lookup_failed") {
      return "communitySettings.groups.errLookupFailed";
    }
  }
  return "communitySettings.groups.error";
}

// A group's name refusal is about its name; any other is about no field.
function groupNameError(error: unknown): FormError<"name"> {
  return {
    message: t(groupErrorMessage(error)),
    fields:
      error instanceof ApiError &&
      (error.reason === "group_name_exists" ||
        error.reason === "invalid_group_name")
        ? ["name"]
        : [],
  };
}

type PlayerError = FormError<"username" | "uuid">;

// The names a Java Edition account can have. Any other name is answered
// "not found" without a request, which also keeps a name such as `..` out of
// the URL path (WEBUI_SPEC.md 6.10).
const JAVA_NAME = /^[A-Za-z0-9_]{1,16}$/;

// A 404 on a group: another member deleted it. No retry can change that.
function useOnGroupGone(communityId: string): (error: unknown) => boolean {
  const onItemGone = useOnItemGone(communityId);
  return (error) =>
    onItemGone(error, "communitySettings.groups.gone", [
      groupsKeys.list(communityId),
    ]);
}

// Groups tab (WEBUI_SPEC.md 6.10): op/whitelist groups; an expandable detail
// panel per group manages its players (uuid + username) and its server
// attachments. Reads gate on `group:read`, every mutation and the player lookup
// on `group:manage`.
export function CommunityGroupsTab({
  communityId,
  can,
}: {
  communityId: string;
  can: Can;
}) {
  const canManage = can("group:manage");
  const canReadServers = can("server:read");
  const { showToast } = useToast();
  const onForbidden = useOnForbidden();
  const onGone = useOnGroupGone(communityId);
  const queryClient = useQueryClient();

  const [createOpen, setCreateOpen] = useState(false);
  const [renaming, setRenaming] = useState<GroupResponse | null>(null);
  const [deleting, setDeleting] = useState<GroupResponse | null>(null);
  // An answer closes the dialog that sent it, and no other opened since: each
  // opening sets a copy of its own.
  const closeDelete = (group: GroupResponse) =>
    setDeleting((open) => (open === group ? null : open));
  const [expanded, setExpanded] = useState<string | null>(null);

  const groups = useQuery({
    queryKey: groupsKeys.list(communityId),
    queryFn: ({ signal }) =>
      api.get(
        apiPath("/api/communities/{community_id}/groups", {
          community_id: communityId,
        }),
        { signal },
      ),
  });
  useOnForbiddenRead(groups);

  // Feeds the attach picker and the attached servers' names. The API gates it on
  // `server:read`, so a member without it sends no request: the picker says so,
  // and a server not already cached shows as unknown.
  const servers = useQuery({
    queryKey: ["communities", communityId, "servers"],
    queryFn: ({ signal }) =>
      api.get(
        apiPath("/api/communities/{community_id}/servers", {
          community_id: communityId,
        }),
        { signal },
      ),
    enabled: canReadServers,
  });
  useOnForbiddenRead(servers);

  const invalidateGroups = () =>
    queryClient.invalidateQueries({ queryKey: groupsKeys.list(communityId) });

  const remove = useMutation({
    mutationFn: (group: GroupResponse) =>
      api.delete(
        apiPath("/api/communities/{community_id}/groups/{group_id}", {
          community_id: communityId,
          group_id: group.id,
        }),
      ),
    onSuccess: (_data, group) => {
      showToast(t("communitySettings.groups.deleted"), "success");
      invalidateGroups();
      // A deleted group also disappears from each server's attached-group list,
      // which ServerPlayersTab reads under the attachments prefix.
      queryClient.invalidateQueries({
        queryKey: attachmentsKeys.all(communityId),
      });
      closeDelete(group);
    },
    onError: (error, group) => {
      closeDelete(group);
      if (onForbidden(error) || onGone(error)) {
        return;
      }
      showToast(t("communitySettings.groups.error"), "error");
    },
  });

  const groupsState = classifyQueryResult(groups);

  if (groupsState.kind === "pending") {
    return <p className="sub">{t("communitySettings.groups.loading")}</p>;
  }
  // Error only when there is nothing to show: a failed background refetch keeps
  // `data`, so the cached list keeps rendering.
  if (groupsState.kind === "error") {
    return (
      <p className="field-error">{t("communitySettings.groups.loadError")}</p>
    );
  }

  return (
    <section className="groups">
      <div className="page-head">
        <h2>{t("communitySettings.groups.heading")}</h2>
        {canManage && (
          <button
            type="button"
            className="btn primary"
            onClick={() => setCreateOpen(true)}
          >
            {t("communitySettings.groups.create")}
          </button>
        )}
      </div>

      {groupsState.data.length === 0 ? (
        <p className="sub">{t("communitySettings.groups.empty")}</p>
      ) : (
        <ul className="group-list">
          {groupsState.data.map((group) => (
            <li className="group-item" key={group.id}>
              <div className="group-row">
                <span className="group-name">{group.name}</span>
                <span className={`badge kind ${KIND_CLASS[group.kind] ?? ""}`}>
                  {kindLabel(group.kind)}
                </span>
                <span className="sub group-members">
                  {group.players.length}{" "}
                  {t("communitySettings.groups.memberCount", {
                    count: group.players.length,
                  })}
                </span>
                <button
                  type="button"
                  className="btn sm"
                  onClick={() =>
                    setExpanded((id) => (id === group.id ? null : group.id))
                  }
                >
                  {expanded === group.id
                    ? t("communitySettings.groups.collapse")
                    : t("communitySettings.groups.expand")}
                </button>
                {canManage && (
                  <>
                    <button
                      type="button"
                      className="btn sm ghost"
                      onClick={() => setRenaming(group)}
                    >
                      {t("communitySettings.groups.rename")}
                    </button>
                    <button
                      type="button"
                      className="btn sm danger"
                      onClick={() => setDeleting({ ...group })}
                    >
                      {t("communitySettings.groups.delete")}
                    </button>
                  </>
                )}
              </div>
              {expanded === group.id && (
                <GroupDetail
                  communityId={communityId}
                  group={group}
                  serversState={classifyQueryResult(servers)}
                  serversFailed={
                    servers.data === undefined && servers.errorUpdateCount > 0
                  }
                  canReadServers={canReadServers}
                  canManage={canManage}
                />
              )}
            </li>
          ))}
        </ul>
      )}

      {canManage && createOpen && (
        <CreateGroupDialog
          communityId={communityId}
          onClose={() => setCreateOpen(false)}
        />
      )}
      {canManage && renaming !== null && (
        <RenameGroupDialog
          communityId={communityId}
          group={renaming}
          onClose={() => setRenaming(null)}
        />
      )}

      <SimpleConfirmDialog
        open={deleting !== null}
        title={t("communitySettings.groups.deleteDialogTitle")}
        body={t("communitySettings.groups.deleteDialogBody")}
        confirmLabel={t("communitySettings.groups.deleteConfirm")}
        busy={remove.isPending}
        onConfirm={() => {
          if (deleting !== null) {
            remove.mutate(deleting);
          }
        }}
        onClose={() => setDeleting(null)}
      />
    </section>
  );
}

function GroupDetail({
  communityId,
  group,
  serversState,
  serversFailed,
  canReadServers,
  canManage,
}: {
  communityId: string;
  group: GroupResponse;
  /** The community's servers. */
  serversState: QueryResultState<ServerResponse[]>;
  /** A read of them failed and none has succeeded. It stays so while they are
   * read again, when `serversState` is pending. */
  serversFailed: boolean;
  canReadServers: boolean;
  canManage: boolean;
}) {
  const { showToast } = useToast();
  const onForbidden = useOnForbidden();
  const onItemGone = useOnItemGone(communityId);
  const queryClient = useQueryClient();
  const onGone = useOnGroupGone(communityId);
  const [removingPlayer, setRemovingPlayer] = useState<PlayerResponse | null>(
    null,
  );

  const onError = (error: unknown) => {
    // Applying the group or removing it from a server: either can be gone, or
    // the group is no longer applied there.
    if (
      onForbidden(error) ||
      onItemGone(error, "communitySettings.groups.attachmentGone", [
        groupsKeys.list(communityId),
        ["communities", communityId, "servers"],
      ])
    ) {
      return;
    }
    showToast(t("communitySettings.groups.error"), "error");
  };
  const invalidateGroups = () =>
    queryClient.invalidateQueries({ queryKey: groupsKeys.list(communityId) });
  // Attach/detach and player add/remove change what both ends render, so
  // invalidate the whole attachment prefix: this group's server list here and
  // the server's group list (with its player count) in ServerPlayersTab. Not
  // returned: the buttons are free at the answer.
  const invalidateAttachments = () => {
    void queryClient.invalidateQueries({
      queryKey: attachmentsKeys.all(communityId),
    });
  };
  // The group's servers without this one, and with it when it is attached. In
  // the API's order, so that no row moves when the list is read again.
  const showAttached = (serverId: string, isAttached: boolean) =>
    queryClient.setQueryData<string[]>(
      attachmentsKeys.forGroup(communityId, group.id),
      (ids) =>
        ids
          ?.filter((id) => id !== serverId)
          .concat(isAttached ? serverId : [])
          .sort(),
    );

  const attachedServers = useQuery({
    queryKey: attachmentsKeys.forGroup(communityId, group.id),
    queryFn: ({ signal }) =>
      api.get(
        apiPath("/api/communities/{community_id}/groups/{group_id}/servers", {
          community_id: communityId,
          group_id: group.id,
        }),
        { signal },
      ),
  });
  useOnForbiddenRead(attachedServers);

  const removePlayer = useMutation({
    mutationFn: (uuid: string) =>
      api.delete(
        apiPath(
          "/api/communities/{community_id}/groups/{group_id}/players/{player_uuid}",
          {
            community_id: communityId,
            group_id: group.id,
            player_uuid: uuid,
          },
        ),
      ),
    onSuccess: () => {
      showToast(t("communitySettings.groups.playerRemoved"), "success");
      setRemovingPlayer(null);
    },
    onSettled: () => {
      invalidateGroups();
      invalidateAttachments();
    },
    onError: (error) => {
      setRemovingPlayer(null);
      if (!onGone(error)) {
        onError(error);
      }
    },
  });

  const attach = useMutation({
    mutationFn: (serverId: string) =>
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
    onSuccess: (_data, serverId) => {
      showAttached(serverId, true);
      showToast(t("communitySettings.groups.attached"), "success");
    },
    onSettled: invalidateAttachments,
    onError,
  });

  const detach = useMutation({
    mutationFn: (serverId: string) =>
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
    onSuccess: (_data, serverId) => {
      showAttached(serverId, false);
      showToast(t("communitySettings.groups.detached"), "success");
    },
    onSettled: invalidateAttachments,
    onError,
  });

  const servers = serversState.kind === "data" ? serversState.data : [];
  const serverById = new Map(servers.map((s) => [s.id, s]));
  const attachedServersState = classifyQueryResult(attachedServers);
  const attachedIds = attachedServers.data ?? [];
  // Without `server:read` this tab does not request the list, and the state is
  // whatever the dashboard's read of the same query left, so it says nothing
  // about the names.
  const namesFailed = canReadServers && serversFailed;
  // The rows stay while a failed list is read again, and so does the focus on a
  // Remove.
  const namesPending =
    canReadServers &&
    !serversFailed &&
    serversState.kind === "pending" &&
    attachedIds.length > 0;
  const attachedSet = new Set(attachedIds);
  const candidates = servers.filter((s) => !attachedSet.has(s.id));
  const serverBusy = attach.isPending || detach.isPending;

  return (
    <div className="group-detail">
      <div className="card">
        <h3>{t("communitySettings.groups.playersHeading")}</h3>
        {group.players.length === 0 ? (
          <p className="sub">{t("communitySettings.groups.playersEmpty")}</p>
        ) : (
          <ul className="player-list">
            {group.players.map((player) => (
              <PlayerRow
                key={player.uuid}
                player={player}
                action={
                  canManage ? (
                    <ActionButton
                      type="button"
                      className="btn sm danger"
                      disabled={removePlayer.isPending}
                      onClick={() => setRemovingPlayer(player)}
                    >
                      {t("communitySettings.groups.removePlayer")}
                    </ActionButton>
                  ) : null
                }
              />
            ))}
          </ul>
        )}
        {canManage && (
          <AddPlayerForm communityId={communityId} groupId={group.id} />
        )}
      </div>

      <div className="card">
        <h3>{t("communitySettings.groups.serversHeading")}</h3>
        {attachedServersState.kind === "pending" || namesPending ? (
          <p className="sub">{t("communitySettings.groups.serversLoading")}</p>
        ) : /* Error only when there is nothing to show: a failed background
             refetch keeps `data`, so the cached list keeps rendering. */
        attachedServersState.kind === "error" ? (
          <p className="field-error">
            {t("communitySettings.groups.serversLoadError")}
          </p>
        ) : attachedIds.length === 0 ? (
          <p className="sub">{t("communitySettings.groups.serversEmpty")}</p>
        ) : (
          <ul className="server-list">
            {attachedIds.map((serverId) => (
              <li className="server-row" key={serverId}>
                <span className="server-name">
                  {serverById.get(serverId)?.name ??
                    t(
                      namesFailed
                        ? "communitySettings.groups.serverNameLoadError"
                        : "communitySettings.groups.unknownServer",
                    )}
                </span>
                {canManage && (
                  <ActionButton
                    type="button"
                    className="btn sm danger"
                    disabled={serverBusy}
                    onClick={() => detach.mutate(serverId)}
                  >
                    {t("communitySettings.groups.detach")}
                  </ActionButton>
                )}
              </li>
            ))}
          </ul>
        )}

        {canManage && (
          <div className="group-attach">
            <h4>{t("communitySettings.groups.attachHeading")}</h4>
            {!canReadServers ? (
              <p className="sub">
                {t("communitySettings.groups.attachNoRead")}
              </p>
            ) : serversState.kind === "pending" ? (
              <p className="sub">
                {t("communitySettings.groups.serversLoading")}
              </p>
            ) : serversState.kind === "error" ? (
              <p className="field-error">
                {t("communitySettings.groups.serversLoadError")}
              </p>
            ) : candidates.length === 0 ? (
              <p className="sub">{t("communitySettings.groups.attachEmpty")}</p>
            ) : (
              <ul className="server-list">
                {candidates.map((server) => (
                  <li className="server-row" key={server.id}>
                    <span className="server-name">{server.name}</span>
                    <ActionButton
                      type="button"
                      className="btn sm"
                      disabled={serverBusy}
                      onClick={() => attach.mutate(server.id)}
                    >
                      {t("communitySettings.groups.attach")}
                    </ActionButton>
                  </li>
                ))}
              </ul>
            )}
          </div>
        )}
      </div>

      <SimpleConfirmDialog
        open={removingPlayer !== null}
        title={t("communitySettings.groups.removePlayerDialogTitle")}
        body={t("communitySettings.groups.removePlayerDialogBody")}
        confirmLabel={t("communitySettings.groups.removePlayerConfirm")}
        busy={removePlayer.isPending}
        onConfirm={() => {
          if (removingPlayer !== null) {
            removePlayer.mutate(removingPlayer.uuid);
          }
        }}
        onClose={() => setRemovingPlayer(null)}
      />
    </div>
  );
}

function PlayerRow({
  player,
  action,
}: {
  player: PlayerResponse;
  action: ReactNode;
}) {
  return (
    <li className="player-row">
      <span className="player-name">{player.username}</span>
      <span className="sub player-uuid">{player.uuid}</span>
      {action}
    </li>
  );
}

type PlayerForm = {
  username: string;
  uuid: string;
  // The UUID the last lookup filled in: editing the username clears it, so
  // Add gets a looked-up pair or a typed one, never a mix. A typed UUID stays.
  lookedUpUuid: string | null;
  error: PlayerError | null;
};

type PlayerFormAction =
  | { type: "editUsername"; value: string }
  | { type: "editUuid"; value: string }
  | { type: "lookedUp"; name: string; player: PlayerResponse }
  | { type: "lookUpFailed"; name: string; error: PlayerError }
  | { type: "error"; error: PlayerError | null }
  | { type: "added" };

const EMPTY_PLAYER_FORM: PlayerForm = {
  username: "",
  uuid: "",
  lookedUpUuid: null,
  error: null,
};

// One reducer holds the add-player form, so a lookup answer and an edit apply
// in the order they happened, whatever the render timing. An answer for a
// name the user has since edited is dropped, with no message: filling it
// would overwrite the edit with another account.
function playerFormReducer(
  state: PlayerForm,
  action: PlayerFormAction,
): PlayerForm {
  switch (action.type) {
    case "editUsername":
      return state.uuid === state.lookedUpUuid
        ? { ...state, username: action.value, uuid: "", lookedUpUuid: null }
        : { ...state, username: action.value };
    case "editUuid":
      return { ...state, uuid: action.value };
    case "lookedUp":
      if (action.name !== state.username.trim()) {
        return state;
      }
      return {
        username: action.player.username,
        uuid: action.player.uuid,
        lookedUpUuid: action.player.uuid,
        error: null,
      };
    case "lookUpFailed":
      if (action.name !== state.username.trim()) {
        return state;
      }
      return { ...state, error: action.error };
    case "error":
      return { ...state, error: action.error };
    case "added":
      return EMPTY_PLAYER_FORM;
  }
}

function AddPlayerForm({
  communityId,
  groupId,
}: {
  communityId: string;
  groupId: string;
}) {
  const { showToast } = useToast();
  const onForbidden = useOnForbidden();
  const onGone = useOnGroupGone(communityId);
  const queryClient = useQueryClient();
  const [{ username, uuid, error }, dispatch] = useReducer(
    playerFormReducer,
    EMPTY_PLAYER_FORM,
  );
  const errorId = useId();

  const lookUp = useMutation({
    mutationFn: (name: string) =>
      api.get(
        apiPath("/api/communities/{community_id}/player-profiles/{username}", {
          community_id: communityId,
          username: name,
        }),
      ),
    onSuccess: (player, name) => dispatch({ type: "lookedUp", name, player }),
    onError: (err, name) => {
      if (onForbidden(err)) {
        return;
      }
      dispatch({
        type: "lookUpFailed",
        name,
        error: {
          message: t(groupErrorMessage(err)),
          fields:
            err instanceof ApiError && err.reason === "player_not_found"
              ? ["username"]
              : [],
        },
      });
    },
  });

  const add = useMutation({
    mutationFn: (body: { uuid: string; username: string }) =>
      api.post(
        apiPath("/api/communities/{community_id}/groups/{group_id}/players", {
          community_id: communityId,
          group_id: groupId,
        }),
        { body: JSON.stringify(body) },
      ),
    onSuccess: () => {
      showToast(t("communitySettings.groups.playerAdded"), "success");
      queryClient.invalidateQueries({ queryKey: groupsKeys.list(communityId) });
      // The server's-groups projection carries the Players tab's player count.
      queryClient.invalidateQueries({
        queryKey: attachmentsKeys.all(communityId),
      });
      dispatch({ type: "added" });
    },
    onError: (err) => {
      if (onForbidden(err) || onGone(err)) {
        return;
      }
      dispatch({
        type: "error",
        error: {
          message: t(groupErrorMessage(err)),
          fields:
            err instanceof ApiError && err.reason === "invalid_player"
              ? ["username", "uuid"]
              : [],
        },
      });
    },
  });

  const lookUpPlayer = () => {
    const trimmedName = username.trim();
    if (!JAVA_NAME.test(trimmedName)) {
      dispatch({
        type: "error",
        error: {
          message: t("communitySettings.groups.errPlayerNotFound"),
          fields: ["username"],
        },
      });
      return;
    }
    dispatch({ type: "error", error: null });
    lookUp.mutate(trimmedName);
  };

  const submit = () => {
    const trimmedUuid = uuid.trim();
    const trimmedName = username.trim();
    if (trimmedUuid.length === 0 || trimmedName.length === 0) {
      dispatch({
        type: "error",
        error: {
          message: t("communitySettings.groups.playerFieldsEmpty"),
          fields: [
            ...(trimmedName.length === 0 ? (["username"] as const) : []),
            ...(trimmedUuid.length === 0 ? (["uuid"] as const) : []),
          ],
        },
      });
      return;
    }
    dispatch({ type: "error", error: null });
    add.mutate({ uuid: trimmedUuid, username: trimmedName });
  };

  return (
    <div className="group-add-player">
      <label className="field">
        {t("communitySettings.groups.usernameLabel")}
        <input
          type="text"
          aria-required
          {...fieldErrorProps(error?.fields.includes("username") && errorId)}
          value={username}
          placeholder={t("communitySettings.groups.usernamePlaceholder")}
          onChange={(e) =>
            dispatch({ type: "editUsername", value: e.target.value })
          }
        />
      </label>
      <ActionButton
        type="button"
        className="btn"
        disabled={username.trim().length === 0 || lookUp.isPending}
        onClick={lookUpPlayer}
      >
        {t("communitySettings.groups.lookUp")}
      </ActionButton>
      <label className="field">
        {t("communitySettings.groups.uuidLabel")}
        <input
          type="text"
          aria-required
          {...fieldErrorProps(error?.fields.includes("uuid") && errorId)}
          value={uuid}
          placeholder={t("communitySettings.groups.uuidPlaceholder")}
          onChange={(e) =>
            dispatch({ type: "editUuid", value: e.target.value })
          }
        />
      </label>
      <ActionButton
        type="button"
        className="btn"
        disabled={add.isPending}
        onClick={submit}
      >
        {t("communitySettings.groups.addPlayer")}
      </ActionButton>
      {error !== null && <FieldError id={errorId}>{error.message}</FieldError>}
    </div>
  );
}

// Mounted for one opening: its state starts empty, and an answer that comes after
// it is closed leaves the dialog opened next alone.
function CreateGroupDialog({
  communityId,
  onClose,
}: {
  communityId: string;
  onClose: () => void;
}) {
  const { showToast } = useToast();
  const onForbidden = useOnForbidden();
  const queryClient = useQueryClient();
  const [name, setName] = useState("");
  const [kind, setKind] = useState("op");
  const [error, setError] = useState<FormError<"name"> | null>(null);
  const errorId = useId();

  const create = useMutation({
    mutationFn: (body: { name: string; kind: string }) =>
      api.post(
        apiPath("/api/communities/{community_id}/groups", {
          community_id: communityId,
        }),
        { body: JSON.stringify(body) },
      ),
    onSuccess: () => {
      showToast(t("communitySettings.groups.created"), "success");
      queryClient.invalidateQueries({ queryKey: groupsKeys.list(communityId) });
    },
    onError: (err) => {
      if (onForbidden(err)) {
        return;
      }
      setError(groupNameError(err));
    },
  });

  const submit = () => {
    const trimmed = name.trim();
    if (trimmed.length === 0) {
      setError({
        message: t("communitySettings.groups.nameEmpty"),
        fields: ["name"],
      });
      return;
    }
    if (!nameFits(trimmed)) {
      setError({
        message: t("common.nameTooLong", { max: MAX_NAME_LENGTH }),
        fields: ["name"],
      });
      return;
    }
    setError(null);
    // Called only while this dialog is open.
    create.mutate(
      { name: trimmed, kind },
      {
        onSuccess: onClose,
        onError: (err) => {
          if (err instanceof ApiError && err.status === 403) {
            onClose();
          }
        },
      },
    );
  };

  return (
    <Modal
      open
      title={t("communitySettings.groups.createDialogTitle")}
      onClose={onClose}
      footer={
        <>
          <button type="button" className="btn ghost" onClick={onClose}>
            {t("common.cancel")}
          </button>
          <button
            type="button"
            className="btn primary"
            disabled={create.isPending}
            onClick={submit}
          >
            {t("communitySettings.groups.createSubmit")}
          </button>
        </>
      }
    >
      <label className="field">
        {t("communitySettings.groups.nameLabel")}
        <input
          type="text"
          aria-required
          {...fieldErrorProps(error?.fields.includes("name") && errorId)}
          value={name}
          placeholder={t("communitySettings.groups.namePlaceholder")}
          onChange={(e) => setName(e.target.value)}
        />
      </label>
      <label className="field">
        {t("communitySettings.groups.kindLabel")}
        <select value={kind} onChange={(e) => setKind(e.target.value)}>
          <option value="op">{t("communitySettings.groups.kind.op")}</option>
          <option value="whitelist">
            {t("communitySettings.groups.kind.whitelist")}
          </option>
        </select>
      </label>
      {error !== null && <FieldError id={errorId}>{error.message}</FieldError>}
    </Modal>
  );
}

function RenameGroupDialog({
  communityId,
  group,
  onClose,
}: {
  communityId: string;
  group: GroupResponse;
  onClose: () => void;
}) {
  const { showToast } = useToast();
  const onForbidden = useOnForbidden();
  const onGone = useOnGroupGone(communityId);
  const queryClient = useQueryClient();
  const [name, setName] = useState(group.name);
  const [error, setError] = useState<FormError<"name"> | null>(null);
  const errorId = useId();

  const rename = useMutation({
    mutationFn: (newName: string) =>
      api.patch(
        apiPath("/api/communities/{community_id}/groups/{group_id}", {
          community_id: communityId,
          group_id: group.id,
        }),
        { body: JSON.stringify({ name: newName }) },
      ),
    onSuccess: () => {
      showToast(t("communitySettings.groups.renamed"), "success");
      queryClient.invalidateQueries({ queryKey: groupsKeys.list(communityId) });
    },
    onError: (err) => {
      if (onForbidden(err) || onGone(err)) {
        return;
      }
      setError(groupNameError(err));
    },
  });

  const submit = () => {
    const trimmed = name.trim();
    if (trimmed.length === 0) {
      setError({
        message: t("communitySettings.groups.nameEmpty"),
        fields: ["name"],
      });
      return;
    }
    if (!nameFits(trimmed)) {
      setError({
        message: t("common.nameTooLong", { max: MAX_NAME_LENGTH }),
        fields: ["name"],
      });
      return;
    }
    setError(null);
    // The callbacks of a `mutate` call do not run once this dialog has closed,
    // so an answer leaves the one opened since alone.
    rename.mutate(trimmed, {
      onSuccess: onClose,
      onError: (err) => {
        // A refusal no retry can get past.
        if (
          err instanceof ApiError &&
          (err.status === 403 || err.reason === "not_found")
        ) {
          onClose();
        }
      },
    });
  };

  return (
    <Modal
      open={true}
      title={t("communitySettings.groups.renameDialogTitle")}
      onClose={onClose}
      footer={
        <>
          <button type="button" className="btn ghost" onClick={onClose}>
            {t("common.cancel")}
          </button>
          <button
            type="button"
            className="btn primary"
            disabled={rename.isPending}
            onClick={submit}
          >
            {t("communitySettings.groups.renameSubmit")}
          </button>
        </>
      }
    >
      <label className="field">
        {t("communitySettings.groups.nameLabel")}
        <input
          type="text"
          aria-required
          {...fieldErrorProps(error?.fields.includes("name") && errorId)}
          value={name}
          placeholder={t("communitySettings.groups.namePlaceholder")}
          onChange={(e) => setName(e.target.value)}
        />
      </label>
      {error !== null && <FieldError id={errorId}>{error.message}</FieldError>}
    </Modal>
  );
}
