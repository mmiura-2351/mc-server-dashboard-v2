"""Audit operation codes (the ``operation`` column, DATABASE.md Section 9).

Centralised ``<resource>:<action>`` codes so recording points name one constant
instead of a stringly-typed literal. Most mirror the Appendix A permission codes
of the operation they record; the ``auth:*`` codes have no permission counterpart
(authentication is not permission-gated) but follow the same shape -- the
``operation`` column is free text, so this is a naming convention, not a catalog
constraint.
"""

from __future__ import annotations

from typing import Final

# Authentication (FR-AUTH-*): no permission counterpart; see module docstring.
AUTH_LOGIN: Final = "auth:login"
AUTH_LOGOUT: Final = "auth:logout"
AUTH_REGISTER: Final = "auth:register"
AUTH_REFRESH: Final = "auth:refresh"
# Reuse of an already-rotated refresh token: a security event distinct from a
# routine rotation, recorded as a DENIED outcome (token-theft / replay signal,
# SECURITY.md). Kept a separate code so the family-revocation trail is queryable
# apart from ordinary refresh activity.
AUTH_REFRESH_REUSE: Final = "auth:refresh_reuse"
# Non-rotating session restore (the Web UI bootstrap, issue #512). Restore never
# rotates, so it carries no *incidental* theft signal the way /auth/refresh does;
# this SUCCESS row is the explicit one, surfacing session-restore activity per
# family so operators can spot a thief minting access tokens against an idle
# victim (issue #530). Attributed to the session's user.
AUTH_SESSION_RESTORE: Final = "auth:session_restore"
# Account self-service (FR-AUTH self-service): the authenticated user changing
# their own password, profile (username/email), or deleting their account.
AUTH_PASSWORD_CHANGE: Final = "auth:password_change"
AUTH_PROFILE_UPDATE: Final = "auth:profile_update"
AUTH_ACCOUNT_DELETE: Final = "auth:account_delete"
# Session management (issue #387): the authenticated user revoking one of their
# own refresh-token sessions, or all other sessions (everywhere-else logout).
# Both DELETE endpoints record this SUCCESS row attributed to the caller; listing
# is a read and is not audited.
AUTH_SESSION_REVOKE: Final = "auth:session_revoke"

# Platform-admin user administration (M2 Epic A2, issue #278): an admin acting on
# another user's lifecycle. These name the operation, not a permission code --
# the admin axis is gated by the platform-admin flag, not a catalog permission --
# but follow the same ``<resource>:<action>`` shape; the actor is the admin and
# the target is the affected user.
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
# An operator releasing a server held by a refused final snapshot without that
# snapshot (issue #4055). A distinct code so the deliberate loss of the
# progression since the last snapshot is queryable apart from a stop; gated by
# server:stop, so it names the operation, not a permission (free-text column, see
# module docstring).
SERVER_RELEASE_WITHOUT_SNAPSHOT: Final = "server:release_without_snapshot"
# A live instance of the server that its Worker runs, which a start kept instead
# of launching one from the store (issue #4004): the write of ``running`` that
# clears the server's ``awaiting_hydrate`` (issue #4728). That instance runs its
# own working set, and its snapshots publish it over the store, so a restore or
# file edit made before the start may be overwritten; the row says only that the
# server kept an instance, not whether such a write was made. Recorded by
# ``StartServer`` and the Worker-report sink, not by a route: the actor is the
# user whose start it was, or ``None`` for a scheduled start, the reconciler and
# a Worker's report. Names the operation, not a permission (free-text column,
# see module docstring).
SERVER_ADOPT_INSTANCE: Final = "server:adopt_instance"
# A platform admin stopping or deleting a community's server through the admin
# cleanup routes, member or not (issue #3275). Distinct codes so an intervention
# from the platform axis is queryable apart from a member's stop or delete; the
# actor is the admin and the community is the server's. They name the operation,
# not a permission: the routes are gated by the platform-admin flag.
SERVER_ADMIN_STOP: Final = "server:admin_stop"
SERVER_ADMIN_DELETE: Final = "server:admin_delete"
# A platform admin pinning a server to a Worker, or back to automatic placement
# (issue #4096). Gated by server:update and worker:manage, so it names the
# operation, not a permission (free-text column, see module docstring).
SERVER_SET_WORKER: Final = "server:set_worker"
# A platform admin clearing the mark that holds a server whose working set a
# Worker found torn, once the set is recovered (issue #3204). Gated by the
# platform-admin flag, so it names the operation, not a permission.
SERVER_ADMIN_CLEAR_TORN_WORKING_SET: Final = "server:admin_clear_torn_working_set"
# Whole-server ZIP export / import (M2 Epic C2, issue #274). These name the
# operation, not a permission code: export is gated by file:read (bulk file read)
# and import by server:create; there is no server:export / server:import
# permission in the catalog. The ``operation`` column is free text (see module
# docstring), so a recording-only code is fine.
SERVER_EXPORT: Final = "server:export"
SERVER_IMPORT: Final = "server:import"

# Backup create/restore/delete + transfer (FR-BAK-*). Upload/download (issue #281)
# name the operation, not a permission: upload is gated by backup:create and
# download by backup:read; there is no backup:upload / backup:download permission
# in the catalog. The ``operation`` column is free text (see module docstring).
BACKUP_CREATE: Final = "backup:create"
BACKUP_RESTORE: Final = "backup:restore"
BACKUP_DELETE: Final = "backup:delete"
BACKUP_UPLOAD: Final = "backup:upload"
BACKUP_DOWNLOAD: Final = "backup:download"
# An operator forcing the restore of a known-corrupt backup over the integrity
# gate (issue #743). A distinct code so the deliberate corrupt restore is
# queryable apart from a routine restore; gated by the same backup:restore
# permission, so it names the operation, not a permission (free-text column, see
# module docstring).
BACKUP_FORCE_RESTORE: Final = "backup:force_restore"
# Setting / clearing a server's scheduled-backup retention policy (issue #1841).
# Gated by backup:schedule, so these name the operation, not a permission
# (free-text column, see module docstring). Recorded with the acting user and
# targeting the server: the retention prune's own backup:delete rows carry
# actor None (no operator is behind a prune), so these rows are what keep the
# causal actor behind a retention-driven mass deletion recoverable.
BACKUP_SET_RETENTION: Final = "backup:set_retention"
BACKUP_CLEAR_RETENTION: Final = "backup:clear_retention"
# The one-shot fsck/quarantine sweep marking an existing artifact corrupt (issue
# #744): a backup re-checked and found structurally corrupt is quarantined, and a
# published snapshot's ``current`` found corrupt is flagged (snapshots are
# filesystem-only, so this is report/audit-only — no DB row). Both name the
# maintenance operation, not a permission (the sweep is an admin command, not a
# catalog-gated route); free-text column, see module docstring. The actor is the
# operator who ran the command (``None`` when run headless).
BACKUP_QUARANTINE: Final = "backup:quarantine"
SNAPSHOT_QUARANTINE: Final = "snapshot:quarantine"
# The same sweep marking a backup UNREADABLE (issue #2374): its archive could not
# be read back at all, or is missing. A separate operation from
# ``backup:quarantine`` because the verdict and its remedy differ — a quarantined
# world can still be force-restored, an unreadable archive cannot — so the trail
# keeps them queryable apart. Same actor and target rules as above.
BACKUP_MARK_UNREADABLE: Final = "backup:mark_unreadable"
# The same command, run with ``--delete-dangling --apply``, deleting a backup row
# whose archive the store reports missing (issue #4107). A separate operation
# from ``backup:delete`` because that one, with no actor, is also what a
# retention prune writes, and this code is what names the operator's repair in
# the trail. Same actor and target rules as above.
BACKUP_DELETE_DANGLING: Final = "backup:delete_dangling"

# File upload / download / rename / delete / mkdir / search (FR-FILE-*, issue
# #259) plus write / rollback (issue #263). Recorded under the file:edit /
# file:read permissions they require.
#
# Audit rule for file routes (issue #263): MUTATIONS are audited (write,
# rollback, rename, delete, mkdir, upload), and so are bulk / exfiltration-shaped
# or enumerating READS (download, search) -- but granular reads (read a single
# file, list a directory, list a file's versions) are NOT, as they are
# high-volume and low-signal. This matches the backup posture: backup
# create/restore/delete/upload/download are audited while the granular
# backup:read routes (list, statistics) are not.
FILE_WRITE: Final = "file:write"
FILE_ROLLBACK: Final = "file:rollback"
FILE_UPLOAD: Final = "file:upload"
FILE_DOWNLOAD: Final = "file:download"
FILE_RENAME: Final = "file:rename"
FILE_DELETE: Final = "file:delete"
FILE_MKDIR: Final = "file:mkdir"
FILE_SEARCH: Final = "file:search"

# Version catalog admin (M2 Epic D5, issue #286): a platform admin manually
# refreshing the in-process catalog cache. Names the operation, not a permission
# code -- the admin axis is gated by the platform-admin flag, not a catalog
# permission. Platform-level (no community/target resource).
VERSION_REFRESH: Final = "version:refresh"

# JAR-pool garbage collection (M2 Epic D4, issue #293): a platform admin manually
# triggering the reference-counted pool sweep. Same platform-level posture as
# version:refresh -- an operation name, not a permission code.
VERSION_JAR_GC: Final = "version:jar_gc"

# Worker drain set/clear (FR-WRK-5).
WORKER_DRAIN_SET: Final = "worker:drain_set"
WORKER_DRAIN_CLEAR: Final = "worker:drain_clear"

# Scheduler run (epic #649, issue #1838): the scheduler firing a due schedule's
# action. Application-layer (the runner owns its own post-commit audit point,
# like the integrity sweep), actor ``None`` — no operator is behind a scheduled
# run. A successful/failed execution is audited (SUCCESS / ERROR); a precondition
# skip is recorded only in the run history, not audited (nothing happened). Names
# the operation, not a permission code (the run is scheduler-driven, not a gated
# route); free-text column, see module docstring.
SCHEDULE_RUN: Final = "schedule:run"

# Player-group CRUD / player edits / attach-detach (issue #276). Recorded under
# the group:manage permission the mutating routes require.
GROUP_CREATE: Final = "group:create"
GROUP_UPDATE: Final = "group:update"
GROUP_DELETE: Final = "group:delete"
GROUP_PLAYER_ADD: Final = "group:player_add"
GROUP_PLAYER_REMOVE: Final = "group:player_remove"
GROUP_ATTACH: Final = "group:attach"
GROUP_DETACH: Final = "group:detach"

# Plugin/mod content management (issue #1150). Recorded under the
# plugin:manage permission the mutating routes require.
PLUGIN_INSTALL: Final = "plugin:install"
PLUGIN_REMOVE: Final = "plugin:remove"
PLUGIN_ENABLE: Final = "plugin:enable"
PLUGIN_DISABLE: Final = "plugin:disable"
PLUGIN_UPDATE: Final = "plugin:update"
# Manual side override on an installed plugin (issue #1308).
PLUGIN_SET_SIDE: Final = "plugin:set_side"
# Dependency auto-resolution apply (issue #1309): installs the planned missing
# required deps from Modrinth onto the server. Recorded under plugin:manage.
PLUGIN_RESOLVE: Final = "plugin:resolve"

# Resource pack upload / delete / download (issue #1176). Names the operation,
# not a permission code — upload is gated by server:update in any community,
# delete by uploader-or-admin, download by authenticated. The ``operation``
# column is free text (see module docstring).
RESOURCE_PACK_UPLOAD: Final = "resource_pack:upload"
RESOURCE_PACK_DELETE: Final = "resource_pack:delete"
RESOURCE_PACK_DOWNLOAD: Final = "resource_pack:download"
# Resource pack assignment / unassignment (issue #1177). Gated by server:update
# on the target server; names the operation, not a permission code.
RESOURCE_PACK_ASSIGN: Final = "resource_pack:assign"
RESOURCE_PACK_UNASSIGN: Final = "resource_pack:unassign"

# General-scheduler CRUD (epic #649, issue #1837). Recorded under the
# schedule:manage permission (plus the action's own permission) the mutating
# routes require. (The runner's execution row, ``schedule:run``, lands with the
# runner in issue #1838.)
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
