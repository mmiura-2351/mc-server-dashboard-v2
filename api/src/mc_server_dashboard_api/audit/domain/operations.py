"""Audit operation codes (the ``operation`` column, DATABASE.md Section 9).

Each recording point names one of these constants instead of a string literal.
The codes have the ``<resource>:<action>`` shape of the Appendix A permission
codes, but each names the operation, not the permission that gates it: some equal
a catalog code, most do not. The ``operation`` column is free text, so this is a
naming convention, not a catalog constraint.
"""

from __future__ import annotations

from typing import Final

# Authentication (FR-AUTH-*).
AUTH_LOGIN: Final = "auth:login"
AUTH_LOGOUT: Final = "auth:logout"
AUTH_REGISTER: Final = "auth:register"
AUTH_REFRESH: Final = "auth:refresh"
# Reuse of an already-rotated refresh token: a theft / replay signal, recorded as
# DENIED (AUTH_API.md Section 4). A separate code so family revocations are
# queryable apart from ordinary refresh activity.
AUTH_REFRESH_REUSE: Final = "auth:refresh_reuse"
# Non-rotating session restore (the Web UI bootstrap). Restore never rotates, so
# it raises no reuse signal the way /auth/refresh does; this SUCCESS row is what
# lets an operator spot a thief minting access tokens against an idle victim.
AUTH_SESSION_RESTORE: Final = "auth:session_restore"
# Account self-service.
AUTH_PASSWORD_CHANGE: Final = "auth:password_change"
AUTH_PROFILE_UPDATE: Final = "auth:profile_update"
AUTH_ACCOUNT_DELETE: Final = "auth:account_delete"
# The authenticated user revoking one of their own refresh-token sessions, or all
# the others.
AUTH_SESSION_REVOKE: Final = "auth:session_revoke"

# A platform admin acting on a user account: the actor is the admin and the target
# the affected user. The first-user bootstrap records its grant under
# user:platform_admin_grant too, with the new user as both.
USER_CREATE: Final = "user:create"
USER_DEACTIVATE: Final = "user:deactivate"
USER_REACTIVATE: Final = "user:reactivate"
USER_DELETE: Final = "user:delete"
USER_PLATFORM_ADMIN_GRANT: Final = "user:platform_admin_grant"
USER_PLATFORM_ADMIN_REVOKE: Final = "user:platform_admin_revoke"

# Community provisioning/management (FR-COMM-*).
COMMUNITY_PROVISION: Final = "community:provision"
COMMUNITY_UPDATE: Final = "community:update"
COMMUNITY_DELETE: Final = "community:delete"

# Membership + role assignment (FR-MEM-*).
MEMBER_ADD: Final = "member:add"
MEMBER_REMOVE: Final = "member:remove"
ROLE_ASSIGN: Final = "role:assign"
ROLE_UNASSIGN: Final = "role:unassign"

# Role / grant CRUD (FR-AUTHZ-*).
ROLE_CREATE: Final = "role:create"
ROLE_UPDATE: Final = "role:update"
ROLE_DELETE: Final = "role:delete"
GRANT_CREATE: Final = "grant:create"
GRANT_REVOKE: Final = "grant:revoke"

# Server CRUD + lifecycle + RCON (FR-SRV-*).
SERVER_CREATE: Final = "server:create"
SERVER_UPDATE: Final = "server:update"
SERVER_DELETE: Final = "server:delete"
SERVER_START: Final = "server:start"
SERVER_STOP: Final = "server:stop"
SERVER_RESTART: Final = "server:restart"
SERVER_COMMAND: Final = "server:command"
# An operator releasing a server its Worker holds, without its final snapshot: one
# whose final snapshot was refused or keeps meeting the end of the Worker's
# session, or one awaiting its hydrate that a refused stop holds. A separate code so the
# deliberate loss of the progression since the last snapshot is queryable apart
# from a stop; gated by server:stop.
SERVER_RELEASE_WITHOUT_SNAPSHOT: Final = "server:release_without_snapshot"
# A live instance of the server that its Worker runs, which a start kept instead
# of launching one from the store: the write of ``running`` that clears the
# server's ``awaiting_hydrate``. That instance runs its own working set, and its
# snapshots publish it over the store, so a restore or file edit made before the
# start may be overwritten; the row says only that the server kept an instance,
# not whether such a write was made. Recorded by ``StartServer`` and the
# Worker-report sink, not by a route: the actor is the user whose start it was,
# or ``None`` for a scheduled start, the reconciler and a Worker's report.
SERVER_ADOPT_INSTANCE: Final = "server:adopt_instance"
# A platform admin stopping or deleting a community's server through the admin
# cleanup routes, member or not. Separate codes so an intervention from the
# platform axis is queryable apart from a member's stop or delete; the actor is
# the admin and the community is the server's.
SERVER_ADMIN_STOP: Final = "server:admin_stop"
SERVER_ADMIN_DELETE: Final = "server:admin_delete"
# A platform admin pinning a server to a Worker, or back to automatic placement.
# Gated by server:update and worker:manage.
SERVER_SET_WORKER: Final = "server:set_worker"
# A platform admin clearing the mark that holds a server whose working set a
# Worker found torn, once the set is recovered.
SERVER_ADMIN_CLEAR_TORN_WORKING_SET: Final = "server:admin_clear_torn_working_set"
# Whole-server ZIP export / import. Export is gated by file:read (a bulk file
# read) and import by server:create.
SERVER_EXPORT: Final = "server:export"
SERVER_IMPORT: Final = "server:import"

# Backup operations (FR-BAK-*). Upload is gated by backup:create and download by
# backup:read.
BACKUP_CREATE: Final = "backup:create"
BACKUP_RESTORE: Final = "backup:restore"
BACKUP_DELETE: Final = "backup:delete"
BACKUP_UPLOAD: Final = "backup:upload"
BACKUP_DOWNLOAD: Final = "backup:download"
# An operator forcing the restore of a known-corrupt backup over the integrity
# gate. A separate code so the deliberate corrupt restore is queryable apart from
# a routine one; gated by the same backup:restore permission.
BACKUP_FORCE_RESTORE: Final = "backup:force_restore"
# Setting / clearing a server's scheduled-backup retention policy, gated by
# backup:schedule and targeting the server. A retention prune's own backup:delete
# rows carry actor None, so these rows are what name the user behind a
# retention-driven mass deletion.
BACKUP_SET_RETENTION: Final = "backup:set_retention"
BACKUP_CLEAR_RETENTION: Final = "backup:clear_retention"
# The integrity sweep command condemning an existing artifact: a backup found
# structurally corrupt is quarantined, and a published snapshot's ``current``
# found corrupt is flagged in the log and the trail only, since a snapshot has no
# DB row. The actor is the operator who ran the command (``None`` when run
# headless).
BACKUP_QUARANTINE: Final = "backup:quarantine"
SNAPSHOT_QUARANTINE: Final = "snapshot:quarantine"
# The same sweep marking a backup UNREADABLE: its archive is missing, cannot be
# read back, or holds nothing a restore may take. A separate operation from
# ``backup:quarantine`` because a quarantined world can still be force-restored
# and an unreadable archive cannot. Same actor and target rules as above.
BACKUP_MARK_UNREADABLE: Final = "backup:mark_unreadable"
# The same command, run with ``--delete-dangling --apply``, deleting a backup row
# whose archive the store reports missing. A separate operation from
# ``backup:delete`` because that one, with no actor, is also what a retention
# prune writes. Same actor and target rules as above.
BACKUP_DELETE_DANGLING: Final = "backup:delete_dangling"

# File operations (FR-FILE-*). Mutations are audited, and so are the bulk or
# enumerating reads (download, search); the high-volume granular reads (reading a
# file or a version, listing a directory or a file's versions) are not. Backup
# reads follow the same rule: download is audited, the listing and the statistics
# are not.
FILE_WRITE: Final = "file:write"
FILE_ROLLBACK: Final = "file:rollback"
FILE_UPLOAD: Final = "file:upload"
FILE_DOWNLOAD: Final = "file:download"
FILE_RENAME: Final = "file:rename"
FILE_DELETE: Final = "file:delete"
FILE_MKDIR: Final = "file:mkdir"
FILE_SEARCH: Final = "file:search"

# A platform admin manually refreshing the in-process version-catalog cache.
# Platform-level: no community or target resource.
VERSION_REFRESH: Final = "version:refresh"

# A platform admin manually triggering the reference-counted JAR-pool sweep.
# Platform-level, like version:refresh.
VERSION_JAR_GC: Final = "version:jar_gc"

# Worker drain set/clear (FR-WRK-5).
WORKER_DRAIN_SET: Final = "worker:drain_set"
WORKER_DRAIN_CLEAR: Final = "worker:drain_clear"

# The scheduler firing a due schedule's action, recorded by the runner itself with
# actor ``None``. A success is audited as SUCCESS, a failure or an unknown outcome
# as ERROR; a precondition skip is recorded in the run history, not audited.
SCHEDULE_RUN: Final = "schedule:run"

# Player groups, gated by group:manage.
GROUP_CREATE: Final = "group:create"
GROUP_UPDATE: Final = "group:update"
GROUP_DELETE: Final = "group:delete"
GROUP_PLAYER_ADD: Final = "group:player_add"
GROUP_PLAYER_REMOVE: Final = "group:player_remove"
GROUP_ATTACH: Final = "group:attach"
GROUP_DETACH: Final = "group:detach"

# Plugins and mods, gated by plugin:manage.
PLUGIN_INSTALL: Final = "plugin:install"
PLUGIN_REMOVE: Final = "plugin:remove"
PLUGIN_ENABLE: Final = "plugin:enable"
PLUGIN_DISABLE: Final = "plugin:disable"
PLUGIN_UPDATE: Final = "plugin:update"
# Manual side override on an installed plugin.
PLUGIN_SET_SIDE: Final = "plugin:set_side"
# Dependency auto-resolution apply: installs the planned missing required
# dependencies from Modrinth onto the server.
PLUGIN_RESOLVE: Final = "plugin:resolve"

# Resource packs: upload is gated by server:update in any community, delete by
# uploader-or-admin, download by authentication alone.
RESOURCE_PACK_UPLOAD: Final = "resource_pack:upload"
RESOURCE_PACK_DELETE: Final = "resource_pack:delete"
RESOURCE_PACK_DOWNLOAD: Final = "resource_pack:download"
# Resource pack assignment, gated by server:update on the target server.
RESOURCE_PACK_ASSIGN: Final = "resource_pack:assign"
RESOURCE_PACK_UNASSIGN: Final = "resource_pack:unassign"

# Schedule CRUD, gated by schedule:manage plus the action's own permission.
SCHEDULE_CREATE: Final = "schedule:create"
SCHEDULE_UPDATE: Final = "schedule:update"
SCHEDULE_DELETE: Final = "schedule:delete"

# Target-type names (the ``target_type`` column).
TARGET_PLUGIN: Final = "plugin"
TARGET_COMMUNITY: Final = "community"
TARGET_USER: Final = "user"
TARGET_ROLE: Final = "role"
TARGET_GRANT: Final = "grant"
TARGET_SERVER: Final = "server"
TARGET_BACKUP: Final = "backup"
TARGET_WORKER: Final = "worker"
TARGET_FILE: Final = "file"
TARGET_GROUP: Final = "group"
TARGET_RESOURCE_PACK: Final = "resource_pack"
TARGET_SCHEDULE: Final = "schedule"
