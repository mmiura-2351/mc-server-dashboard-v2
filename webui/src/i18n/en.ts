// English dictionary (shipped). Japanese (`ja.ts`) is a sibling object with the
// same keys; see WEBUI_SPEC.md Section 7.5.
export const en = {
  "app.title": "MC Dashboard",

  "shell.account": "Account",
  "shell.switchCommunity": "Switch community",
  "shell.noCommunity": "No community",
  "shell.noCommunities": "You are not a member of any community yet.",
  "shell.communitiesError": "Could not load communities.",
  "shell.communitiesRetry": "Retry",
  "shell.language": "Language",
  "shell.language.en": "English",
  "shell.language.ja": "日本語",
  // Storage banner, for platform admins.
  "shell.storageWarn": "Storage is running low: below {percent}% free.",
  "shell.storageLow":
    "Storage is critically low: below {percent}% free. Scheduled backups are skipped.",
  "shell.storageBannerLink": "Open the platform overview",

  // Sidebar navigation (WEBUI_SPEC.md Section 5)
  "nav.community": "Community",
  "nav.dashboard": "Dashboard",
  "nav.createServer": "Create server",
  "nav.settings": "Community settings",
  "nav.admin": "Platform admin",
  "nav.adminOverview": "Overview",
  "nav.adminUsers": "Users",
  "nav.adminCommunities": "Communities",
  "nav.adminWorkers": "Workers",
  "nav.adminVersions": "Versions & JARs",
  "nav.adminAudit": "Global audit",
  "nav.sharedResources": "Shared resources",

  "page.dashboard": "Servers",
  "page.serverCreate": "Create server",
  "page.account": "Account",
  "page.adminOverview": "Platform overview",
  "page.adminUsers": "User management",
  "page.adminCommunities": "Communities",
  "page.adminWorkers": "Workers",
  "page.adminVersions": "Versions & JARs",
  "page.adminAudit": "Global audit log",
  "page.placeholder": "Placeholder page — content arrives in a later phase.",
  "page.notFound": "Page not found",

  // Not-found (404) route: shown for any unmatched URL.
  "notFound.body": "The page you are looking for does not exist or has moved.",
  "notFound.home": "Back to home",

  // No-community empty state: shown on the landing route when the signed-in
  // account belongs to zero communities.
  "noCommunity.title": "No community yet",
  "noCommunity.body":
    "Your account isn't a member of any community yet. Communities scope your servers, members, and settings.",
  "noCommunity.memberHint":
    "Ask a platform administrator to add you to a community.",
  "noCommunity.adminHint":
    "As a platform administrator, you can create the first community.",
  "noCommunity.adminCta": "Create a community",

  // Community-not-found state: shown when a URL `:cid` is not one the signed-in
  // account belongs to (stale bookmark, or a community the user has left). The
  // dashboard and server-create pages derive their community from the URL, so
  // they render this instead of silently falling back to another one.
  "community.notFound.title": "Community not found",
  "community.notFound.body":
    "This community does not exist or you are not a member of it.",

  "auth.toRegister": "No account? Register",
  "auth.toLogin": "Have an account? Sign in",

  // Login / register pages and route guards.
  "auth.loading": "Loading…",
  "auth.fieldUsername": "Username",
  "auth.fieldEmail": "Email",
  "auth.fieldPassword": "Password",
  "login.usernamePlaceholder": "username",
  "login.submit": "Sign in",
  "login.submitting": "Signing in…",
  "login.invalidCredentials": "Invalid username or password.",
  "login.genericError": "Could not sign in. Please try again.",
  "login.sessionExpired": "Your session expired. Please sign in again.",
  "register.usernamePlaceholder": "username",
  "register.emailPlaceholder": "you@example.com",
  "register.confirmPassword": "Confirm password",
  "register.passwordHint":
    "16 characters is always long enough. Must not contain your username or email. Common passwords are rejected.",
  "register.submit": "Create account",
  "register.submitting": "Creating account…",
  "register.success": "Account created. Please sign in.",
  "register.genericError": "Could not create your account. Please try again.",
  "register.registrationDisabled": "Registration is closed.",
  "register.registrationThrottled":
    "Too many registration attempts. Try again later.",
  "register.errPasswordMismatch": "Passwords do not match.",
  // Server-authoritative reason codes (AUTH_API.md 2; users.py register).
  "register.reason.too_short": "Password is too short.",
  "register.reason.too_long_for_bcrypt": "Password is too long.",
  "register.reason.insufficient_complexity":
    "Password is not complex enough; use a longer or more varied password.",
  "register.reason.common_password": "Password is too common.",
  "register.reason.contains_user_info":
    "Password must not contain your username or email.",
  "register.reason.simple_pattern":
    "Password is too simple or a common pattern.",
  "register.reason.username_taken": "That username is already taken.",
  "register.reason.email_taken": "That email is already registered.",
  "register.reason.invalid_username": "That username is not allowed.",
  "register.reason.invalid_email": "Enter a valid email address.",

  // UX primitives (WEBUI_SPEC.md Section 7.4)
  "common.cancel": "Cancel",
  "common.close": "Close",
  // The disclosure that holds the rest of a notice: closed at first.
  "common.details": "Details",
  "common.toastRepeated": "Raised {count} times",
  // The marker on the toast stack for errors its cap dropped: shown, and read
  // out.
  "common.toastMore": "+{count} more",
  "common.toastDropped": "Older errors not shown: {count}",
  // A toast about one server, such as a lifecycle action's: it names the
  // server, since the dashboard acts on several at once.
  "common.toastAboutServer": "{server}: {message}",
  "common.showPassword": "Show password",
  "common.hidePassword": "Hide password",
  "common.resizeColumn": "Drag to resize, double-click to reset",
  "common.chooseFile": "Choose file",
  "common.noFileChosen": "No file chosen",
  // A field error from a 422 validation_error, keyed by the validator's `type`.
  // The API drops `ctx`, so no limit is named.
  "common.fieldError.required": "Enter a value.",
  "common.fieldError.tooShort": "This is empty or too short.",
  "common.fieldError.tooLong": "This is too long.",
  "common.fieldError.tooSmall": "This value is too small.",
  "common.fieldError.tooLarge": "This value is too large.",
  "common.fieldError.badFormat": "This is not in the expected format.",
  "common.fieldError.invalid": "This value is not valid.",
  "common.nameTooLong": "A name can be at most {max} characters.",
  // A 413 with no problem body: a proxy in front of the API refused the body.
  "common.uploadRefusedByProxy":
    "The upload was refused as too large before it reached the dashboard. A proxy in front of the dashboard, such as a tunnel, limits the size of uploads.",
  // A 503 `database_unavailable`, which any request can answer while the API's
  // database is down.
  "common.databaseUnavailable":
    "The dashboard's database is unavailable right now. Please try again shortly.",
  // A 503 `lifecycle_lock_lost`: the operation lost the server's lifecycle
  // lock and stopped before its next write, so retrying is the remedy. Neither
  // the server's Worker nor its host is at fault.
  "common.lifecycleLockLost":
    "The operation was interrupted before it finished. Please try again.",
  // A write the stop's Worker still holds the server for (409 server_assigned),
  // and the reason beside a control held for it. One key on every surface, so a
  // hold can be worded by its cause.
  "common.serverAssigned":
    "The server is still assigned to a Worker. Wait for it to be released, then try again.",
  // A write, start, backup or export of a server whose delete did not finish
  // (409 deletion_incomplete): deleting it again is the only remedy.
  "common.deletionIncomplete":
    "This server's deletion did not finish, so it cannot be changed or started. Delete it again.",
  // A 507 `insufficient_storage`: the API's temporary disk has no room for the
  // upload.
  "common.insufficientStorage":
    "The platform has no temporary disk space left for this, so nothing was stored. Ask a platform administrator to free some space.",
  // The same hold once the Worker refused the final snapshot BUSY or
  // UNAVAILABLE: the server stays held, with no bound, until a retry of the
  // snapshot succeeds. A stop the Worker refused over a leftover records
  // UNAVAILABLE too, so that reason names the stop as well as the save.
  "common.serverHeld.busy":
    "The server's host is still busy with it and has not taken its final save, so the server stays held. The save is retried automatically; wait for it to succeed, then try again.",
  "common.serverHeld.unavailable":
    "The server's host could not complete the stop and its final save, so the server stays held. This is retried automatically; wait for it to succeed, then try again.",

  // `{loaded}`/`{total}` are humanized byte sizes; `{percent}` is an integer;
  // `{seconds}` is the elapsed seconds.
  "upload.label": "Uploading",
  "upload.bytes": "{loaded} / {total}",
  "upload.percent": "{percent}%",
  "upload.elapsed": "{seconds}s elapsed",

  // Account page (WEBUI_SPEC.md 6.11).
  "account.subtitle": "Your profile, security, and memberships.",
  "account.signOut": "Sign out",
  "account.loading": "Loading…",
  "account.loadError": "Could not load your account. Try refreshing.",

  "account.profile.heading": "Profile",
  "account.profile.username": "Username",
  "account.profile.email": "Email",
  "account.profile.save": "Save profile",
  "account.profile.saved": "Profile updated.",

  "account.password.heading": "Password",
  "account.password.current": "Current password",
  "account.password.new": "New password",
  "account.password.confirm": "Confirm new password",
  "account.password.change": "Change password",
  "account.password.changed": "Password changed.",
  "account.password.mismatch": "The new passwords do not match.",
  "account.password.hint":
    "16 characters is always long enough. Avoid your username, email, or simple patterns.",

  "account.memberships.heading": "Memberships",
  "account.memberships.community": "Community",
  "account.memberships.none": "You are not a member of any community yet.",
  "account.memberships.loadError":
    "Could not load your memberships. Try refreshing.",

  "account.delete.heading": "Danger zone",
  "account.delete.label": "Delete account",
  "account.delete.desc":
    "Removes your account and all memberships. Communities you own must be transferred or deleted first.",
  "account.delete.open": "Delete…",
  "account.delete.dialogTitle": "Delete your account",
  "account.delete.dialogBody":
    "This permanently deletes your account. This cannot be undone. Type your username and enter your password to confirm.",
  "account.delete.confirm": "Delete account",
  "account.delete.prompt": "Type your username to enable deletion",
  "account.delete.password": "Confirm your password",

  // API reason codes (RFC 9457 `reason`) surfaced inline / via toast.
  "account.error.username_taken": "That username is already taken.",
  "account.error.email_taken": "That email is already in use.",
  "account.error.invalid_username": "That username is not valid.",
  "account.error.invalid_email": "That email is not valid.",
  "account.error.invalid_credentials": "Your current password is incorrect.",
  "account.error.too_short": "Password is too short.",
  "account.error.too_long": "Password is too long.",
  "account.error.too_long_for_bcrypt": "Password is too long.",
  "account.error.insufficient_complexity":
    "Password is too simple — mix character types or make it longer.",
  "account.error.common_password": "That password is too common.",
  "account.error.contains_user_info":
    "Password must not contain your username or email.",
  "account.error.simple_pattern":
    "Avoid repeated characters or sequential runs.",
  "account.error.owns_community":
    "Transfer or delete the communities you own before deleting your account.",
  "account.error.last_platform_admin":
    "You are the last platform admin and cannot delete your account.",
  "account.error.generic": "Something went wrong. Please try again.",

  // Dashboard server cards (WEBUI_SPEC.md 6.2).
  "dashboard.subtitle": "Servers in this community.",
  "dashboard.loading": "Loading servers…",
  "dashboard.loadError": "Could not load servers. Try refreshing.",
  "dashboard.noRead":
    "You do not have permission to view this community's servers.",
  "dashboard.empty": "No servers yet.",
  "dashboard.emptyHint": "Create your first server to get started.",
  "dashboard.emptyHintNoCreate":
    "Servers appear here once someone with permission to create them adds one.",
  "dashboard.createServer": "Create server",
  "dashboard.noWorker": "no host assigned",
  "dashboard.start": "Start",
  "dashboard.startCrashed": "Restart",
  "dashboard.stop": "Stop",
  "dashboard.restart": "Restart",

  // A server's lifecycle controls on the dashboard, each named for its server
  // so that a list of them can be told apart (WEBUI_SPEC.md 6.2).
  "dashboard.startServer": "Start {name}",
  "dashboard.startCrashedServer": "Restart {name}",
  "dashboard.stopServer": "Stop {name}",
  "dashboard.restartServer": "Restart {name}",
  "dashboard.moreActions": "More actions for {name}",

  "dashboard.view.label": "Server list view",
  "dashboard.view.cards": "Cards",
  "dashboard.view.table": "Table",
  "dashboard.col.name": "Name",
  "dashboard.col.state": "State",
  "dashboard.col.type": "Type / version",
  "dashboard.col.port": "Port",
  "dashboard.col.address": "Address",
  "dashboard.col.worker": "Host",
  "dashboard.col.actions": "Actions",
  "dashboard.state.starting": "starting",
  "dashboard.state.running": "running",
  "dashboard.state.stopping": "stopping",
  "dashboard.state.stopped": "stopped",
  "dashboard.state.restarting": "restarting",
  "dashboard.state.crashed": "crashed",
  "dashboard.state.unknown": "unknown",
  "dashboard.actionFailed": "Could not complete that action. Please try again.",
  // A start, stop or restart no answer came back for: the API runs it to its end.
  "dashboard.lifecycle.noAnswer":
    "No answer came back, so the action may still be running: a start, stop or restart can take many minutes. Check the server's state before you try again.",
  // A lifecycle race (WEBUI_SPEC.md 7.4).
  "dashboard.stateChanged": "State changed — refreshed.",
  // 409 reasons of a failed start: specific, actionable causes rather than the
  // generic state-changed toast.
  "dashboard.lifecycle.portConflict":
    "Could not start: a port is already in use.",
  "dashboard.lifecycle.imageMissing":
    "Could not start: the server's files are not ready. Try again shortly.",
  // 409 server_properties_unreadable, on a start or a restart's relaunch: a
  // symlinked, special or oversized server.properties.
  "dashboard.lifecycle.serverPropertiesUnreadable":
    "Could not start: server.properties is not a regular file (for example, a symbolic link) or is over 4 MiB. With the server stopped, restore a regular one, for example with a backup taken before it was replaced, then start it again.",
  // 409 worker_busy / server_busy: another operation holds the server, so this
  // one was refused without being applied. It clears on its own once that
  // operation finishes, so the only remedy is to retry.
  "dashboard.lifecycle.busy":
    "Another operation on this server is in progress. Please wait a moment and try again.",
  // 409 command_expired: the command waited on the host, behind other work,
  // past its budget, and the host never ran it, so a retry is safe. Not
  // commandFailed: nothing was half-done, so there is no state to check. A
  // restart leaves nothing pending. A stop keeps its intent, which the system
  // replays on its own after a short grace, and a retry replays it at once. A
  // start stays pending, so it has startExpired below.
  "dashboard.lifecycle.commandExpired":
    "Not applied: the server host was busy with other work and did not get to it in time. Try again.",
  // 409 command_failed: the host took the command and could not apply it, for a
  // cause it did not classify. Whether the server moved depends on the verb (a
  // failed restart can leave it down), and a retry is not known to help, so the
  // toast points at the server's state rather than promising one.
  "dashboard.lifecycle.commandFailed":
    "The server host could not carry out that action. Check the server's current state before trying again.",
  // 409 command_failed / worker_busy on stop, and command_failed or
  // server_not_running on restart: the API committed the intent before
  // dispatching, so the failure leaves it pending rather than undone. These
  // name what is still going to happen instead of asking the operator to work
  // it out. The restart string covers both of its reasons: a restart the Worker
  // could not carry out and one it refused because it was running nothing leave
  // the same thing behind — desired_state=running.
  "dashboard.lifecycle.stopPending":
    "Could not stop the server: it is still running. The system will keep trying to stop it.",
  "dashboard.lifecycle.restartPending":
    "Could not restart the server: it may be stopped for now. The system will bring it back automatically.",
  // 409 worker_busy on start, whether the start or its hydrate was refused: it
  // is left pending for the reconciler, so a retry would answer
  // invalid_transition. The copy promises a retry, not that the start will
  // succeed, and names the stop the controls offer there to cancel it.
  "dashboard.lifecycle.startPending":
    "Could not start the server right now: another operation on it is still in progress. The start stays pending, and the system will retry it on that host automatically. To cancel it, stop the server.",
  // 409 invalid_transition on start: the server is already desired-running, so
  // a retry after being told the start is pending gets this instead of the
  // contradictory generic state-changed toast.
  "dashboard.lifecycle.startAlreadyRunning":
    "The server is already running or starting up, so there is nothing to start.",
  // 409 command_expired on start: the start or its hydrate waited on the host
  // past its budget, and the start stays pending on that host for the
  // reconciler, so a retry would answer invalid_transition. The controls offer
  // Stop on such a server, whether it reads unknown or stopped.
  "dashboard.lifecycle.startExpired":
    "Not started yet: the server host was busy with other work and did not get to the start in time. The start stays pending, and the system will retry it on that host automatically. To cancel it, stop the server.",
  // 503 worker_unavailable on start: the host did not answer in time, or
  // answered that its container backend did not cooperate. Either way the start
  // stays pending on that host, as above. A hydrate this API could not send for
  // want of its data-plane settings arrives the same way and was undone, so the
  // copy says when starting again is right.
  "dashboard.lifecycle.startUnconfirmed":
    "The server host did not confirm the start. The start normally stays pending, and the system retries it on that host automatically. To cancel it, stop the server. If Start is available again instead, nothing was started: start it again.",
  // The same 503 from a host the API names not_connected. A start whose host
  // was gone before its hydrate was sent was undone; one whose host dropped
  // while it waited stays pending until the host is back, and reads unknown, so
  // Stop is offered. The client cannot tell the two apart, so the copy covers
  // both.
  "dashboard.lifecycle.startWorkerOffline":
    "The server host is not reachable. If Start is available again, nothing was started: start the server again. Otherwise the start stays pending until the host reconnects: wait for it, or stop the server to cancel the start.",
  // 409 final_snapshot_refused on stop: a stop of a server held by a refused
  // final snapshot retried it, and the Worker refused it again. The server
  // stays held and the API keeps retrying; the release without the snapshot is
  // the way out.
  "dashboard.lifecycle.finalSnapshotRefused":
    "The server's host refused the final save again, so the server stays held. The save is retried automatically. To free the server without it, use “Release without saving…” on the server's page.",
  // 409 creation_incomplete on start: the server's creation did not finish, and
  // no retry clears that.
  "dashboard.lifecycle.creationIncomplete":
    "This server's creation did not finish, so it cannot be started. Delete it and create or import it again.",
  // 409 member_name_refused on start: the stored files hold a folder or path
  // the host could not save again, so it refused to load them. No retry clears
  // it.
  "dashboard.lifecycle.memberNameRefused":
    "Could not start: the server's files have a folder nested deeper than 128 folders or a path longer than 847 bytes, which the server host cannot save. With the server stopped, delete or move that folder in the Files tab, then start it again.",
  // 409 launch_file_is_a_directory on start or restart: the launch could not
  // write a player-group file because a folder is at its name. No retry clears
  // it. A failed start is undone, but a restart leaves the start pending and
  // retried, so the copy names Stop where the controls offer it. On object
  // storage an empty folder is gone once the stop's final save is stored, so
  // the Files tab may not show it, and starting again then works.
  "dashboard.lifecycle.launchFileIsADirectory":
    "Could not start: the server's ops.json or whitelist.json is a folder, so a change to its player groups could not be written into it.\nIf Stop is available, stop the server first. Then delete that folder in the Files tab and start the server again. If the Files tab does not show the folder, just start the server again.",
  // 409 working_set_torn on start or restart: a region check found the world on
  // the host damaged, and no retry clears it until a platform administrator has
  // recovered the world (STORAGE.md Section 4.7). A start is refused this way
  // during that recovery too, after the world has left the host, so the text
  // does not say where the world is now.
  "dashboard.lifecycle.workingSetTorn":
    "Could not start: a region check found damaged region files in the server's world. The server cannot start until a platform administrator has recovered the world.",
  // 409 pinned_worker_unavailable on start, one per worker_state: a platform
  // admin pinned the server to one Worker, which cannot take it, and no other
  // Worker is tried. The server stays stopped. Members cannot see the fleet, so
  // the copy names the host's state and who can change the choice.
  "dashboard.lifecycle.pinnedWorkerNotConnected":
    "Could not start: this server runs only on the server host chosen for it, and that host is not connected. The server was not started. Start it again once the host is back, or ask a platform administrator to change the choice.",
  "dashboard.lifecycle.pinnedWorkerDraining":
    "Could not start: this server runs only on the server host chosen for it, and that host is being drained, so it takes no servers. The server was not started. Ask a platform administrator to end the drain or change the choice.",
  "dashboard.lifecycle.pinnedWorkerFull":
    "Could not start: this server runs only on the server host chosen for it, which already runs as many servers as it takes or has too little memory free for this server's memory limit. Ask a platform administrator to change the choice.",
  // 409 failed_stop_orphan: the host could not confirm an earlier stop, so the
  // server's process may still be running — it never went down. The host ends
  // it on its own (it probes the process and retries the stop while it is
  // alive), so the message names the condition and says the work is already
  // under way.
  "dashboard.lifecycle.failedStopOrphan":
    "The server's previous stop did not finish, so its process may still be running. The system is shutting it down automatically; wait a moment and try again.",
  // 503 reasons.
  "dashboard.lifecycle.noEligibleWorker":
    "No server host is available right now. If the system just restarted, wait a moment and try again.",
  // 503 no_eligible_worker, for the worker_states whose remedy is not to wait.
  "dashboard.lifecycle.noWorkerDraining":
    "Could not start: the connected server hosts are being drained, so they take no servers. The server was not started. Ask a platform administrator to end a drain.",
  "dashboard.lifecycle.noWorkerAtServerCap":
    "Could not start: every available server host already runs as many servers as it takes. The server was not started. Stop another server, or ask a platform administrator to add a host.",
  "dashboard.lifecycle.noWorkerInsufficientMemory":
    "Could not start: no server host has enough free memory for this server's memory limit. The server was not started. Lower the memory limit in its settings, stop another server, or ask a platform administrator to add a host.",
  "dashboard.lifecycle.workerUnavailable":
    "Could not reach the server host. Please wait a moment and try again.",
  "dashboard.lifecycle.jarUnavailable":
    "Could not prepare the server files. Please wait a moment and try again.",
  // 503 storage_unavailable / seed_failed on start: the server's files were
  // not ready before the start set the server to run, so nothing was started. Not the host's fault; a
  // retry repeats the step.
  "dashboard.lifecycle.storageUnavailable":
    "Could not start: the storage that holds the server's files is unavailable right now, so nothing was started. Try again shortly. If it keeps failing, ask a platform administrator to check the storage.",
  "dashboard.lifecycle.seedFailed":
    "Could not start: the server's files could not be brought up to date, so nothing was started. Try again shortly. If it keeps failing, ask a platform administrator to check the storage.",
  // 503 bedrock_port_range_exhausted on start: an interrupted restore brought
  // Geyser back, and every Bedrock port is in use.
  "dashboard.lifecycle.noBedrockPort":
    "Could not start: this server has Geyser, and no Bedrock port is free for it, so nothing was started. Remove Geyser from a server that does not need it, or ask a platform administrator to add Bedrock ports.",
  // 503 worker_unavailable on stop / restart: the dispatch timed out or its
  // session dropped AFTER the intent was committed, so nothing was undone and
  // the outcome is simply unknown (a graceful stop can outlive the dispatch
  // deadline). The Worker can also answer UNAVAILABLE itself, when its
  // container backend did not cooperate. A start answered either way stays
  // pending, so it has startUnconfirmed above. Distinct from the *Pending pair
  // above, which can say the server did not move; these can only say the result
  // is unconfirmed. What still stands differs by verb: the stop intent is
  // re-driven (the reconciler keeps retrying it), while restart keeps only
  // desired=running — an undelivered restart is never re-sent, and the
  // reconciler starts the server only if it does end up down and only while its
  // Worker is connected, which is why that string is conditional rather than a
  // promise to bring it back.
  "dashboard.lifecycle.stopUnconfirmed":
    "Could not reach the server host to confirm the stop. The server may already be shutting down; the stop still stands and the system will keep trying.",
  "dashboard.lifecycle.restartUnconfirmed":
    "Could not reach the server host to confirm the restart. The server may already be coming back; if it stays down, the system will start it again automatically as long as the host stays connected.",
  // 503 worker_unavailable on stop / restart from a Worker the API names
  // not_connected. The reconciler sends such a server nothing until its Worker
  // returns. It releases a stopped one once its grace lapses, which stops
  // nothing on the host, and a restart is never re-sent. The way out is the
  // manual move of CONFIGURATION.md 5.6 (stop, stop again, start), which is
  // safe only once the old host is known to be down, since nothing fences an
  // instance still alive there. The copy carries the steps and the precondition
  // itself: not every reader has the repository docs.
  "dashboard.lifecycle.stopWorkerOffline":
    "The server host is not reachable. The stop still stands: if the host comes back in time, the system resumes the stop, and stopping again once it is back does that at once.\nIf the host is down for good, stop again to release the server without a final snapshot, then start it to move it to another host. While a save from the host is still being stored, wait for it first.\nDo this only once you know the old host is down; otherwise the same world may run on two hosts.",
  // The same 503 for a stop of a server held by a refused final snapshot, or by
  // a stop the Worker refused over a leftover: the stop releases nothing, so
  // "stop again to release" is wrong there. The copy names what does release it
  // instead.
  "dashboard.lifecycle.stopHeldWorkerOffline":
    "The server host is not reachable, and the server stays held: the host refused the stop or its final save, so stopping again releases nothing.\nIt is released when the host comes back and the stop completes there, or without the save once the host has been away for the full reconcile wait (about 11 minutes by default).\nSomeone allowed to stop it can also release it without saving.",
  "dashboard.lifecycle.restartWorkerOffline":
    "The server host is not reachable, so the system cannot restart the server. Restart it again once the host is back.\nTo move it to another host instead, stop it, stop it again, then start it. Do this only once you know the old host is down; otherwise the same world may run on two hosts.",
  // 503 worker_not_yet_reconnected on stop: the second stop of the move above,
  // right after an API restart, while the Worker has not re-registered. It
  // released nothing, since the host may come back with the server running; a
  // stop once the reconcile wait since the restart has passed releases it.
  "dashboard.lifecycle.stopWorkerNotYetReconnected":
    "The server host has not reconnected since the system restarted, so the stop released nothing. The host may still come back with the server running, and the system then resumes the stop.\nIf the host does not come back, stop again once the system has been up for the full reconcile wait (about 11 minutes by default) to release the server without a final snapshot.\nMove it to another host only once you know the old host is down.",
  // Live-status degraded indicator: WS down, polling fallback (WEBUI_SPEC.md
  // 6.2 / 7.2).
  "dashboard.liveDegraded": "Reconnecting — updates may lag",
  // Copy feedback of the clickable join hostname (ServerAddressBadges, shared
  // by the dashboard and the server detail header).
  "dashboard.copiedJoinHostname": "Copied!",
  // Bedrock address:port badge: shown alongside the Java join-hostname badge
  // when the server holds a bedrock_port.
  "dashboard.bedrockLabel": "Bedrock",
  "dashboard.copiedBedrockAddress": "Copied!",
  // Badge tooltip: the copy action yields the host only; Bedrock's "Add Server"
  // screen has a separate Port field, so the port is not part of the copied value.
  "dashboard.bedrockAddressCopyTitle":
    "Copy address — enter port {port} in the separate Port field",
  "dashboard.filter.search": "Search by name…",
  "dashboard.filter.state": "Filter by state",
  // State filter dropdown: short trigger label, clear action, and the four
  // semantic buckets.
  "dashboard.filter.stateLabel": "State",
  // Accessible name for the state trigger when buckets are selected; the count
  // badge itself is aria-hidden, so this is how the number reaches AT.
  "dashboard.filter.stateCount": "Filter by state ({count} selected)",
  "dashboard.filter.clear": "Clear",
  "dashboard.filter.bucket.running": "Running",
  "dashboard.filter.bucket.stopped": "Stopped",
  "dashboard.filter.bucket.crashed": "Crashed",
  "dashboard.filter.bucket.other": "Other",
  "dashboard.filter.noMatch": "No servers match the current filters.",
  "dashboard.sort.label": "Sort",
  "dashboard.sort.name": "Name",
  "dashboard.sort.state": "State",
  "dashboard.sort.type": "Type",

  // Server detail page (WEBUI_SPEC.md 6.4 / 6.9).
  "serverDetail.loading": "Loading server…",
  "serverDetail.loadError": "Could not load this server. Try refreshing.",
  "serverDetail.noRead": "You do not have permission to view this server.",
  "serverDetail.notFound.title": "Server not found",
  "serverDetail.notFound.body":
    "This server does not exist or you are not a member of its community.",
  "serverDetail.breadcrumb": "Servers",
  "serverDetail.crashDetail": "Crash reason:",
  "serverDetail.crashBanner.guidance":
    "The server has crashed. Click Restart to try again, or check the console for details.",
  // A crash under a running intent: the API refuses start and restart there,
  // and the reconciler restarts the server on its own. No delay is named, since
  // the grace is configurable.
  "serverDetail.crashBanner.autoRestart":
    "The server has crashed. The system will restart it automatically, or you can stop it instead. Check the console for details.",
  // A crash the next attempt would repeat: the reconciler does not restart it,
  // so the operator stops, fixes and starts the server.
  "serverDetail.crashBanner.noAutoRestart":
    "The server has crashed and will not be restarted automatically, because the next attempt would fail the same way. Stop it, fix the cause, then start it again. Check the console for details.",
  "serverDetail.crashBanner.viewConsole": "View Console",
  // Forge install diagnostics: the explanation of a crash the Worker
  // classified, and the install-log viewer the crash banner offers for it.
  // `{loader}` is the server's loader, Forge or NeoForge.
  "serverDetail.crashReason.forgeInstallOutOfMemory":
    "The {loader} installer ran out of memory. Stop the server, raise its memory limit in Settings, then start it again.",
  "serverDetail.crashReason.forgeInstallJavaIncompatible.lead":
    "The {loader} installer cannot run on the Java version this server's Minecraft version selects: it is older than this {loader} build needs. Restarting will not help.",
  "serverDetail.crashReason.forgeInstallJavaIncompatible.askAdmin":
    "Ask a platform administrator to check the Java image configured for this Minecraft version.",
  "serverDetail.crashReason.forgeInstallJavaIncompatible.recreate":
    "Or recreate the server with a different Minecraft or {loader} version.",
  // A crash of the server process the Worker classified. The Java the server
  // needs, when it said, is in the crash reason shown above.
  "serverDetail.crashReason.javaIncompatible.lead":
    "The server cannot run on the Java version this server's Minecraft version selects: it needs a newer Java.",
  "serverDetail.crashReason.javaIncompatible.askAdmin":
    "Stop the server and ask a platform administrator to check the Java image configured for this Minecraft version.",
  "serverDetail.crashReason.javaIncompatible.version":
    "The crash reason above names the version when the server reported it.",
  "serverDetail.crashReason.outOfMemory":
    "The server ran out of memory and was stopped by the system. To keep this from happening again, stop the server, raise its memory limit in Settings, then start it again.",
  "serverDetail.installLog.view": "View install log",
  "serverDetail.installLog.hide": "Hide install log",
  "serverDetail.installLog.label": "{loader} install log",
  "serverDetail.installLog.loading": "Loading the install log…",
  "serverDetail.installLog.truncated":
    "Showing the last {count} lines. The full log is logs/forge-install.log in the Files tab.",
  "serverDetail.installLog.missing":
    "No install log was found (logs/forge-install.log).",
  "serverDetail.installLog.unsettled":
    "The install log can be read once the server is stopped. Stop the server, then open it again.",
  "serverDetail.installLog.tooLarge":
    "The install log is too large to show here. Download logs/forge-install.log from the Files tab.",
  "serverDetail.installLog.error": "Could not load the install log.",
  "serverDetail.installLog.stale": "The log below is the copy loaded earlier.",
  "serverDetail.converging": "applying…",
  "serverDetail.noWorker": "no host assigned",
  "serverDetail.worker": "Host",
  "serverDetail.noPort": "no port",
  // Tabs (WEBUI_SPEC.md 6.4–6.9).
  "serverDetail.tab.overview": "Overview",
  "serverDetail.tab.console": "Console",
  "serverDetail.tab.files": "Files",
  "serverDetail.tab.backups": "Backups",
  "serverDetail.tab.schedules": "Schedules",
  "serverDetail.tab.players": "Players",
  "serverDetail.tab.settings": "Settings",
  // Overview live metrics strip + log tail (WEBUI_SPEC.md 6.4).
  "serverDetail.metric.cpu": "CPU",
  "serverDetail.metric.memory": "Memory",
  "serverDetail.metric.players": "Players",
  "serverDetail.metric.cores": "cores",
  "serverDetail.metric.mib": "MiB",
  // Before the first metrics frame arrives, vs. no stream while not running.
  "serverDetail.metric.collecting": "Collecting…",
  "serverDetail.metric.idle": "No metrics while stopped",
  // Overview online players card (WEBUI_SPEC.md 6.4).
  "serverDetail.online.heading": "Online players",
  "serverDetail.online.none": "No players online",
  "serverDetail.online.more": "+{count} more",
  "serverDetail.online.namesUnknown":
    "{count} online. The server did not report their names.",
  "serverDetail.logTailHeading": "Recent log",
  "serverDetail.openConsole": "Open Console",
  "serverDetail.logTailEmpty": "No log output yet.",
  // Inline divider where the client fell behind and missed events
  // (WEBUI_SPEC.md 7.2).
  "serverDetail.missedEvents": "— missed events —",
  // Console tab (WEBUI_SPEC.md 6.5).
  "serverDetail.console.follow": "Follow",
  "serverDetail.console.filter": "Filter…",
  "serverDetail.console.clear": "Clear",
  "serverDetail.console.send": "Send",
  "serverDetail.console.commandPlaceholder": "Type a command…",
  "serverDetail.console.notRunning":
    "Commands are available only while the server is running.",
  "serverDetail.console.tooLong":
    "Commands are limited to {max} bytes; this one is {size}. Shorten it to send it.",
  "serverDetail.commandFailed": "Command failed.",
  // Console command failures by cause; see serverConsoleErrorPresentation.ts
  // for what each reason means.
  "serverDetail.console.error.workerUnavailable":
    "Could not reach the server host, so it is unknown whether the command ran. Check the console output before sending it again.",
  "serverDetail.console.error.notRunning":
    "Command not sent: the server is not running. Start it before sending commands.",
  "serverDetail.console.error.failedStopOrphan":
    "Command not sent: the server's previous stop did not finish, so its process may still be running. The system is shutting it down automatically.",
  "serverDetail.console.error.commandDropped":
    "The server closed its console connection (RCON) without answering, so it is unknown whether the command ran. Check the console output and the server's state before retrying. If it did not run, shorten it: some networks drop long commands.",
  "serverDetail.console.error.serverPropertiesUnreadable":
    "Command not sent: server.properties is not a regular file (a symbolic link, say) or is over 4 MiB, so the console connection (RCON) cannot open. Stop the server and restore a regular one, for example with a backup from before it changed.",
  "serverDetail.console.error.commandExpired":
    "Command not run: the server host was busy with other work and did not get to it in time. Send it again.",
  "serverDetail.console.error.rconFailed":
    "The server's console connection (RCON) failed, so the command may not have run. Check the console output before sending it again.",
  "serverDetail.start": "Start",
  "serverDetail.startAwaitsRelease":
    "Waiting for the stop to finish and release the server…",
  "serverDetail.startCrashed": "Restart",
  "serverDetail.stop": "Stop",
  "serverDetail.stopGraceful": "Stop (graceful)",
  "serverDetail.stopForce": "Force stop",
  "serverDetail.forceStop.dialogTitle": "Force stop server?",
  "serverDetail.forceStop.dialogBody.lead":
    "Unsaved data (chunks, player progress) may be lost.",
  "serverDetail.forceStop.dialogBody.skips":
    "Force stop skips the save and the console stop command.",
  "serverDetail.forceStop.dialogBody.kill":
    "It tells the server process to shut down, and kills it if it has not exited within about 30 seconds.",
  "serverDetail.forceStop.confirm": "Force Stop",
  // A stop's Worker refused the final snapshot BUSY or UNAVAILABLE and holds
  // the server until a retry succeeds: the notice in place of the release wait
  // above, by refusal. A stop the Worker refused over a leftover records
  // UNAVAILABLE too, so that notice names the stop as well as the save.
  "serverDetail.held.busy":
    "The server's host is still busy with this server, so it has not taken the final save. The save is retried automatically. Until it succeeds, the server cannot be started, edited, backed up or deleted.",
  "serverDetail.held.unavailable":
    "The server's host could not complete the stop and its final save. This is retried automatically. Until it succeeds, the server cannot be started, edited, backed up or deleted.",
  // The last stop was released without its final snapshot. {reason} is one of
  // the lines below; {worker} is the host's short id. The API takes the notice
  // down, so it says what does. The host's failed answer does not prove the
  // save failed: storage may still have taken the upload, so neither the title
  // nor a reason says so.
  "serverDetail.snapshotFailed.title": "The final save could not be confirmed",
  "serverDetail.snapshotFailed.body.lead":
    "When this server last stopped, its latest world could not be confirmed as saved. Reason: {reason}.",
  "serverDetail.snapshotFailed.body.files":
    "Host {worker} still holds the latest files.",
  "serverDetail.snapshotFailed.body.otherHost":
    "Changes since the last snapshot are lost if the server starts on another host.",
  // The delete packs the stored world and then has the host remove its copy.
  "serverDetail.snapshotFailed.body.delete":
    "Deleting the server also loses the changes since the last snapshot.",
  "serverDetail.snapshotFailed.body.clears":
    "This notice clears once the server runs again or a snapshot of it succeeds.",
  // What becomes of the changes since the last snapshot when the server starts
  // on the host that holds them: the notice above and the release dialog below
  // both name it.
  "serverDetail.unsavedChanges.sameHost":
    "If it starts on the same host, they are replaced when its files were edited or restored first, or when a player-group change made since the last start is not yet written to its files.",
  "serverDetail.unsavedChanges.damagedFiles":
    "If that host finds the files damaged, it keeps them and does not start the server until a platform administrator has recovered the world.",
  "serverDetail.snapshotFailed.reason.transferFailed":
    "the host could not confirm that the save reached storage (transfer_failed)",
  "serverDetail.snapshotFailed.reason.notConnected":
    "the host was not connected, so the save was not taken (not_connected)",
  "serverDetail.snapshotFailed.reason.notSent":
    "the dashboard is not configured to ask the host for the save (not_sent)",
  "serverDetail.snapshotFailed.reason.other": "the host answered {status}",
  // A stop still held whose final snapshot keeps meeting the end of the host's
  // session: the server stays with that host, so it says what to check and what
  // giving up the save takes. {worker} is the host's short id.
  "serverDetail.snapshotFailed.sessionEnded.title":
    "The final save keeps failing",
  "serverDetail.snapshotFailed.sessionEnded.body.lead":
    "Host {worker} keeps losing its connection during this server's final save, so the latest world is not saved yet. Until a save succeeds, the server cannot be started, edited, backed up or deleted.",
  "serverDetail.snapshotFailed.sessionEnded.body.action":
    "Check host {worker}. The save is retried while the host is connected, and stopping the server again retries it at once.",
  "serverDetail.snapshotFailed.sessionEnded.body.files":
    "Host {worker} still holds the latest files, and the server stays with it.",
  "serverDetail.snapshotFailed.sessionEnded.body.offlineWait":
    "If the host is taken offline, the server is released without the save once the host has been away for the reconcile wait (about 11 minutes by default).",
  "serverDetail.snapshotFailed.sessionEnded.body.offlineStop":
    "With the host offline, stopping the server again releases it without the save instead, once the dashboard has finished storing what the host already sent.",
  "serverDetail.snapshotFailed.sessionEnded.body.clears":
    "This notice clears once a save succeeds or the server is released.",
  // The data plane refused the server's last snapshot because the host's world
  // lost some region files the saved copy has. The recovery is STORAGE.md
  // Section 4.5's; the page lists the names below the body. The API takes the
  // notice down, so it says what does.
  "serverDetail.workingSet.incomplete.title":
    "Snapshots are refused: region files are missing",
  "serverDetail.workingSet.incomplete.body.lead":
    "The latest snapshot of this server was not saved: the world on its host is missing region files that the saved copy has, listed below. Each snapshot is refused until this is resolved.",
  "serverDetail.workingSet.incomplete.body.recover":
    "To recover, stop the server. Then restore a backup if the files were lost by accident, or delete the same files in the Files tab if you removed them on purpose.",
  "serverDetail.workingSet.incomplete.body.loss":
    "The next start then loads the saved copy, so changes since the last successful snapshot are lost.",
  "serverDetail.workingSet.incomplete.body.why":
    "Saving the world as it is would lose those parts of it. The saved copy is unchanged.",
  "serverDetail.workingSet.incomplete.body.clears":
    "This notice clears once a snapshot succeeds.",
  "serverDetail.workingSet.incomplete.truncated":
    "The list is shortened: more files are missing than it shows.",
  // The last snapshot was refused because a region check found damaged region
  // files in the host's world: the Worker's before it packs, or the data
  // plane's. Once the server is stopped, its host refuses to start it or to
  // replace its world until a platform administrator has recovered the world
  // (STORAGE.md Sections 4.7 and 8). The notice stays after that until a
  // snapshot succeeds, also once the server runs again, so the text says only
  // what holds both before and after the recovery.
  "serverDetail.workingSet.corrupt.title":
    "The latest snapshot was refused: region files were damaged",
  "serverDetail.workingSet.corrupt.body.lead":
    "The latest snapshot of this server was not saved, because a region check found damaged region files in its world. Snapshots of a world with damaged region files are refused.",
  "serverDetail.workingSet.corrupt.body.recover":
    "If the world has not been recovered yet, stop the server: a platform administrator then recovers the world, after which the server can start again.",
  "serverDetail.workingSet.corrupt.body.clears":
    "This notice clears once a snapshot succeeds, so it can still show after the world is recovered.",
  // A region check on a host found damaged region files in the server's world
  // at rest. No start is sent to any host until a platform administrator has
  // recovered the world (STORAGE.md Section 4.7) and cleared the hold, which
  // takes the notice down. The notice shows during that recovery too, after the
  // world has left the host, so the text does not say where the world is now or
  // that it is damaged now.
  "serverDetail.workingSetTorn.title":
    "Cannot start: the world was found damaged",
  "serverDetail.workingSetTorn.body.lead":
    "A region check found damaged region files in this server's world on host {worker}. The server cannot be started on any host until a platform administrator has recovered the world.",
  "serverDetail.workingSetTorn.body.clears":
    "This notice clears once a platform administrator clears the hold.",
  // A server whose creation has not finished. Another client can read the flag
  // while the creation is still running, so the banner covers that too. The
  // lead and the action are also Start's reason (on the dashboard, its
  // description and tooltip), and both Exports'.
  "serverDetail.creationIncomplete.title": "Creation did not finish",
  "serverDetail.creationIncomplete.body.lead":
    "This server's creation or import failed, was interrupted, or is still running. Until it finishes, the server cannot be started or exported.",
  "serverDetail.creationIncomplete.body.action":
    "If this does not clear shortly, delete the server and create or import it again.",
  "serverDetail.creationIncomplete.body.files":
    "Until then, its files may be incomplete, and each scheduled start of it is recorded as a failure.",
  // The release of a held server without its final snapshot. Its own dialog,
  // never the force-stop one: it names what the release gives up (WEBUI_SPEC.md
  // 2.3).
  "serverDetail.release.button": "Release without saving…",
  "serverDetail.release.dialogTitle":
    "Release this server without its final save?",
  "serverDetail.release.dialogBody.lead":
    "This cannot be undone. The host has not saved this server's latest world, so changes since the last snapshot can be lost.",
  "serverDetail.release.dialogBody.otherHost":
    "If the server next starts on another host, those changes are gone. A copy may still be running on the old host, so the same world could run twice.",
  "serverDetail.release.confirm": "Release without saving",
  // 409 invalid_transition: neither a refusal nor session ends hold the server
  // any more.
  "serverDetail.release.error.notHeld":
    "The server is no longer held for a final save that was refused or keeps failing, so nothing was released. Its final save may have succeeded in the meantime.",
  // 409 transition_conflict: a stop or a final snapshot of it is in flight.
  "serverDetail.release.error.inFlight":
    "A stop or a final save of this server is still in progress, so nothing was released. Wait a moment and try again.",
  "serverDetail.restart": "Restart",
  "serverDetail.export": "Export",
  "serverDetail.delete": "Delete",
  "serverDetail.settings.general": "General",
  "serverDetail.settings.name": "Server name",
  "serverDetail.settings.nameTooLong":
    "A server name can be at most {max} characters.",
  "serverDetail.settings.gamePort": "Game port",
  "serverDetail.settings.config": "Config overrides",
  "serverDetail.settings.configKey": "Key",
  "serverDetail.settings.configValue": "Value",
  "serverDetail.settings.configAdd": "Add override",
  "serverDetail.settings.configRemove": "Remove",
  // The overrides hint, shown as a list.
  "serverDetail.settings.configHintTyped":
    "Values are saved as typed, without spaces around them (motd and level-name keep theirs).",
  "serverDetail.settings.configHintWritten":
    "Saving a change here while the server is stopped writes every value into server.properties, over what the file holds for the same key.",
  "serverDetail.settings.configHintManaged":
    "The platform manages the port, RCON and resource pack keys, so they cannot be set here.",
  // Per-server memory limit. A blank field saves no limit of its own: it runs
  // under the operator's max when one is set, and with no limit otherwise,
  // whatever the operator default (that applies only at create). The
  // placeholder, hint and range error say which.
  "serverDetail.settings.memoryLimit": "Memory limit (MiB)",
  "serverDetail.settings.memoryLimitPlaceholderNoLimit": "No limit",
  "serverDetail.settings.memoryLimitHintNoLimit":
    "Maximum memory for this server, in MiB. Leave blank for no limit.",
  "serverDetail.settings.memoryLimitRangeNoLimit":
    "Enter a whole number between 512 and 1048576 MiB, or leave blank for no limit.",
  "serverDetail.settings.memoryLimitPlaceholderMax":
    "Platform maximum ({max} MiB)",
  "serverDetail.settings.memoryLimitHintMax":
    "Maximum memory for this server, in MiB. Leave blank to use the platform maximum, {max} MiB.",
  "serverDetail.settings.memoryLimitRangeMax":
    "Enter a whole number between 512 and {max} MiB, or leave blank for the platform maximum.",
  // Per-server CPU allocation. A soft, relative share of host CPU in millicores
  // (1000 = one core), not a hard cap; unset reads as "auto".
  "serverDetail.settings.cpuAllocation": "CPU allocation (millicores)",
  "serverDetail.settings.cpuAllocationDefault": "Auto",
  "serverDetail.settings.cpuAllocationHint":
    "Soft share of CPU for this server, in millicores (1000 = one core). A relative weight under load, not a hard cap — the server can use more when the host is idle. Leave blank for auto.",
  "serverDetail.settings.cpuAllocationRange":
    "Enter a whole number between 100 and 128000 millicores, or leave blank for auto.",
  // Relay join-address name field: visible only when the relay is enabled.
  "serverDetail.settings.slug": "Join address name",
  "serverDetail.settings.slugHint":
    "Lowercase letters, numbers and hyphens only. Cannot start or end with a hyphen. Leave unchanged to keep the current join address.",
  "serverDetail.settings.slugInvalid":
    "Must be a valid DNS label: lowercase letters, digits, hyphens; cannot start or end with a hyphen.",
  "serverDetail.settings.slugTaken":
    "This join address name is already in use.",
  "serverDetail.settings.save": "Save changes",
  "serverDetail.settings.saved": "Settings saved.",
  "serverDetail.settings.atRestHint":
    "Name, game port and config changes need the server stopped.",
  // On-blur game-port availability check (GET /ports/check/{port}).
  "serverDetail.port.available": "✓ available",
  "serverDetail.port.current": "✓ available (current)",
  "serverDetail.port.taken": "Port is already in use.",
  "serverDetail.port.outOfRange": "Port is outside the allowed range.",
  "serverDetail.port.checkError": "Could not check port availability.",
  "serverDetail.danger.heading": "Danger zone",
  "serverDetail.danger.exportTitle": "Export server",
  // The descriptor carries the schedules only for a holder of schedule:read on
  // the server.
  "serverDetail.danger.exportDesc":
    "Download all of the server's files as a ZIP archive. It includes the server's schedules only if you can view them.",
  "serverDetail.danger.exportButton": "Export ZIP",
  "serverDetail.danger.deleteTitle": "Delete server",
  "serverDetail.danger.deleteDesc":
    "Permanently removes the server. Its latest backup and a final archive of its world stay in storage, where only a platform administrator can reach them.",
  "serverDetail.danger.deleteButton": "Delete…",
  // Delete held while a Worker is assigned. The 409 server_assigned toasts
  // common.serverAssigned.
  "serverDetail.danger.deleteAwaitsRelease":
    "Stop the server and wait for it to be released before deleting it.",
  // Delete held with no Worker assigned, as the server is not at rest: a
  // running intent no Worker has taken yet. The API would answer 409
  // server_not_stopped. Worded as a condition, like atRestHint: in a stale
  // state the Stop button is not offered.
  "serverDetail.danger.deleteNotAtRest": "Deleting needs the server stopped.",
  "serverDetail.delete.dialogTitle": "Delete server",
  "serverDetail.delete.dialogBody":
    "This permanently deletes the server. This cannot be undone. Its latest backup and a final archive of its world stay in storage, where only a platform administrator can reach them. Type the server name to confirm.",
  // Above the body while the server's last stop was released without a
  // confirmed final save: the archive holds the stored world, and the delete
  // has the host remove the newer copy it holds.
  "serverDetail.delete.dialogUnsaved":
    "The final save could not be confirmed, so deleting the server loses the changes since the last snapshot.",
  "serverDetail.delete.confirm": "Delete server",
  "serverDetail.delete.prompt": "Type the server name to enable deletion",
  // Outcomes (toasts). 409/422 reasons surfaced specifically; otherwise generic.
  "serverDetail.exportStarted": "Export download started.",
  // 503 storage_unavailable on the header Export's grant mint: the mint lists
  // the server's files, so a store outage refuses the export before any
  // download starts. Not the start's wording.
  "serverDetail.exportStorageUnavailable":
    "Could not prepare the export: the storage that holds the server's files is unavailable right now. Try again shortly. If it keeps failing, ask a platform administrator to check the storage.",
  // 503 seed_failed / bedrock_port_range_exhausted from either Export's grant
  // mint: it first finishes what an interrupted backup restore or plugin change
  // left, as a start does, and could not.
  "serverDetail.exportSeedFailed":
    "Could not export the server: an earlier backup restore or plugin change was interrupted, and finishing it failed, so nothing was exported. Try again shortly. If it keeps failing, ask a platform administrator to check the storage.",
  "serverDetail.exportNoBedrockPort":
    "Could not export the server: an interrupted backup restore brought Geyser back and no Bedrock port is free. Nothing was exported. Remove Geyser from a server that does not need it, or ask a platform administrator to add Bedrock ports.",
  // 409 export_metadata_too_large from either Export's grant mint: the
  // archive's descriptor would pass the 2 MiB an import reads, so the export is
  // refused rather than written for its own import to refuse. No retry clears
  // it; fewer plugin rows or schedules do.
  "serverDetail.exportMetadataTooLarge":
    "Could not export the server: the details of its plugins or mods, or of its schedules, are too large for an import to read, so nothing was exported. Remove some plugins, mods or schedules, then export again.",
  // 409 export_too_many_schedules from either Export's grant mint: the import
  // re-creates at most 1,000 schedules. Fewer schedules clear it.
  "serverDetail.exportTooManySchedules":
    "Could not export the server: it has more than the 1,000 schedules an import takes, so nothing was exported. Delete some schedules, then export again.",
  // 409 export_too_many_files / export_too_large from either Export's grant
  // mint: the zip would pass the import's caps, 10,000 members or 8 GiB, its
  // export_metadata.json counted in both. A backup holds up to 1,000,000 files
  // and folders but 8 GiB too, so only the file count points at it, and only on
  // both of a backup's conditions: this reason says neither. A folder download
  // from the Files tab has no cap.
  "serverDetail.exportTooManyFiles":
    "Could not export the server: its files and client-only mods number more than the 9,999 an import takes, so nothing was exported.\nTo keep a copy of its files, download its folders from the Files tab. If they take 8 GiB or less and number, with the folders, 1,000,000 or fewer, a backup from the Backups tab works too.",
  "serverDetail.exportTooLarge":
    "Could not export the server: its files, its client-only mods and the export's export_metadata.json total more than the 8 GiB an import takes, so nothing was exported. To keep a copy of its files, download its folders from the Files tab.",
  "serverDetail.deleted": "Server deleted.",
  // 503 storage_unavailable on the danger-zone delete: it packs the world
  // first and is refused while the store cannot read a file of it. A retry
  // clears an outage; a damaged file stays until a backup replaces the world.
  "serverDetail.deleteStorageUnavailable":
    "Could not delete the server: storage could not read its files. Try again shortly. If it keeps failing, one of them may be damaged: restore a backup on the Backups tab, then delete the server.",
  "serverDetail.error.notStopped": "Stop the server before making this change.",
  // The at-rest precondition (409 server_unsettled). Shared by the danger-zone
  // and actions-bar surfaces via the lifecycle mapping, so it names no single
  // action.
  "serverDetail.error.unsettled": "The server must be stopped for this action.",
  "serverDetail.error.configChanged":
    "This server's settings have changed since this page read them, so nothing was saved. The form now loads the new values. Check it, then save again.",
  // 409 server_busy on a save or delete: another operation held the server past
  // the wait, and this one was refused without being applied.
  // 503 seed_failed on a save: the stored settings may have changed, or not when
  // an interrupted restore or plugin change could not be finished first. Saving
  // again is the remedy for both.
  "serverDetail.error.seedFailed":
    "The save could not be written to the server's files. Save again shortly. If it keeps failing, ask a platform administrator to check the storage.",
  // 503 bedrock_port_range_exhausted on a save: the interrupted restore it first
  // finishes brought Geyser back.
  "serverDetail.error.noBedrockPort":
    "Nothing was saved: an interrupted backup restore brought Geyser back, and no Bedrock port is free for it. Remove Geyser from a server that does not need it, or ask a platform administrator to add Bedrock ports.",
  "serverDetail.error.serverBusy":
    "Another operation on this server is still running, so nothing was changed. Try again in a moment.",
  "serverDetail.error.invalidServerName":
    "That server name is not allowed. Enter a name that is not blank and has no control characters.",
  "serverDetail.error.serverNameExists":
    "Another server in this community already has that name. Enter a different name.",
  "serverDetail.error.portTaken": "That game port is already in use.",
  "serverDetail.error.portOutOfRange":
    "That game port is outside the allowed range.",
  "serverDetail.error.invalidSnapshotInterval":
    "snapshot_interval_seconds must be a whole number of seconds, at or above the configured floor and at most 31536000 (one year).",
  "serverDetail.error.retiredConfigKey":
    "backup_interval_hours is no longer supported — configure scheduled backups under Schedules.",
  "serverDetail.error.invalidMemoryLimit":
    "The memory limit must be a whole number of at least 512 MiB, and no more than the maximum that this deployment allows.",
  "serverDetail.error.invalidCpuAllocation":
    "The CPU allocation must be a whole number between 100 and 128000 millicores.",
  // The API's config-blob guard, and its refusal of a lone surrogate as a
  // `validation_error`. Only a row the editor reads as a number, such as
  // `snapshot_interval_seconds`, can hold a `null` or a deeply nested literal.
  // Each string names the rule and its limit rather than the reason code, which
  // is what the user needs in order to fix the row.
  "serverDetail.error.configTooLarge":
    "The config overrides are too large. Keep them under 64 KiB in total — shorten or remove some values.",
  "serverDetail.error.configNullValue":
    "A config override is set to null. Give it a real value, or remove that row.",
  "serverDetail.error.configInvalidShape":
    "The config overrides must be a JSON object, and may not nest more than 8 levels deep in total. Flatten the value that nests deeper.",
  "serverDetail.error.configLoneSurrogate":
    "A config override key or value contains a broken character — often half of an emoji left behind by a copy-paste. Retype or remove that text.",
  // A settings save, or a resource pack's assign or removal, whose
  // server.properties would pass the 4 MiB the server reads at start.
  "serverDetail.error.propertiesTooLarge":
    "This change would take server.properties past the 4 MiB the server reads at start, at once or when its next start writes its port and RCON settings to it. Nothing was changed. Shorten server.properties in the Files tab, then try again.",
  // A settings save, or a resource pack's assign or removal, after which a
  // Java the server may run on would read a platform-managed key otherwise.
  // A create or a settings save with an override the platform manages.
  "common.managedOverride":
    "“{key}” is managed by the platform and cannot be set as an override. Nothing was changed. Remove that override, then try again.",
  "serverDetail.error.platformManagedKey":
    "Some Java versions read a line of server.properties differently: with this change, they would misread a setting the platform manages (the port, RCON or resource pack). Nothing was changed. Fix the file in the Files tab, then try again.",
  "serverDetail.error.generic": "Something went wrong. Please try again.",
  "serverDetail.eulaDialog.title": "Accept Minecraft EULA?",
  "serverDetail.eulaDialog.body":
    "You must accept the Minecraft End User License Agreement (EULA) before starting this server.",
  "serverDetail.eulaDialog.accept": "Accept and start",
  "serverDetail.eulaDialog.link": "View the Minecraft EULA",

  // Backups tab (WEBUI_SPEC.md 6.7).
  "backups.loading": "Loading backups…",
  "backups.loadError": "Could not load backups.",
  // Statistics is the secondary query: when it fails alone the listing still
  // renders, so its error shows in the stats slot only.
  "backups.stats.loadError": "Could not load backup statistics.",
  "backups.noRead": "You do not have permission to view backups.",
  "backups.none": "—",
  "backups.empty": "No backups yet.",
  "backups.stat.count": "Backups",
  "backups.stat.totalSize": "Total size",
  // Shown beside the total when some backups have no recorded size: the figure
  // sums only the known sizes.
  "backups.stat.totalSizePartial": "known only",
  "backups.stat.newest": "Newest",
  "backups.stat.oldest": "Oldest",
  "backups.col.created": "Created",
  "backups.col.source": "Origin",
  "backups.col.condition": "Condition",
  "backups.col.size": "Size",
  "backups.col.creator": "By",
  "backups.unknownSize": "unknown",
  "backups.unknownCreator": "—",
  "backups.source.manual": "Manual",
  "backups.source.scheduled": "Scheduled",
  "backups.source.event": "Event",
  "backups.source.uploaded": "Uploaded",
  // Condition badge (API `health`: healthy / quarantined / unreadable /
  // unknown). Plain language — no internal jargon. A healthy backup shows
  // nothing, keeping the row quiet.
  "backups.health.quarantined": "Damaged",
  "backups.health.quarantinedTitle":
    "This backup's data is known to be damaged. Restoring it may produce a broken world.",
  // Unreadable: nothing can restore it. Its archive does not read back, or it
  // holds a file no restore takes, such as a server.properties past 4 MiB.
  "backups.health.unreadable": "Unreadable",
  "backups.health.unreadableTitle.lead":
    "This backup cannot be restored: its file could not be read back from storage, or it holds a file a server cannot start with.",
  "backups.health.unreadableTitle.recheck":
    "It is re-checked the next time an administrator runs the backup integrity check.",
  "backups.health.unknown": "Unverified",
  "backups.health.unknownTitle":
    "This backup has not been checked, so its condition is unknown.",
  "backups.create": "+ Create backup",
  "backups.upload": "Upload",
  "backups.download": "Download",
  "backups.restore": "Restore",
  "backups.delete": "Delete",
  "backups.schedule.movedNote":
    "Scheduled backups are now configured under Schedules.",
  // Scheduled-backup retention policy editor. The policy prunes ONLY scheduled
  // backups; manual/uploaded/event backups are never auto-deleted (the source
  // badge distinguishes the rows).
  "backups.retention.modeLabel": "Scheduled-backup retention",
  "backups.retention.mode.none": "Keep all",
  "backups.retention.mode.keepLast": "Keep the last N",
  "backups.retention.mode.tiered": "Keep daily / weekly / monthly",
  "backups.retention.keepLastLabel": "Number to keep",
  "backups.retention.dailyLabel": "Daily",
  "backups.retention.weeklyLabel": "Weekly",
  "backups.retention.monthlyLabel": "Monthly",
  "backups.retention.hint":
    "Applies only to scheduled backups — manual, uploaded, and event backups are never auto-deleted.",
  "backups.retention.tieredHint":
    "Keeps the newest scheduled backup of each of the most recent days, weeks and months (UTC) that have one, up to the numbers you set, and deletes the others. A period with no backup does not count.",
  // Under the hint of every mode that prunes, here and in the schedule dialog.
  // It names both labels as the backups table shows them.
  "backups.retention.damagedAndUnknownHint":
    "A backup marked Damaged is kept only when no other backup can take its place. One of unknown size never takes another backup's place and is not deleted automatically; you can delete it by hand.",
  "backups.retention.save": "Save retention",
  "backups.retention.saved": "Retention policy saved.",
  "backups.retention.cleared": "Retention policy cleared.",
  "backups.retention.error.keepLast": "Enter a whole number from 1 to {max}.",
  "backups.retention.error.tiered":
    "Enter whole numbers from 0 to {max}, with at least one above 0.",
  "backups.retention.error.invalid": "That retention policy is not valid.",
  // An enabled backup schedule with no retention policy (keep all) grows
  // without bound: warned on both the Backups and Schedules tabs.
  "backups.retention.unboundedWarning":
    "A backup schedule is enabled but no retention policy is set, so scheduled backups accumulate without bound and can fill the disk.",
  "backups.retention.unboundedSetBelow": "Set a retention policy below.",
  // Restore dialog (stopped-only; two-step stop-then-restore).
  "backups.restoreDialog.title": "Restore backup",
  "backups.restoreDialog.blocked":
    "Restoring overwrites the server's data and requires the server to be stopped.",
  "backups.restoreDialog.blockedHint":
    "Stop the server, then reopen this dialog to confirm the restore.",
  "backups.restoreDialog.blockedNoStop":
    "Ask an operator to stop the server, then reopen this dialog to confirm the restore.",
  "backups.restoreDialog.stop": "Stop server",
  "backups.restoreDialog.stopping": "Stopping the server…",
  "backups.restoreDialog.body":
    "This overwrites the server's current data with this backup. The config overrides in Settings follow the backup's server.properties. This cannot be undone.",
  // Hover title on the disabled restore action of an unreadable backup.
  "backups.restoreUnavailableUnreadable":
    "This backup cannot be restored: its file could not be read back from storage, or it holds a file a server cannot start with.",
  "backups.restoreDialog.prompt": "Type RESTORE to confirm",
  "backups.restoreDialog.phrase": "RESTORE",
  "backups.restoreDialog.confirm": "Restore backup",
  // Force-restore warning shown only when the chosen backup is quarantined
  // (health === "quarantined"). It restores anyway with force=true, so the copy
  // makes the deliberate, damaged-data nature explicit.
  "backups.restoreDialog.damagedWarning":
    "This backup's data is known to be damaged. Restoring it may leave the server with a broken world, and there is no way to repair it afterwards.",
  "backups.restoreDialog.damagedConfirm": "Restore the damaged backup anyway",
  // Acknowledgement checkbox label gating the force-restore — affirmation phrased
  // (the user asserts they accept the risk), not a restatement of the warning.
  "backups.restoreDialog.damagedAck":
    "I understand this backup is damaged and may leave a broken world that cannot be repaired.",
  "backups.deleteDialog.title": "Delete backup",
  "backups.deleteDialog.body":
    "This permanently deletes the backup archive. This cannot be undone.",
  "backups.deleteDialog.prompt": "Type DELETE to confirm",
  "backups.deleteDialog.phrase": "DELETE",
  "backups.deleteDialog.confirm": "Delete backup",
  "backups.created": "Backup created.",
  "backups.uploaded": "Backup uploaded.",
  "backups.deleted": "Backup deleted.",
  "backups.restored": "Backup restored.",
  "backups.error.notStopped": "Stop the server before restoring a backup.",
  "backups.error.unreadable":
    "This backup's file could not be read back from storage, so it cannot be restored.",
  // A 409 backup_unreadable with a detail: the archive was read and holds a
  // server.properties past 4 MiB, or one this server's platform keys would take
  // past it, so the storage is not to blame. The API's detail under it says
  // why.
  "backups.error.unrestorable":
    "This backup cannot be restored: this server could not start with the server.properties it holds.",
  "backups.error.restoreIncomplete":
    "The backup was restored, but a follow-up step did not complete. Please retry the restore.",
  "backups.error.restoreOutcomeUnknown":
    "The backup may have been restored, but the restore did not complete. Please retry the restore.",
  // A 500 working_set_corrupt on restore: the API marked the backup
  // quarantined, and the dialog now offers the forced restore.
  "backups.error.restoreCorrupt":
    "Not restored: this backup's data is damaged. It is now marked Damaged. To restore it anyway, accept the risk in the restore dialog.",
  "backups.error.unsettled":
    "A backup needs the server fully stopped or running normally. Stop the server first, or try again once it has finished starting or stopping.",
  // The same 409 server_unsettled on a create, for a server that crashed.
  "backups.error.crashed":
    "The server has crashed. Stop it first, then create the backup.",
  "backups.error.invalidArchive": "That file is not a valid backup archive.",
  // `_validate_backup_archive` (servers/application/backups.py) refuses both a
  // `server.properties/` directory entry and any entry stored under that path,
  // so both shapes reach this one message. Naming only the directory would send
  // an operator whose archive has just a `server.properties/x` file looking for
  // something it does not list.
  "backups.error.platformManagedPath":
    "That archive contains a server.properties directory or an entry under server.properties/, but the platform keeps a plain file at that path. Remove or move that entry and upload again.",
  "backups.error.reservedName":
    "That archive has a top-level entry whose name starts with .mcsd_generation. Such names are reserved for the platform. Remove or rename that entry and upload again.",
  "backups.error.workerUnavailable":
    "No server host is available to take the backup right now.",
  "backups.error.storageUnavailable":
    "Backup storage is unavailable right now. Please try again shortly.",
  "backups.error.uploadBusy":
    "Too many archive uploads are being checked right now. Nothing was stored. Please try again shortly.",
  "backups.error.serverMustBeStopped":
    "The server must be stopped for this operation.",
  "backups.error.serverBusy": "Another operation is in progress. Please wait.",
  "backups.error.serverPropertiesUnreadable":
    "Backup not taken: server.properties is not a regular file (for example, a symbolic link) or is over 4 MiB, so the running world could not be paused. A stopped server can be backed up; restore a regular file before starting it again.",
  // 409 command_expired: the host never took the backup, so retry.
  "backups.error.commandExpired":
    "Backup not taken: the server host was busy with other work and did not get to it in time. Try again.",
  "backups.error.tooLarge": "That file exceeds the 8 GiB upload limit.",
  "backups.error.workingSetTooLarge":
    "Backup not taken: the server's files would make a backup archive larger than the 8 GiB limit, or one of more than 1,000,000 files and folders. Nothing was saved. Remove or move some files out of the server, then take the backup.",
  // 409 member_name_refused: only a running server's backup takes a snapshot,
  // and the server made such a folder while it ran: the Files tab's writes hold
  // the same bounds, and a hydrate refuses stored files past them. Every
  // snapshot of the host's files fails on it, whole, while it is there: the
  // periodic one and the stop's final one too. A backup of the stopped server
  // archives the stored files instead, so the copy claims nothing about it. The
  // copy names no remedy, since the dashboard has none: the Files tab deletes
  // only while the server is stopped, and the stop's failed final snapshot
  // leaves the folder out of the stored files the tab then shows.
  "backups.error.memberNameRefused":
    "Backup not taken, and nothing was saved: the server's files have a folder nested deeper than 128 folders or a path longer than 847 bytes, which the server host cannot save.\nThe server made that folder while it ran. While it is there, the host's automatic saves of these files and the save when the server stops fail too.\nThe Files tab cannot remove that folder: it deletes only while the server is stopped, and a stopped server's files in the tab do not include it.",
  "backups.error.generic": "Something went wrong. Please try again.",
  // The request ended with no answer from the API, which runs it to its end.
  "backups.error.saveNoAnswer":
    "No answer came back, so the backup may still be being saved: a large one can take several minutes. Reload the page and check the list before you try again.",
  "backups.error.restoreNoAnswer":
    "No answer came back, so the backup may still be being restored: a large one can take several minutes. Check the server's files before you try again.",
  // A row action the API answers 404 not_found: the list is read again.
  "backups.error.gone": "This backup no longer exists.",

  // Schedules tab (WEBUI_SPEC.md 6.13).
  "schedules.noRead": "You do not have permission to view schedules.",
  "schedules.loading": "Loading schedules…",
  "schedules.loadError": "Could not load schedules.",
  "schedules.empty": "No schedules yet.",
  "schedules.none": "—",
  "schedules.create": "+ Create schedule",
  "schedules.retentionWarning.link":
    "Set a retention policy on the Backups tab",
  "schedules.edit": "Edit",
  "schedules.delete": "Delete",
  "schedules.history": "Run history",
  "schedules.enabledLabel": "Enable schedule {name}",
  "schedules.col.name": "Name",
  "schedules.col.action": "Action",
  "schedules.col.cadence": "Cadence",
  "schedules.col.timezone": "Time zone",
  "schedules.col.enabled": "Enabled",
  "schedules.col.lastRun": "Last run",
  "schedules.col.nextRun": "Next run",
  "schedules.timesIn": "Times are in {zone}.",
  "schedules.action.command": "Send command",
  "schedules.action.start": "Start",
  "schedules.action.stop": "Stop",
  "schedules.action.restart": "Restart",
  "schedules.action.backup": "Back up",
  "schedules.cadence.cron": "Cron: {cron}",
  "schedules.cadence.dailyAt": "Daily at {time}",
  "schedules.cadence.daysAt": "{days} at {time}",
  "schedules.cadence.everySeconds": "Every {count}s",
  "schedules.cadence.everyMinutes": "Every {count} min",
  "schedules.cadence.everyHours": "Every {count} h",
  "schedules.created": "Schedule created.",
  // The retention step found a policy set since the dialog opened.
  "schedules.createdRetentionKept":
    "Schedule created. The server already had a retention policy, which was left in place instead of the one chosen here.",
  "schedules.updated": "Schedule updated.",
  "schedules.deleted": "Schedule deleted.",
  "schedules.toggle.enabled": "Schedule enabled.",
  "schedules.toggle.disabled": "Schedule disabled.",
  "schedules.dialog.createTitle": "Create schedule",
  "schedules.dialog.editTitle": "Edit schedule",
  "schedules.dialog.nameLabel": "Name",
  "schedules.dialog.actionLabel": "Action",
  "schedules.dialog.actionLocked":
    "The action can't be changed. Delete and recreate to change it.",
  "schedules.dialog.cadenceLabel": "Cadence",
  "schedules.dialog.cadence.interval": "Every X minutes/hours",
  "schedules.dialog.cadence.daily": "Daily at a specific time",
  "schedules.dialog.cadence.weekly": "Specific days of the week",
  "schedules.dialog.cadence.cron": "Cron expression (advanced)",
  "schedules.dialog.cronHelp":
    "Standard 5-field cron expression (minute hour day month weekday)",
  "schedules.dialog.day.mon": "Mon",
  "schedules.dialog.day.tue": "Tue",
  "schedules.dialog.day.wed": "Wed",
  "schedules.dialog.day.thu": "Thu",
  "schedules.dialog.day.fri": "Fri",
  "schedules.dialog.day.sat": "Sat",
  "schedules.dialog.day.sun": "Sun",
  "schedules.dialog.hourLabel": "Hour",
  "schedules.dialog.minuteLabel": "Minute",
  "schedules.dialog.noDaysSelected": "Select at least one day.",
  "schedules.dialog.nextRuns": "Next runs",
  "schedules.dialog.nextRunsLoading": "Computing…",
  "schedules.dialog.nextRunsApproximate":
    "Approximate — once saved, the schedule runs a fixed delay of less than 10% of the interval after each time in this series, so its first run can come before the first time shown.",
  "schedules.dialog.intervalLabel": "Run every",
  "schedules.dialog.intervalUnitLabel": "Interval unit",
  "schedules.dialog.unit.minutes": "minutes",
  "schedules.dialog.unit.hours": "hours",
  "schedules.dialog.cronLabel": "Cron expression",
  "schedules.dialog.cronPlaceholder": "e.g. 0 4 * * *",
  "schedules.dialog.timezoneLabel": "Time zone",
  "schedules.dialog.commandLabel": "Command line",
  "schedules.dialog.commandPlaceholder": "e.g. say Server restarting soon",
  "schedules.dialog.enabledLabel": "Enabled",
  "schedules.dialog.onlyWhenRunningLabel":
    "Back up only while the server is running",
  "schedules.dialog.onlyWhenRunningHint":
    "If the server is stopped at the scheduled time, the run is recorded as skipped instead of taking a backup.",
  // Create only, for a backup schedule on a server with no retention policy:
  // keep the last N (prefilled 7) or opt out to keep all. The hint follows the
  // choice.
  "schedules.dialog.retentionKeepLastHint":
    "This server has no retention policy, so creating the schedule sets one: scheduled backups beyond the last N are deleted, existing ones included. Manual, uploaded and event backups are never deleted.",
  "schedules.dialog.retentionKeepAllHint":
    "This server has no retention policy, so every scheduled backup is kept until it is deleted or a policy is set on the Backups tab.",
  // Keep-last N prunes at once: the count of existing scheduled backups it
  // deletes, a counting line while the backups list loads, or a generic line
  // when it cannot be read; each gates Create behind the acknowledgement.
  "schedules.dialog.retentionPrune":
    "This deletes {count} existing scheduled {count:backup|backups} now.",
  "schedules.dialog.retentionPruneCounting":
    "Counting the existing scheduled backups this may delete now…",
  "schedules.dialog.retentionPruneUnknown":
    "The existing scheduled backups could not be counted, so this may delete some of them now.",
  "schedules.dialog.retentionPruneAck":
    "I understand that the existing scheduled backups beyond this number are deleted.",
  "schedules.dialog.warningsLabel": "Player warnings",
  "schedules.dialog.warningsHint":
    "Broadcast a message this many minutes before the action (up to 5 steps).",
  "schedules.dialog.warning.offset": "Minutes before",
  "schedules.dialog.warning.message": "Message",
  "schedules.dialog.warning.add": "+ Add warning",
  "schedules.dialog.warning.remove": "Remove",
  "schedules.dialog.save": "Save changes",
  "schedules.dialog.create": "Create schedule",
  "schedules.error.invalidCron": "That cron expression is not valid.",
  "schedules.error.invalidCadence":
    "Set exactly one cadence: an interval or a cron expression.",
  "schedules.error.intervalTooShort":
    "The interval must be at least 60 seconds.",
  "schedules.error.invalidTimezone": "That time zone is not valid.",
  "schedules.error.intervalTooLong": "An interval can be at most {max} hours.",
  "schedules.error.invalidName": "That name is not valid.",
  "schedules.error.nameExists": "A schedule with that name already exists.",
  "schedules.error.invalidCommand": "Enter a command line to run.",
  "schedules.error.commandTooLong":
    "The command is longer than the {max} bytes a console command can be.",
  "schedules.error.warningTooLong":
    "A warning message can be at most {max} bytes.",
  "schedules.error.invalidWarnings":
    "Warnings need distinct offsets of 1–120 minutes (shorter than the interval) with a message.",
  "schedules.error.generic": "Something went wrong. Please try again.",
  // A row action the API answers 404 not_found: the list is read again.
  "schedules.error.gone": "This schedule no longer exists.",
  "schedules.error.retentionNotSet":
    "The schedule was created, but its retention policy could not be set, so scheduled backups are still kept without limit. Set one on the Backups tab.",
  "schedules.deleteDialog.title": "Delete schedule",
  "schedules.deleteDialog.body":
    "Delete “{name}”? Its run history is removed with it.",
  "schedules.deleteDialog.confirm": "Delete schedule",
  "schedules.runs.title": "Run history — {name}",
  "schedules.runs.loading": "Loading run history…",
  "schedules.runs.loadError": "Could not load run history.",
  "schedules.runs.empty": "No runs recorded yet.",
  "schedules.runs.col.outcome": "Outcome",
  "schedules.runs.col.detail": "Detail",
  "schedules.runs.col.started": "Started",
  "schedules.runs.col.finished": "Finished",
  "schedules.runs.outcome.success": "Success",
  "schedules.runs.outcome.failure": "Failure",
  "schedules.runs.outcome.skipped": "Skipped",
  "schedules.runs.outcome.unknown": "Unknown",
  "schedules.runs.unknownDetail":
    "The host did not confirm the result. The action may have run, or may still take effect.",
  // The dashboard's notice of a scheduled action that failed, may have run,
  // or succeeded again (WEBUI_SPEC.md 6.13).
  "schedules.notice.failed": "Scheduled {action} failed",
  "schedules.notice.unknown": "Scheduled {action}: outcome unknown",
  "schedules.notice.recovered": "Scheduled {action} recovered",
  "schedules.notice.skipped": "Scheduled {action} skipped",
  "schedules.notice.action.command": "command",
  "schedules.notice.action.start": "start",
  "schedules.notice.action.stop": "stop",
  "schedules.notice.action.restart": "restart",
  "schedules.notice.action.backup": "backup",

  // Files tab (WEBUI_SPEC.md 6.6).
  "files.denied": "You do not have permission to view this server's files.",
  "files.runningNotice":
    "While the server is running, file edits apply to it immediately. Uploading, downloading, searching, creating folders, renaming, moving, deleting, extracting, pasting and rolling back need it stopped.",
  "files.root": "/",
  "files.loading": "Loading…",
  // A stop holds the server, and the tab has not read this during its run.
  "files.heldRead": "This can be read once the server is released.",
  "files.listError": "Could not list this directory. Try refreshing.",
  "files.openError": "Could not open this file.",
  "files.empty": "This directory is empty.",
  "files.emptyMenuHint": "Folder actions: upload a file or create a folder",
  "files.noSelection": "Select a file to view or edit.",
  "files.truncated": "Listing truncated — too many entries to show them all.",
  "files.kind.symlink": "symlink",
  "files.kind.other": "special file",
  "files.binary": "Binary file — download to view.",
  "files.cannotPreview": "This file cannot be previewed.",
  "files.fileSize": "Size: {size}",
  "files.closeViewer": "Close viewer",
  "files.editorLabel": "File contents",
  "files.upload": "Upload",
  "files.upload.preparing": "Preparing upload…",
  "files.upload.batch": "{count} files",
  "files.extractZip": "Extract ZIP",
  "files.newFolder": "New folder",
  "files.folderName": "Folder name",
  "files.newName": "New name",
  "files.create": "Create",
  "files.rename": "Rename",
  "files.delete": "Delete",
  "files.download": "Download",
  "files.save": "Save",
  "files.delete.dialogTitle": "Delete file",
  "files.delete.dialogBody":
    "This permanently deletes the selected file or directory.",
  "files.delete.confirm": "Delete permanently",
  "files.search.label": "Search files",
  "files.search.placeholder": "Search by name…",
  "files.search.byName": "Name",
  "files.search.byContent": "Content",
  "files.search.submit": "Search",
  "files.search.empty": "No files matched.",
  "files.search.emptyTruncated":
    "No files matched in the part that was searched. The search stopped before it covered every file.",
  "files.search.partial":
    "Showing what was found before the search stopped. It did not cover every file.",
  "files.search.truncated":
    "Showing the first results — narrow your search to see more.",
  "files.search.error": "Search failed. Try again.",
  "files.history": "History",
  "files.history.title": "Version history",
  "files.history.loading": "Loading versions…",
  "files.history.error": "Could not load version history.",
  "files.history.empty": "No prior versions retained yet.",
  // The drawer's hint, shown as a list.
  "files.history.hintRows":
    "Each row is one change to the file: when it was made, who made it, and the content from just before it. While the server runs, the history keeps only the content as of the last snapshot.",
  "files.history.hintRollback":
    "Rolling back to a row undoes that change and every later one.",
  "files.history.hintKept":
    "Only the most recent versions are kept, 10 by default. Who created the file, and who wrote the oldest kept content, are not shown.",
  "files.history.notRecorded": "Not recorded",
  "files.history.rollback": "Roll back",
  "files.history.close": "Close",
  "files.history.preview.title": "Version preview",
  "files.history.preview.close": "Close preview",
  "files.history.preview.loading": "Loading version…",
  "files.history.preview.error": "Could not load this version.",
  "files.history.preview.binary": "This version cannot be previewed.",
  // A version over the 4 MiB a read is capped at.
  "files.history.preview.tooLarge":
    "This version is larger than the 4 MiB that can be previewed.",
  "files.history.showChanges": "Show changes",
  "files.history.diff.titleToVersion": "Changes from {from} to {to}",
  "files.history.diff.titleToCurrent":
    "Changes from {from} to the current file",
  "files.history.diff.scope":
    "This shows everything that changed in the file between these two points, including anything the running server or a backup restore wrote.",
  "files.history.diff.close": "Close changes",
  "files.history.diff.loading": "Comparing…",
  "files.history.diff.error": "Could not load the versions to compare.",
  "files.history.diff.tooLarge":
    "Too large to compare. Only files up to {limit} are compared.",
  "files.history.diff.binary": "Binary file. Only text files are compared.",
  "files.history.diff.sizes": "Before: {before}. After: {after}.",
  "files.history.diff.tooDifferent":
    "The two versions are too different to show line by line.",
  "files.history.diff.bytesOnly":
    "The text is the same, but the bytes differ: only the byte order mark or the character encoding changed.",
  "files.history.diff.identical": "No differences",
  "files.history.diff.noNewline": "No newline at end of file",
  "files.history.diff.more": "{count} more {count:line|lines} not shown.",
  "files.rollback.dialogTitle": "Roll back file",
  "files.rollback.dialogBody":
    "This replaces the current file with the selected version. The server must be stopped.",
  "files.rollback.confirm": "Roll back now",
  "files.saved": "File saved.",
  "files.uploaded": "Upload complete.",
  "files.folderCreated": "Folder created.",
  "files.renamed": "Renamed.",
  "files.deleted": "Deleted.",
  "files.rolledBack": "Rolled back to the selected version.",
  // Why a Files operation is refused, or its control disabled, while the server
  // is not at rest. It names no action, since the downloads show it too: the
  // sibling tabs' wording.
  "files.error.notStopped": "The server must be stopped for this operation.",
  // A rollback republishes the at-rest copy: its own words, not the neutral
  // ones.
  "files.error.rollbackServerMustBeStopped":
    "Stop the server before rolling back a file.",
  "files.error.contentDirProtected":
    "This directory is managed by the {noun} tab. Use the {noun} tab to add or remove content.",
  "files.error.goToContentTab": "Go to {noun} tab",
  "files.error.tooLarge": "That file exceeds the 512 MiB upload limit.",
  "files.error.folderNotListed":
    "Nothing was uploaded: this folder's contents have not loaded, so files in it could be replaced. Try again once they show.",
  "files.error.notFound": "File or directory not found.",
  "files.error.fileTooLarge":
    "The file is over the size limit (512 MiB for uploads, 4 MiB for edits). Edited, uploaded, renamed or rolled back, server.properties must also stay within 4 MiB once the server's next start writes its port and RCON settings to it.",
  "files.error.archiveTooLarge":
    "The archive is too large to extract. It may hold at most 10,000 entries, folders included, and unpack to at most 512 MiB. Nothing was extracted.",
  "files.error.invalidPath": "The file path is invalid.",
  "files.error.isDirectory": "Cannot open a directory as a file.",
  "files.error.notDirectory": "The path is a file, not a directory.",
  "files.error.symlinkRefused": "Symbolic links are not allowed.",
  "files.error.nameTooLong": "The name is too long.",
  // The member-name rule's other refusals at a files-API door.
  "files.error.pathTooDeep":
    "The path is nested too deeply. A server's files may be at most 128 folders deep.",
  "files.error.pathTooLong":
    "The path is too long. A path may be at most 847 bytes, and a new folder's 842.",
  "files.error.invalidNameCharacter":
    "The name contains a character that cannot be used, such as a control character or \\. Choose another name.",
  // A save of an existing file whose name the rule refuses.
  "files.error.nameNoLongerAllowed":
    "This name is no longer allowed; rename the file to edit it.",
  "files.error.invalidFilename":
    "This file name cannot be used. Rename the file so its name has no control characters, / or \\, and is not too long, then upload it again.",
  // Platform-managed server.properties refusals. `{key}` is the offending key
  // from the 422's `key` extension member. Both messages are worded for every
  // door that raises them — save, delete, rename, upload and rollback — not the
  // editor alone.
  "files.error.platformManagedKey":
    "“{key}” in server.properties is managed by the platform; this operation would change it.",
  "files.error.platformManagedPath":
    "server.properties is managed by the platform; a directory cannot stand at that path.",
  "files.error.reservedName":
    "The name .dir, at any level of the server's files, and names starting with .mcsd_generation at the top level are reserved for the platform. Choose another name.",
  "files.error.invalidArchive":
    "The archive could not be read. It may be damaged, incomplete or password-protected. Nothing was extracted.",
  // A save into a file read as latin-1: it is not UTF-8, or it is a pre-1.20
  // server's server.properties.
  "files.error.unencodableText":
    "This file is saved as Latin-1 (ISO-8859-1), because it is not UTF-8 or because this Minecraft version reads it only as Latin-1, and Latin-1 cannot hold some of the characters you entered. Remove them and save again.",
  "files.error.editTooLarge":
    "This file is larger than the 4 MiB the editor can save. Download it, edit it locally and upload it instead.",
  "files.error.invalidInput": "The request was invalid.",
  "files.error.workerUnavailable":
    "The server agent is disconnected. Please try again later.",
  "files.error.storageUnavailable":
    "File storage is unavailable right now. Please try again shortly.",
  // A delete, rename or rollback the store stopped answering during: unlike a
  // read, it may have landed, so the remedy is to check first.
  "files.error.storageMayHaveApplied":
    "File storage stopped answering during this change, so it may have been applied in part or in full. Check the files, then try again if needed.",
  "files.error.uploadBusy":
    "Too many archive uploads are being checked right now. Nothing was extracted. Please try again shortly.",
  // 409 server_busy: refused without being applied, so the remedy is to retry.
  "files.error.serverBusy":
    "Another change to this server is in progress. Try again in a moment.",
  "files.error.fileInTheWay":
    "A file is in the way: the path needs a folder where there is a file.",
  "files.error.nameTaken": "A file or folder with that name already exists.",
  "files.error.conflict":
    "The operation could not be completed due to a conflict.",
  // Viewer read refusals. A read is served from the Worker while the server
  // runs and from storage while it is stopped; in any other state it is 409
  // server_unsettled. That includes starting, stopping and restarting, and also
  // a crashed server still desired running, which can last indefinitely, so the
  // message is not worded as a passing transition. Both reads are capped at 4
  // MiB: the running one at the Worker's (instancemanager.MaxFileBytes), the
  // stopped one at the API's MAX_EDIT_BYTES. So a larger file is downloaded
  // instead, which needs the server stopped.
  "files.error.readUnsettled":
    "The server is not in a state that allows reading its files (for example, it is starting, stopping or has crashed). This file can be read once the server is running or stopped.",
  "files.error.readTooLarge":
    "This file is larger than the 4 MiB the editor can open. Download it instead.",
  "files.error.readTooLargeRunning":
    "This file is larger than the 4 MiB the editor can open. Stop the server, then download it instead.",
  // An extract no answer came back for: the API runs it to its end.
  "files.error.extractNoAnswer":
    "No answer came back, so the files may still be being extracted: a large archive can take several minutes. Reload the page and check this folder before you try again.",
  "files.error.generic": "Something went wrong. Please try again.",
  "files.dropZone": "Drop files here to upload",
  "files.selectAll": "Select all",
  "files.deselectAll": "Deselect all",
  "files.selectedCount": "{count} selected",
  "files.bulk.delete": "Delete selected",
  "files.bulk.delete.dialogTitle": "Delete selected items",
  "files.bulk.delete.dialogBody":
    "This permanently deletes {count} selected {count:item|items}. This action cannot be undone.",
  "files.bulk.delete.confirm": "Delete all",
  "files.bulk.delete.progress": "Deleting {done}/{total}…",
  "files.bulk.delete.done": "Deleted {done} {done:item|items}.",
  "files.bulk.delete.partial":
    "Deleted {done}/{total} {total:item|items}. {failed} failed.",
  "files.bulk.download": "Download selected",
  "files.bulk.download.progress": "Downloading {done}/{total}…",
  "files.bulk.download.done": "Downloaded {done} {done:file|files}.",
  "files.bulk.download.partial":
    "Downloaded {done}/{total} {total:file|files}. {failed} failed.",
  "files.bulk.download.tooLarge":
    "The selected files total {size} which exceeds the 512 MiB download limit.",
  "files.bulk.download.stopped":
    "The download stopped: the selected items passed the 512 MiB download limit. Nothing was saved.",
  "files.bulk.download.folderNote":
    "A folder's size is not known in advance: the download stops if the total passes the 512 MiB limit.",
  "files.error.downloadTooLarge":
    "That file is too large to download in the browser ({size}). The limit is 512 MiB.",
  "files.bulk.move": "Move selected",
  "files.bulk.move.dialogTitle": "Move selected items",
  "files.bulk.move.destLabel": "Destination directory",
  "files.bulk.move.destHint":
    "Enter / to move to the server's top-level folder.",
  "files.bulk.move.confirm": "Move",
  "files.bulk.move.progress": "Moving {done}/{total}…",
  "files.bulk.move.done": "Moved {done} {done:item|items}.",
  "files.bulk.move.partial":
    "Moved {done}/{total} {total:item|items}. {failed} failed.",
  "files.bulk.upload.progress": "Uploading {done}/{total}…",
  "files.bulk.upload.done": "{done} {done:file|files} uploaded.",

  "files.moved": "Moved.",
  "files.error.moveConflict":
    "Cannot move {name}: a file with that name already exists in the destination.",

  "files.contextMenu.open": "Open",
  "files.contextMenu.download": "Download",
  "files.contextMenu.downloadZip": "Download as ZIP",
  "files.contextMenu.rename": "Rename",
  "files.contextMenu.delete": "Delete",
  "files.contextMenu.upload": "Upload file",
  "files.contextMenu.newFolder": "New folder",
  "files.contextMenu.extractHere": "Extract here",
  "files.contextMenu.copy": "Copy",
  "files.contextMenu.moveTo": "Move to…",
  "files.contextMenu.paste": "Paste",
  "files.copied": "Copied to clipboard.",
  "files.pasted": "Pasted.",

  "files.nav.back": "Back",
  "files.nav.forward": "Forward",

  "files.unsaved.title": "Unsaved changes",
  "files.unsaved.body":
    "You have unsaved changes. Do you want to discard them?",
  "files.unsaved.discard": "Discard",
  "files.changed.title": "The file changed",
  "files.changed.body":
    "This file changed on the server while you had unsaved changes. Do you want to discard them and show the new content? If you cancel, a save overwrites the new content.",
  "files.unreadUnderDraft.title": "Could not read the file again",
  "files.unreadUnderDraft.body":
    "This file could not be read again, so it is not known whether it changed on the server. Do you want to discard your unsaved changes? If you cancel, a save overwrites the file on the server.",

  "files.overwrite.title": "File already exists",
  "files.overwrite.body":
    '"{name}" already exists in this directory. Do you want to overwrite it?',
  "files.overwrite.overwrite": "Overwrite",
  "files.overwrite.skip": "Skip",
  "files.overwrite.applyAll": "Apply to all remaining files",
  "files.overwrite.multipleFolders": "{count} folders",

  // Players tab — attached op/whitelist groups (WEBUI_SPEC.md 6.8).
  "players.heading": "Applied groups",
  "players.noRead": "You do not have permission to view groups.",
  "players.loading": "Loading groups…",
  "players.loadError": "Could not load groups. Try refreshing.",
  "players.empty": "No groups are applied to this server yet.",
  "players.kind.op": "op",
  "players.kind.whitelist": "whitelist",
  // Member count shown next to each group (the group's player list length).
  "players.memberCount": "{count:player|players}",
  "players.detach": "Remove",
  "players.detached": "Group removed.",
  // Apply picker: community groups not yet applied to this server.
  "players.attachHeading": "Apply a group",
  "players.attachEmpty": "All of this community's groups are already applied.",
  // Distinct from attachEmpty: the community has no groups at all.
  "players.attachNoGroups": "This community has no groups yet.",
  "players.attach": "Apply",
  "players.attached": "Group applied.",
  // Inline pointer to the full Groups management surface.
  "players.manageHint": "Create and edit groups in community settings.",
  "players.manageLink": "Community settings",
  "players.error.unsettled":
    "The server is starting or stopping — try again once it has settled.",
  "players.error.serverMustBeStopped":
    "The server must be stopped for this operation.",
  "players.error.serverBusy": "Another operation is in progress. Please wait.",
  "players.error.workerUnavailable":
    "The server agent is disconnected. Please try again later.",
  "players.error.generic": "Something went wrong. Please try again.",

  // Sessions view — relay game session history, rendered only for members
  // holding session:read; identity columns are the claimed Login Start values
  // (unverified).
  "sessions.heading": "Sessions",
  "sessions.loading": "Loading sessions…",
  "sessions.loadError": "Could not load sessions. Try refreshing.",
  "sessions.empty": "No sessions recorded yet.",
  "sessions.noMore": "No more sessions.",
  "sessions.col.source": "Source",
  "sessions.col.hostname": "Hostname",
  "sessions.col.playerIp": "IP (claimed)",
  "sessions.col.username": "Username (claimed)",
  "sessions.col.start": "Start",
  "sessions.col.end": "End",
  "sessions.valueUnknown": "—",
  "sessions.active": "active",
  // Session source — the relay ingress path. Java carries the claimed Login
  // Start identity; Bedrock is a Floodgate flow-session that records only the
  // player's IP (username/UUID unavailable), so its badge says so. A row with
  // no recorded source is `unspecified` and renders the neutral dash.
  "sessions.source.java": "Java",
  "sessions.source.bedrock": "Bedrock",
  "sessions.source.bedrockHint":
    "Flow-based Bedrock session: the player's identity (username and UUID) is unavailable — only their IP address is recorded.",
  "sessions.prev": "Previous",
  "sessions.next": "Next",

  // Server create wizard (WEBUI_SPEC.md 6.3).
  "serverCreate.subtitle": "Set up a new Minecraft server.",
  "serverCreate.denied": "You do not have permission to create servers.",
  "serverCreate.tab.new": "New server",
  "serverCreate.tab.import": "Import ZIP",
  "serverCreate.tab.modpack": "Modpack",
  "serverCreate.step.type": "Type & version",
  "serverCreate.step.config": "Config & EULA",
  "serverCreate.next": "Next",
  "serverCreate.back": "Back",
  "serverCreate.create": "Create server",
  "serverCreate.creating": "Creating…",
  "serverCreate.typeHeading": "Server type",
  "serverCreate.typeLoading": "Loading server types…",
  "serverCreate.typeLoadError":
    "Could not load the version catalog. Try refreshing.",
  "serverCreate.versionLabel": "Minecraft version",
  "serverCreate.versionLoading": "Loading versions…",
  "serverCreate.versionLoadError": "Could not load versions for this type.",
  "serverCreate.type.vanilla": "Vanilla",
  "serverCreate.type.paper": "Paper",
  "serverCreate.type.fabric": "Fabric",
  "serverCreate.type.forge": "Forge",
  "serverCreate.type.neoforge": "NeoForge",
  "serverCreate.typeSub.vanilla": "official",
  "serverCreate.typeSub.paper": "performance fork",
  "serverCreate.typeSub.fabric": "light modding",
  "serverCreate.typeSub.forge": "heavy modding",
  "serverCreate.typeSub.neoforge": "Forge fork",
  // The port field is direct-mode only.
  "serverCreate.portLabel": "Game port",
  "serverCreate.portHint": "Auto-suggested from the next free port.",
  "serverCreate.portChecking": "Checking port availability…",
  "serverCreate.portAvailable": "Port is available.",
  "serverCreate.portTaken": "Port is already in use.",
  "serverCreate.portOutOfRange": "Port is outside the allowed range.",
  "serverCreate.portCheckFailed": "Could not check that port.",
  "serverCreate.nameLabel": "Server name",
  "serverCreate.namePlaceholder": "survival",
  // A name is at most 100 characters, counted as the API counts them.
  "serverCreate.nameTooLong": "A server name can be at most {max} characters.",
  // Per-server resource allocation in the create wizard, mirroring the Settings
  // tab: a memory limit (MiB) and a soft CPU share (millicores). Both are
  // optional. A blank memory limit takes the operator default when one is set
  // (these three texts); otherwise it means the platform maximum or no limit,
  // worded by the Settings tab's texts.
  "serverCreate.memoryLimitLabel": "Memory limit (MiB)",
  "serverCreate.memoryLimitDefault": "Default",
  "serverCreate.memoryLimitHint":
    "Maximum memory for this server, in MiB. Leave blank to use the default.",
  "serverCreate.memoryLimitRange":
    "Enter a whole number between 512 and {max} MiB, or leave blank for the default.",
  "serverCreate.cpuAllocationLabel": "CPU allocation (millicores)",
  "serverCreate.cpuAllocationDefault": "Auto",
  "serverCreate.cpuAllocationHint":
    "Soft share of CPU for this server, in millicores (1000 = one core). A relative weight under load, not a hard cap — the server can use more when the host is idle. Leave blank for auto.",
  "serverCreate.cpuAllocationRange":
    "Enter a whole number between 100 and 128000 millicores, or leave blank for auto.",
  "serverCreate.slugLabel": "Join address name (optional)",
  "serverCreate.slugPlaceholder": "e.g. myserver",
  "serverCreate.slugHint":
    "Lowercase letters, numbers and hyphens only. Leave blank to generate a random address.",
  "serverCreate.slugInvalid":
    "Must be a valid DNS label: lowercase letters, digits, hyphens; cannot start or end with a hyphen.",
  "serverCreate.propsHeading": "server.properties overrides",
  "serverCreate.propsHint":
    "Optional. Keys written into server.properties on first boot.",
  "serverCreate.propKeyPlaceholder": "key (e.g. motd)",
  "serverCreate.propValuePlaceholder": "value",
  "serverCreate.propAdd": "Add override",
  "serverCreate.propRemove": "Remove",
  "serverCreate.eulaLabel": "I accept the Minecraft EULA.",
  "serverCreate.eulaWarning":
    "Without accepting the EULA the server is created but cannot start until you accept it later.",
  "serverCreate.error.port_taken":
    "That game port is already in use. Pick another.",
  "serverCreate.error.port_out_of_range":
    "That game port is outside the allowed range.",
  "serverCreate.error.server_name_exists":
    "A server with that name already exists in this community.",
  "serverCreate.error.invalid_server_name": "That server name is not allowed.",
  "serverCreate.error.unknown_version":
    "That version is not available for this type.",
  "serverCreate.error.invalid_memory_limit":
    "The memory limit must be a whole number of at least 512 MiB, and no more than the maximum that this deployment allows.",
  "serverCreate.error.invalid_cpu_allocation":
    "The CPU allocation must be a whole number between 100 and 128000 millicores.",
  "serverCreate.error.invalid_slug":
    "That join address name is not valid. Use lowercase letters, digits and hyphens only.",
  "serverCreate.error.slug_taken":
    "That join address name is already in use. Choose another.",
  // The API's config-blob guard, and its refusal of a lone surrogate as a
  // `validation_error`. Only the size ceiling of the former is reachable from
  // this wizard: it posts a flat object whose values are the raw override
  // strings plus the two range-checked numbers, so no value can be `null` and
  // nothing nests — `config_null_value` and `config_invalid_shape` need a
  // JSON-typed value, which only a number's row in Settings parses. Size and
  // lone surrogates ride through verbatim from what was typed or pasted.
  "serverCreate.error.config_too_large":
    "The server.properties overrides are too large. Keep them under 64 KiB in total — shorten or remove some values.",
  "serverCreate.error.config_lone_surrogate":
    "An override key or value contains a broken character — often half of an emoji left behind by a copy-paste. Retype or remove that text.",
  // 503 seed_failed: the row committed but its working set did not finish, so
  // the server exists and cannot start.
  "serverCreate.error.seed_failed":
    "The server was created, but its creation did not finish, so it cannot be started. Delete it and create it again.",
  // 503 seed_failed with no server_id: a delete removed the server before its
  // creation finished, so there is nothing to open or delete.
  "serverCreate.error.seed_failed_deleted":
    "The server was created, but it was deleted before its creation finished, so nothing is left. Create it again.",
  "serverCreate.error.port_range_exhausted":
    "Every game port in the allowed range is in use. Delete a server you no longer need, or ask a platform administrator to widen the port range.",
  "serverCreate.error.retired_config_key":
    "backup_interval_hours is no longer supported. Remove that override, and set up scheduled backups under Schedules once the server exists.",
  "serverCreate.error.catalog_unavailable":
    "The version catalog cannot be reached, so the version could not be checked. Please try again later.",
  // 507: the API's temporary directory is full.
  "serverCreate.error.insufficient_storage":
    "The platform has no temporary disk space left for this, so no server was created. Ask a platform administrator to free some space.",
  "serverCreate.error.invalid_snapshot_interval":
    "snapshot_interval_seconds cannot be set from this form. Remove that override, and set it in the server's Settings once the server exists.",
  "serverCreate.genericError": "Could not create the server. Please try again.",
  "serverCreate.import.heading": "Import from a ZIP",
  // Where the archive comes from: an export names its own type and version, and
  // an archive from elsewhere is given them, or has them detected.
  "serverCreate.import.sourceLabel": "The archive is",
  "serverCreate.import.sourceExport": "An export from this system",
  "serverCreate.import.sourceElsewhere":
    "A server folder or world from elsewhere",
  // What the tab says of an export: a lead and a list under the source choice,
  // and hints under the name field and the file picker. Its config and backup
  // retention carry over, and a config value this instance refuses is dropped
  // to its default. The schedules it carries come over disabled; an export
  // made without schedule:read carries none.
  "serverCreate.import.lead":
    "Upload a ZIP exported from another instance. Its files, settings, backup retention and EULA acceptance carry over.",
  "serverCreate.import.schedulesOff":
    "Schedules arrive turned off. Turn on the ones you want in the Schedules tab.",
  "serverCreate.import.settingDefault":
    "A setting this instance does not allow, such as a memory limit over its maximum, takes this instance's default.",
  // The export names its source server; the import takes the name typed.
  "serverCreate.import.nameHint": "Replaces the name in the export.",
  // The import's caps. Its descriptor is a member too, so a server of 10,000
  // files is one past the 10,000-member cap, and its bytes count toward the 8
  // GiB.
  "serverCreate.import.fileHint": "Up to 8 GiB and fewer than 10,000 files.",
  // An archive with no export_metadata.json: a world is written under world/.
  "serverCreate.import.leadElsewhere":
    "Upload a ZIP of a server folder (it holds server.properties) or of a world (it holds level.dat). Either may sit at the top of the ZIP or inside its one top-level folder.",
  "serverCreate.import.worldFolder":
    "A world goes into the server's world/ folder.",
  "serverCreate.import.filesCarryOver":
    "The folder's files carry over, eula.txt included.",
  // {tab} is the content tab's label on the server page of the type picked:
  // Mods or Plugins. While the type is left to detect, the list names both.
  "serverCreate.import.pluginsListed":
    "Jars in mods/ or plugins/ are listed in the {tab} tab.",
  "serverCreate.import.pluginsListedEither":
    "Jars in mods/ or plugins/ are listed in the {mods} or {plugins} tab.",
  // Its jars get plugin rows, each read whole, so each is held to the plugin
  // cap. Folder entries count toward the 10,000.
  "serverCreate.import.fileHintElsewhere":
    "Up to 8 GiB of files and 10,000 entries, folders included. Each jar in mods/ or plugins/ up to 512 MiB.",
  // The first type card and version option of an archive from elsewhere: the
  // field is not sent, and the API detects it.
  "serverCreate.import.detect": "Detect from the archive",
  "serverCreate.import.detectSub": "From its files and its world",
  // Under the type and version pickers. A field left to detect is detected:
  // the type from a server folder's names, the version from its world's
  // level.dat.
  "serverCreate.import.detectHint":
    "The type is detected from the folder's files (Forge, Fabric, Paper or vanilla), the version from the world's level.dat. Choose here when either cannot be detected or should be another.",
  "serverCreate.import.fileLabel": "Archive (.zip)",
  "serverCreate.import.submit": "Import server",
  "serverCreate.import.importing": "Importing…",
  "serverCreate.import.noFile": "Choose a ZIP file to import.",
  "serverCreate.import.error.invalid_export_metadata":
    "That archive's export_metadata.json is not one this system can read. Nothing was created.",
  // The archive's fields and its descriptor disagree. Each names the control
  // that fixes it.
  "serverCreate.import.error.descriptor_present":
    "That archive is an export from this system, which names its own type and version. Choose “An export from this system” and import again. Nothing was created.",
  "serverCreate.import.error.missing_server_type":
    "The server type of that archive could not be detected, so nothing was created. Choose “A server folder or world from elsewhere”, pick its type and import again. A world does not say what ran it, and a folder's files may not tell.",
  "serverCreate.import.error.missing_mc_version":
    "The version of that archive could not be detected from its world's level.dat. Pick the server's type, then its version, and import again. Nothing was created.",
  // A version the catalog does not offer for the type: one an export names, or
  // one detected from a world, a snapshot's say, with nothing picked. The
  // create tab's text assumes the user picked it.
  "serverCreate.import.error.unknown_version":
    "The version that archive names, or that its world holds, is not one this system offers for its type: a snapshot's, say. For a server folder or world from elsewhere, pick its type and a version, and import again. Nothing was created.",
  "serverCreate.import.error.unrecognized_archive_layout":
    "That archive is neither a server folder nor a world: neither its top nor its one top-level folder holds server.properties or level.dat. Nothing was created.",
  // Also an entry whose name carries a control character, which no server file
  // may carry, or an entry below another one that is a file.
  "serverCreate.import.error.invalid_archive":
    "That file could not be read as a ZIP archive. It may be damaged, incomplete or password-protected, an entry's name may carry a control character, or one path may be both a file and a folder. Nothing was created.",
  // The import guard refuses any member stored UNDER the root server.properties
  // path; publishing it would stand a directory where the platform keeps a
  // file. A zip's own directory entries are skipped before the guard, so the
  // offending member is always a plain file. The Backups string has to name
  // both shapes a tar can carry — a directory member and a file under it — so
  // this one stays separate and names the single entry a zip can carry, which
  // is the one the operator can see and delete.
  "serverCreate.import.error.platform_managed_path":
    "That archive stores a file under server.properties/, but the platform keeps a plain file at that path. Remove or move that entry and import again.",
  "serverCreate.import.error.reserved_name":
    "That archive has an entry at the server's top level whose name starts with .mcsd_generation. Such names are reserved for the platform. Remove or rename that entry and import again.",
  // An entry the member-name rule refuses, before the row is created.
  "serverCreate.import.error.path_too_deep":
    "That archive has an entry nested deeper than 128 folders. Move it to a shallower folder and import again.",
  "serverCreate.import.error.name_too_long":
    "That archive has an entry whose name is longer than 255 bytes. Rename that entry and import again.",
  "serverCreate.import.error.path_too_long":
    "That archive has an entry whose path is longer than 847 bytes. Shorten its path and import again.",
  // The import assigns the join address itself, so a 409 here is never the
  // operator's input: another server claimed that address between the import
  // picking it and the row committing. Nothing was created, and a fresh address
  // is drawn on the next attempt — so the message asks for a plain retry rather
  // than pointing at a field the import tab does not have.
  "serverCreate.import.error.slug_taken":
    "Another server took this server's join address while the import was running. Nothing was created — import again to get a new one.",
  "serverCreate.import.error.upload_busy":
    "Too many archive uploads are being checked right now. Nothing was created. Please try again shortly.",
  // 503 seed_failed: the row committed but the archive's publish or its plugin
  // rows did not finish, so the server cannot start.
  "serverCreate.import.error.seed_failed":
    "The server was created, but the import did not finish, so the server is incomplete. Delete it and import it again.",
  // 503 bedrock_port_range_exhausted: left as by seed_failed, by a Geyser that
  // found every Bedrock port in use.
  "serverCreate.import.error.bedrock_port_range_exhausted":
    "The server was created but is incomplete: it has Geyser and no Bedrock port is free. First remove Geyser from a server that does not need it, or have a platform administrator widen the range. Then delete this server and import it again.",
  // 503 seed_failed with no server_id: a delete removed the server before the
  // import finished, so there is nothing to open or delete.
  "serverCreate.import.error.seed_failed_deleted":
    "The server was created, but it was deleted before the import finished, so nothing is left. Import it again.",
  "serverCreate.import.error.noAnswer":
    "No answer came back, so the import may still be running: a large archive can take several minutes. Check the server list before you try again.",
  // The caps of the source chosen. A server folder or world from elsewhere has
  // its jars read whole, so each is held to the plugin cap, and its folders
  // count toward the 10,000.
  "serverCreate.import.tooLarge":
    "That archive is over a limit, so nothing was created. Limits: 8 GiB of files, fewer than 10,000 files, and 4 MiB for server.properties once the new port and RCON settings are written.",
  "serverCreate.import.tooLargeElsewhere":
    "That archive is over a limit, so nothing was created. Limits: 8 GiB of files, 10,000 entries counting folders, 4 MiB for server.properties once the new port and RCON settings are written, and 512 MiB per jar in mods/ or plugins/.",
  // Modpack tab. The server takes the pack's type and version; the loader build
  // it runs is the one the platform resolves.
  "serverCreate.modpack.heading": "Create from a Modrinth modpack",
  "serverCreate.modpack.lead":
    "The server gets the pack's Minecraft version, loader (Fabric or Forge), mods and other files.",
  // A mod the pack's env or its Modrinth project marks unsupported on a
  // server: a plugin row with side client, not deployed.
  "serverCreate.modpack.clientOnly":
    "Client-only mods are recorded but not installed.",
  "serverCreate.modpack.loaderBuild":
    "The loader build may differ from the one the pack names.",
  "serverCreate.modpack.source": "Source",
  "serverCreate.modpack.sourceSearch": "Search Modrinth",
  "serverCreate.modpack.sourceUpload": "Upload a .mrpack file",
  "serverCreate.modpack.searchLabel": "Search modpacks",
  "serverCreate.modpack.searchPlaceholder": "Search modpacks…",
  "serverCreate.modpack.searchLoading": "Searching…",
  "serverCreate.modpack.searchError":
    "Could not search Modrinth. Please try again later.",
  "serverCreate.modpack.versionsLoading": "Loading versions…",
  "serverCreate.modpack.versionsError":
    "Could not load this modpack's versions. Please try again later.",
  "serverCreate.modpack.versionMeta": "{loaders} for Minecraft {versions}",
  "serverCreate.modpack.loaderUnsupported":
    "A server can be created only from a pack for Fabric or Forge.",
  "serverCreate.modpack.fileLabel": "Modpack file (.mrpack)",
  "serverCreate.modpack.running":
    "Creating a server from a modpack downloads every file of the pack, which can take several minutes for a large one. The server appears in the server list once it is done.",
  "serverCreate.created": "Server “{name}” created.",
  "serverCreate.modpack.created":
    "Server created: {mods} {mods:mod|mods}, {clientOnly} client-only and not installed. The pack asks for {loader} {loaderVersion}.",
  // No answer came: a lost connection, or a proxy that gave up, such as the
  // tunnel after 125 seconds. The API runs the creation to its end.
  "serverCreate.modpack.error.noAnswer":
    "No answer came back, so the server may still be being created: a large modpack can take several minutes. It appears in the server list once it is done. Check there before you try again.",
  // A 413 with no problem body: a proxy in front of the API refused the body.
  "serverCreate.modpack.error.uploadTooLarge":
    "The upload was refused as too large before it reached the dashboard. If the pack is on Modrinth, pick it from the search instead: the dashboard then downloads it itself.",
  // An upload no progress event reported as whole. The browser re-sends a
  // request whose reused connection drops, so the API may still hold the
  // whole pack and be creating the server.
  "serverCreate.modpack.error.uploadFailed":
    "The upload stopped before it finished. Check the server list before you try again. For a large pack on Modrinth, pick it from the search instead: the dashboard then downloads it itself.",
  "serverCreate.modpack.error.file_too_large":
    "That modpack is over a limit, so nothing was created. Limits: 512 MiB for the .mrpack, 10,000 entries, 1 GiB unpacked, 512 MiB per jar in its overrides, and 4 MiB for server.properties once the new port and RCON settings are written.",
  "serverCreate.modpack.error.modpack_too_large":
    "That modpack lists too much to install. Its index may be at most 2 MiB, and list at most 2,000 files and 2 GiB to download. Nothing was created.",
  "serverCreate.modpack.error.invalid_archive":
    "That file could not be read as a modpack archive. It may be damaged, incomplete or password-protected. Nothing was created.",
  "serverCreate.modpack.error.invalid_modpack_index":
    "That file is not a valid Modrinth modpack: its modrinth.index.json is missing or malformed. Nothing was created.",
  "serverCreate.modpack.error.unsupported_modpack_loader":
    "This modpack is for {loaders}. A server can be created only from a pack for one loader, Fabric or Forge. Nothing was created.",
  "serverCreate.modpack.error.unsupported_modpack_loader_none":
    "This modpack names no mod loader. A server can be created only from a pack for Fabric or Forge. Nothing was created.",
  "serverCreate.modpack.error.modpack_host_not_allowed":
    "A file of this modpack is to be downloaded from {host}. Files are downloaded only over HTTPS from cdn.modrinth.com. Nothing was created.",
  "serverCreate.modpack.error.modpack_host_not_allowed_unnamed":
    "A file of this modpack has no download address over HTTPS on cdn.modrinth.com, the only host files are downloaded from. Nothing was created.",
  "serverCreate.modpack.error.unknown_version":
    "This modpack is for a Minecraft version that the version catalog does not offer for its loader. Nothing was created.",
  "serverCreate.modpack.error.invalid_path":
    "This modpack has a file at a path a server cannot hold, such as one outside the server's folder, a link, or a path that is both a file and a folder. Nothing was created.",
  "serverCreate.modpack.error.platform_managed_path":
    "This modpack puts a file under server.properties/, but the platform keeps a plain file at that path. Nothing was created.",
  "serverCreate.modpack.error.reserved_name":
    "This modpack has a top-level file whose name starts with .mcsd_generation, which is reserved for the platform. Nothing was created.",
  "serverCreate.modpack.error.path_too_deep":
    "This modpack has a file nested deeper than 128 folders. Nothing was created.",
  "serverCreate.modpack.error.name_too_long":
    "This modpack has a file whose name is longer than 255 bytes. Nothing was created.",
  "serverCreate.modpack.error.path_too_long":
    "This modpack has a file whose path is longer than 847 bytes. Nothing was created.",
  "serverCreate.modpack.error.invalid_filename":
    "This modpack has a mod jar whose file name cannot name a mod here, such as one too long. Nothing was created.",
  "serverCreate.modpack.error.checksum_mismatch":
    "A file downloaded for this modpack did not match its checksum, so nothing was created. Please try again; if it happens again, the pack's files on Modrinth may have changed.",
  "serverCreate.modpack.error.catalog_upstream_failed":
    "Modrinth did not answer, or a download from it failed or took too long. Nothing was created. Please try again later.",
  "serverCreate.modpack.error.catalog_project_not_found":
    "That modpack or version is no longer on Modrinth, or the version has no .mrpack file. Nothing was created.",
  "serverCreate.modpack.error.storage_unavailable":
    "The mod cache could not be written, so nothing was created. Please try again later.",
  "serverCreate.modpack.error.plugin_cache_store_unavailable":
    "This dashboard's storage has no mod cache, so it cannot create a server from a modpack. Ask a platform administrator.",
  // The creation assigns the port and the join address itself.
  "serverCreate.modpack.error.address_taken":
    "Another server took the game port or join address picked for this server while it was being created. Nothing was created. Try again to get a new one.",
  "serverCreate.modpack.error.slug_exhausted":
    "No free join address could be found for this server. Nothing was created. Please try again.",
  // 503 seed_failed: the row committed but the creation did not finish.
  "serverCreate.modpack.error.seed_failed":
    "The server was created, but its creation from the modpack did not finish, so the server is incomplete. Delete it and create it again.",
  "serverCreate.modpack.error.bedrock_port_range_exhausted":
    "The server was created but is incomplete: it has Geyser and no Bedrock port is free. First remove Geyser from a server that does not need it, or have a platform administrator widen the range. Then delete this server and create it again.",

  // Community settings (WEBUI_SPEC.md 6.10).
  "communitySettings.loading": "Loading…",
  "communitySettings.loadError":
    "Could not load this community. Try refreshing.",
  "communitySettings.breadcrumb": "Dashboard",
  "communitySettings.tab.members": "Members",
  "communitySettings.tab.roles": "Roles",
  "communitySettings.tab.grants": "Grants",
  "communitySettings.tab.groups": "Groups",
  "communitySettings.tab.audit": "Audit log",
  "communitySettings.tab.general": "General",

  "communitySettings.members.heading": "Members",
  "communitySettings.members.loading": "Loading members…",
  "communitySettings.members.loadError": "Could not load members.",
  "communitySettings.members.empty": "No members yet.",
  "communitySettings.members.colUsername": "Username",
  "communitySettings.members.colRoles": "Roles",
  "communitySettings.members.unknownUser": "(unknown user)",
  "communitySettings.members.add": "Add member…",
  "communitySettings.members.remove": "Remove",
  "communitySettings.members.unassignRole": "Remove role",
  "communitySettings.members.assignRole": "Assign role",
  "communitySettings.members.applyRoles": "Apply",
  "communitySettings.members.addDialogTitle": "Add a member",
  "communitySettings.members.addDialogBody":
    "Add an existing user to this community by their exact username.",
  "communitySettings.members.usernameLabel": "Username",
  "communitySettings.members.usernamePlaceholder": "username",
  "communitySettings.members.addSubmit": "Add member",
  "communitySettings.members.addEmpty": "Enter a username.",
  "communitySettings.members.errUserNotFound": "No user with that username.",
  "communitySettings.members.errAlreadyMember":
    "That user is already a member of this community.",
  "communitySettings.members.errGeneric":
    "Could not add the member. Please try again.",
  "communitySettings.members.added": "Member added.",
  "communitySettings.members.removeDialogTitle": "Remove member",
  "communitySettings.members.removeDialogBody":
    "Removing this member revokes all their roles and per-server grants in this community. This cannot be undone.",
  "communitySettings.members.removeConfirm": "Remove member",
  "communitySettings.members.removed": "Member removed.",
  "communitySettings.members.removeError":
    "Could not remove the member. Please try again.",
  "communitySettings.members.roleError":
    "Could not update roles. Please try again.",
  "communitySettings.members.gone":
    "That user is no longer a member of the community.",
  "communitySettings.members.roleChangeGone":
    "The member has left the community, or the role no longer exists.",
  "communitySettings.members.errLastOwner":
    "A community needs at least one Owner. Give the Owner role to another member first.",

  // Audit tab (WEBUI_SPEC.md 6.10).
  "communitySettings.audit.heading": "Audit log",
  "communitySettings.audit.loading": "Loading audit log…",
  "communitySettings.audit.loadError": "Could not load the audit log.",
  "communitySettings.audit.empty": "No matching audit entries.",
  "communitySettings.audit.count": "Audit entries on this page: {count}",
  "communitySettings.audit.filterOperation": "Operation",
  "communitySettings.audit.filterOperationPlaceholder": "e.g. server:start",
  "communitySettings.audit.filterActor": "Actor ID",
  "communitySettings.audit.filterActorPlaceholder": "user id",
  "communitySettings.audit.filterActorInvalid": "must be a user id (UUID)",
  "communitySettings.audit.filterSince": "Since",
  "communitySettings.audit.filterUntil": "Until",
  "communitySettings.audit.apply": "Apply filters",
  "communitySettings.audit.colTime": "Time",
  "communitySettings.audit.colActor": "Actor",
  "communitySettings.audit.colOperation": "Operation",
  "communitySettings.audit.colOutcome": "Outcome",
  "communitySettings.audit.colTarget": "Target",
  "communitySettings.audit.outcome.success": "Success",
  "communitySettings.audit.outcome.denied": "Denied",
  "communitySettings.audit.outcome.error": "Error",
  "communitySettings.audit.systemActor": "(system)",
  "communitySettings.audit.unknownActor": "(unknown user)",
  "communitySettings.audit.details": "{time}, details",
  "communitySettings.audit.operationCode": "Operation code",
  "communitySettings.audit.filterByActor": "Filter by this actor",
  "communitySettings.audit.filterByOperation": "Filter by this operation",
  "communitySettings.audit.prev": "Previous",
  "communitySettings.audit.next": "Next",
  // Human-readable labels for the audit `operation` codes (the
  // `<resource>:<action>` constants in api audit/domain/operations.py) and the
  // `target_type` prefixes. An unmapped code falls back to its raw value
  // (auditShared.tsx), so the table never breaks on a code this dictionary
  // lacks.
  "communitySettings.audit.op.auth:login": "Sign in",
  "communitySettings.audit.op.auth:logout": "Sign out",
  "communitySettings.audit.op.auth:register": "Register account",
  "communitySettings.audit.op.auth:refresh": "Refresh session",
  "communitySettings.audit.op.auth:refresh_reuse": "Refresh token reuse",
  "communitySettings.audit.op.auth:session_restore": "Restore session",
  "communitySettings.audit.op.auth:password_change": "Change password",
  "communitySettings.audit.op.auth:profile_update": "Update profile",
  "communitySettings.audit.op.auth:account_delete": "Delete account",
  "communitySettings.audit.op.auth:session_revoke": "Revoke session",
  "communitySettings.audit.op.user:create": "Create user",
  "communitySettings.audit.op.user:deactivate": "Deactivate user",
  "communitySettings.audit.op.user:reactivate": "Reactivate user",
  "communitySettings.audit.op.user:delete": "Delete user",
  "communitySettings.audit.op.user:platform_admin_grant":
    "Grant platform admin",
  "communitySettings.audit.op.user:platform_admin_revoke":
    "Revoke platform admin",
  "communitySettings.audit.op.community:provision": "Create community",
  "communitySettings.audit.op.community:update": "Update community",
  "communitySettings.audit.op.community:delete": "Delete community",
  "communitySettings.audit.op.member:add": "Add member",
  "communitySettings.audit.op.member:remove": "Remove member",
  "communitySettings.audit.op.role:assign": "Assign role",
  "communitySettings.audit.op.role:unassign": "Unassign role",
  "communitySettings.audit.op.role:create": "Create role",
  "communitySettings.audit.op.role:update": "Update role",
  "communitySettings.audit.op.role:delete": "Delete role",
  "communitySettings.audit.op.grant:create": "Create grant",
  "communitySettings.audit.op.grant:revoke": "Revoke grant",
  "communitySettings.audit.op.server:create": "Create server",
  "communitySettings.audit.op.server:update": "Update server",
  "communitySettings.audit.op.server:delete": "Delete server",
  "communitySettings.audit.op.server:start": "Start server",
  "communitySettings.audit.op.server:stop": "Stop server",
  "communitySettings.audit.op.server:restart": "Restart server",
  "communitySettings.audit.op.server:command": "Send console command",
  "communitySettings.audit.op.server:release_without_snapshot":
    "Release server without final save",
  // A start that kept the instance its Worker already ran, instead of launching
  // one from the saved world.
  "communitySettings.audit.op.server:adopt_instance":
    "Take over running server instance",
  // A platform admin's stop or delete from the admin cleanup routes.
  "communitySettings.audit.op.server:admin_stop":
    "Stop server (platform admin)",
  "communitySettings.audit.op.server:admin_delete":
    "Delete server (platform admin)",
  // A platform admin choosing the server's Worker, or Automatic.
  "communitySettings.audit.op.server:set_worker": "Choose server Worker",
  // A platform admin clearing the hold of a server whose world a host found
  // damaged, once it is recovered.
  "communitySettings.audit.op.server:admin_clear_torn_working_set":
    "Clear damaged-world hold (platform admin)",
  "communitySettings.audit.op.server:export": "Export server",
  "communitySettings.audit.op.server:import": "Import server",
  "communitySettings.audit.op.backup:create": "Create backup",
  "communitySettings.audit.op.backup:restore": "Restore backup",
  "communitySettings.audit.op.backup:delete": "Delete backup",
  "communitySettings.audit.op.backup:upload": "Upload backup",
  "communitySettings.audit.op.backup:download": "Download backup",
  "communitySettings.audit.op.backup:force_restore": "Restore damaged backup",
  "communitySettings.audit.op.backup:set_retention": "Set backup retention",
  "communitySettings.audit.op.backup:clear_retention": "Clear backup retention",
  // The integrity check's verdicts and its repair.
  "communitySettings.audit.op.backup:quarantine": "Mark backup damaged",
  "communitySettings.audit.op.snapshot:quarantine":
    "Mark server snapshot damaged",
  "communitySettings.audit.op.backup:mark_unreadable": "Mark backup unreadable",
  "communitySettings.audit.op.backup:delete_dangling":
    "Delete backup with missing file",
  "communitySettings.audit.op.file:write": "Edit file",
  "communitySettings.audit.op.file:rollback": "Roll back file",
  "communitySettings.audit.op.file:upload": "Upload file",
  "communitySettings.audit.op.file:download": "Download file",
  "communitySettings.audit.op.file:rename": "Rename file",
  "communitySettings.audit.op.file:delete": "Delete file",
  "communitySettings.audit.op.file:mkdir": "Create folder",
  "communitySettings.audit.op.file:search": "Search files",
  "communitySettings.audit.op.version:refresh": "Refresh version catalog",
  "communitySettings.audit.op.version:jar_gc": "Free up disk space",
  "communitySettings.audit.op.worker:drain_set": "Drain worker",
  "communitySettings.audit.op.worker:drain_clear": "Undrain worker",
  "communitySettings.audit.op.group:create": "Create player group",
  "communitySettings.audit.op.group:update": "Update player group",
  "communitySettings.audit.op.group:delete": "Delete player group",
  "communitySettings.audit.op.group:player_add": "Add player to group",
  "communitySettings.audit.op.group:player_remove": "Remove player from group",
  "communitySettings.audit.op.group:attach": "Apply player group",
  "communitySettings.audit.op.group:detach": "Remove player group",
  "communitySettings.audit.op.schedule:create": "Create schedule",
  "communitySettings.audit.op.schedule:update": "Update schedule",
  "communitySettings.audit.op.schedule:delete": "Delete schedule",
  "communitySettings.audit.op.schedule:run": "Run schedule",
  "communitySettings.audit.op.resource_pack:upload": "Upload resource pack",
  "communitySettings.audit.op.resource_pack:delete": "Delete resource pack",
  "communitySettings.audit.op.resource_pack:download": "Download resource pack",
  "communitySettings.audit.op.resource_pack:assign": "Assign resource pack",
  "communitySettings.audit.op.resource_pack:unassign": "Unassign resource pack",
  "communitySettings.audit.targetType.community": "Community",
  "communitySettings.audit.targetType.user": "User",
  "communitySettings.audit.targetType.role": "Role",
  "communitySettings.audit.targetType.grant": "Grant",
  "communitySettings.audit.targetType.server": "Server",
  "communitySettings.audit.targetType.backup": "Backup",
  "communitySettings.audit.targetType.worker": "Worker",
  "communitySettings.audit.targetType.file": "File",
  "communitySettings.audit.targetType.group": "Player group",
  "communitySettings.audit.targetType.resource_pack": "Resource pack",
  "communitySettings.audit.targetType.schedule": "Schedule",

  "communitySettings.roles.heading": "Roles",
  "communitySettings.roles.loading": "Loading roles…",
  "communitySettings.roles.loadError": "Could not load roles.",
  "communitySettings.roles.empty": "No roles yet.",
  "communitySettings.roles.create": "New role…",
  "communitySettings.roles.preset": "Preset",
  "communitySettings.roles.edit": "Edit",
  "communitySettings.roles.delete": "Delete",
  "communitySettings.roles.createDialogTitle": "New role",
  "communitySettings.roles.editDialogTitle": "Edit role",
  "communitySettings.roles.nameLabel": "Role name",
  "communitySettings.roles.namePlaceholder": "e.g. Moderator",
  "communitySettings.roles.permissionsLabel": "Permissions",
  "communitySettings.roles.selectAll": "Select all",
  "communitySettings.roles.save": "Save role",
  "communitySettings.roles.created": "Role created.",
  "communitySettings.roles.updated": "Role updated.",
  "communitySettings.roles.deleted": "Role deleted.",
  "communitySettings.roles.nameEmpty": "Enter a role name.",
  "communitySettings.roles.errNameTaken": "That name is already taken.",
  "communitySettings.roles.errInvalidName": "That name is not allowed.",
  "communitySettings.roles.errPreset": "Preset roles cannot be changed.",
  "communitySettings.roles.errChanged":
    "Someone else has changed this role's permissions. Cancel, then edit the role again.",
  "communitySettings.roles.errGeneric":
    "Could not save the role. Please try again.",
  "communitySettings.roles.deleteError":
    "Could not delete the role. Please try again.",
  "communitySettings.roles.gone": "That role no longer exists.",
  "communitySettings.roles.deleteDialogTitle": "Delete role",
  "communitySettings.roles.deleteDialogBody":
    "Deleting this role removes it from every member who holds it. This cannot be undone.",
  "communitySettings.roles.deleteConfirm": "Delete role",
  // Permission family group labels (WEBUI_SPEC.md 2.2).
  "communitySettings.roles.family.server": "Servers",
  "communitySettings.roles.family.file": "Files",
  "communitySettings.roles.family.backup": "Backups",
  "communitySettings.roles.family.schedule": "Schedules",
  "communitySettings.roles.family.member": "Members",
  "communitySettings.roles.family.role": "Roles",
  "communitySettings.roles.family.grant": "Grants",
  "communitySettings.roles.family.group": "Groups",
  "communitySettings.roles.family.community": "Community",
  "communitySettings.roles.family.audit": "Audit log",
  // Relay game session history.
  "communitySettings.roles.family.session": "Sessions",
  "communitySettings.roles.code.server:create": "Create",
  "communitySettings.roles.code.server:read": "Read",
  "communitySettings.roles.code.server:update": "Update",
  "communitySettings.roles.code.server:delete": "Delete",
  "communitySettings.roles.code.server:start": "Start",
  "communitySettings.roles.code.server:stop": "Stop",
  "communitySettings.roles.code.server:restart": "Restart",
  "communitySettings.roles.code.server:command": "Send command",
  "communitySettings.roles.code.file:read": "Read",
  "communitySettings.roles.code.file:edit": "Edit",
  "communitySettings.roles.code.file:history": "View history",
  "communitySettings.roles.code.file:rollback": "Roll back",
  "communitySettings.roles.code.backup:create": "Create",
  "communitySettings.roles.code.backup:read": "Read",
  "communitySettings.roles.code.backup:restore": "Restore",
  "communitySettings.roles.code.backup:delete": "Delete",
  "communitySettings.roles.code.backup:schedule": "Schedule",
  "communitySettings.roles.code.schedule:read": "Read",
  "communitySettings.roles.code.schedule:manage": "Manage",
  "communitySettings.roles.code.member:read": "Read",
  "communitySettings.roles.code.member:add": "Add",
  "communitySettings.roles.code.member:remove": "Remove",
  "communitySettings.roles.code.role:read": "Read",
  "communitySettings.roles.code.role:manage": "Manage",
  "communitySettings.roles.code.grant:read": "Read",
  "communitySettings.roles.code.grant:manage": "Manage",
  "communitySettings.roles.code.group:read": "Read",
  "communitySettings.roles.code.group:manage": "Manage",
  "communitySettings.roles.code.community:read": "Read",
  "communitySettings.roles.code.community:update": "Update",
  "communitySettings.roles.code.community:delete": "Delete",
  "communitySettings.roles.code.audit:read": "Read",
  "communitySettings.roles.code.session:read": "Read",

  // Grants tab (WEBUI_SPEC.md 6.10): per-server permission grants.
  "communitySettings.grants.heading": "Grants",
  "communitySettings.grants.loading": "Loading grants…",
  "communitySettings.grants.loadError": "Could not load grants.",
  "communitySettings.grants.empty": "No grants yet.",
  "communitySettings.grants.create": "Grant access…",
  "communitySettings.grants.colMember": "Member",
  "communitySettings.grants.colServer": "Server",
  "communitySettings.grants.colPermissions": "Permissions",
  "communitySettings.grants.filterLabel": "Filter by member",
  "communitySettings.grants.filterAll": "All members",
  "communitySettings.grants.unknownUser": "(unknown user)",
  "communitySettings.grants.revoke": "Revoke",
  "communitySettings.grants.revoked": "Grant revoked.",
  "communitySettings.grants.revokeError":
    "Could not revoke the grant. Please try again.",
  "communitySettings.grants.gone": "That grant no longer exists.",
  "communitySettings.grants.revokeDialogTitle": "Revoke grant",
  "communitySettings.grants.revokeDialogBody":
    "This removes the member's per-server permissions on this server. This cannot be undone.",
  "communitySettings.grants.revokeConfirm": "Revoke grant",
  "communitySettings.grants.createDialogTitle": "Grant per-server access",
  "communitySettings.grants.createDialogBody":
    "Grant a member extra permissions on one server, beyond their roles.",
  "communitySettings.grants.memberLabel": "Member",
  "communitySettings.grants.memberPlaceholder": "Select a member",
  "communitySettings.grants.serverLabel": "Server",
  "communitySettings.grants.serverPlaceholder": "Select a server",
  "communitySettings.grants.permissionsLabel": "Permissions",
  "communitySettings.grants.createSubmit": "Create grant",
  "communitySettings.grants.created": "Grant created.",
  "communitySettings.grants.createIncomplete":
    "Pick a member, a server, and at least one permission.",
  "communitySettings.grants.createError":
    "Could not create the grant. Please try again.",
  "communitySettings.grants.targetGone":
    "The member or the server no longer exists.",
  "communitySettings.grants.errGrantExists":
    "This member already has a grant on this server. Revoke it first to grant different permissions.",

  "communitySettings.general.heading": "General",
  "communitySettings.general.nameLabel": "Community name",
  "communitySettings.general.save": "Save name",
  "communitySettings.general.saved": "Community renamed.",
  "communitySettings.general.nameTaken": "That name is already taken.",
  "communitySettings.general.invalidName": "That name is not allowed.",
  "communitySettings.general.saveError":
    "Could not rename the community. Please try again.",
  "communitySettings.general.dangerHeading": "Danger zone",
  "communitySettings.general.deleteTitle": "Delete community",
  "communitySettings.general.deleteDesc":
    "Deletes this community with its roles, memberships and player groups. Its servers must be deleted first.",
  "communitySettings.general.deleteButton": "Delete…",
  "communitySettings.general.deleteDialogTitle": "Delete community",
  "communitySettings.general.deleteDialogBody":
    "This permanently deletes the community with its roles, memberships and player groups. This cannot be undone. A community that still has servers is not deleted.",
  "communitySettings.general.deleteConfirm": "Delete community",
  "communitySettings.general.deletePrompt":
    "Type the community name to enable deletion",
  "communitySettings.general.deleted": "Community deleted.",
  "communitySettings.general.deleteError":
    "Could not delete the community. Please try again.",
  "communitySettings.general.deleteHasServers":
    "This community still has servers. Delete this community's servers first.",

  // Groups tab (WEBUI_SPEC.md 6.10).
  "communitySettings.groups.heading": "Player groups",
  "communitySettings.groups.loading": "Loading groups…",
  "communitySettings.groups.loadError": "Could not load groups.",
  "communitySettings.groups.empty": "No groups yet.",
  "communitySettings.groups.create": "New group…",
  "communitySettings.groups.kind.op": "op",
  "communitySettings.groups.kind.whitelist": "whitelist",
  "communitySettings.groups.memberCount": "{count:player|players}",
  "communitySettings.groups.expand": "Manage",
  "communitySettings.groups.collapse": "Close",
  "communitySettings.groups.rename": "Rename…",
  "communitySettings.groups.delete": "Delete",
  "communitySettings.groups.error": "Something went wrong. Please try again.",
  "communitySettings.groups.gone": "That group no longer exists.",
  "communitySettings.groups.attachmentGone":
    "The group or the server no longer exists, or the group is no longer applied to that server.",
  "communitySettings.groups.createDialogTitle": "New group",
  "communitySettings.groups.nameLabel": "Group name",
  "communitySettings.groups.namePlaceholder": "group name",
  "communitySettings.groups.kindLabel": "Kind",
  "communitySettings.groups.createSubmit": "Create group",
  "communitySettings.groups.nameEmpty": "Enter a group name.",
  "communitySettings.groups.errNameTaken":
    "A group with this name already exists.",
  "communitySettings.groups.errInvalidName": "That name is not allowed.",
  "communitySettings.groups.created": "Group created.",
  "communitySettings.groups.renameDialogTitle": "Rename group",
  "communitySettings.groups.renameSubmit": "Save name",
  "communitySettings.groups.renamed": "Group renamed.",
  "communitySettings.groups.deleteDialogTitle": "Delete group",
  "communitySettings.groups.deleteDialogBody":
    "Deleting this group removes it from every server it is applied to. This cannot be undone.",
  "communitySettings.groups.deleteConfirm": "Delete group",
  "communitySettings.groups.deleted": "Group deleted.",
  "communitySettings.groups.playersHeading": "Players",
  "communitySettings.groups.playersEmpty": "No players in this group yet.",
  "communitySettings.groups.removePlayer": "Remove",
  "communitySettings.groups.removePlayerDialogTitle": "Remove player",
  "communitySettings.groups.removePlayerDialogBody":
    "Are you sure you want to remove this player from the group?",
  "communitySettings.groups.removePlayerConfirm": "Remove player",
  "communitySettings.groups.playerRemoved": "Player removed.",
  "communitySettings.groups.addPlayer": "Add player",
  "communitySettings.groups.uuidLabel": "UUID",
  "communitySettings.groups.uuidPlaceholder": "player UUID",
  "communitySettings.groups.usernameLabel": "Username",
  "communitySettings.groups.usernamePlaceholder": "username",
  "communitySettings.groups.lookUp": "Look up",
  "communitySettings.groups.playerFieldsEmpty":
    "Enter a username and a UUID, or look the UUID up.",
  "communitySettings.groups.errInvalidPlayer":
    "That is not a valid player UUID.",
  "communitySettings.groups.errPlayerNotFound":
    "No Java Edition account has this name. Offline-mode and Bedrock players need their UUID typed.",
  "communitySettings.groups.errLookupFailed":
    "Mojang could not be reached. Try again, or type the UUID.",
  "communitySettings.groups.playerAdded": "Player added.",
  "communitySettings.groups.serversHeading": "Applied to servers",
  "communitySettings.groups.serversLoading": "Loading servers…",
  "communitySettings.groups.serversLoadError": "Could not load servers.",
  "communitySettings.groups.serversEmpty":
    "This group is not applied to any server yet.",
  "communitySettings.groups.detach": "Remove",
  "communitySettings.groups.detached": "Group removed from the server.",
  "communitySettings.groups.attachHeading": "Apply to a server",
  "communitySettings.groups.attachNoRead":
    "You do not have permission to view this community's servers.",
  "communitySettings.groups.attachEmpty":
    "Every community server already has this group applied.",
  "communitySettings.groups.attach": "Apply",
  "communitySettings.groups.attached": "Group applied to the server.",
  "communitySettings.groups.serverNameLoadError":
    "(could not load the server's name)",
  "communitySettings.groups.unknownServer": "(unknown server)",

  // Platform admin area (WEBUI_SPEC.md 6.12, Section 3).
  "admin.denied.title": "Platform administrators only",
  "admin.denied.body": "You do not have access to the platform admin area.",
  "admin.overview.subtitle":
    "Worker and global statistics — platform administrators only",
  "admin.overview.loading": "Loading platform statistics…",
  "admin.overview.loadError": "Could not load platform statistics.",
  "admin.overview.workers": "Workers",
  "admin.overview.workersOnline": "online",
  "admin.overview.workersDraining": "draining",
  "admin.overview.workersOffline": "offline",
  "admin.overview.servers": "Servers running",
  "admin.overview.serversHint": "reported running by workers",
  "admin.overview.backups": "Backups (global)",
  "admin.overview.jarPool": "Server downloads",
  "admin.overview.jars": "{count:jar|jars}",
  // Storage tile: the store's free space from GET /api/storage/capacity.
  "admin.overview.storage": "Storage",
  "admin.overview.storageFreeOf": "free of {total} ({percent}%)",
  "admin.overview.storageOk": "ok",
  "admin.overview.storageWarn": "low",
  "admin.overview.storageLow": "critical",
  "admin.overview.storageUnknown": "unknown",
  "admin.overview.storageWarnsBelow": "Warns below {percent}% free",
  "admin.overview.storageWarnBelow": "Below {percent}% free",
  "admin.overview.storageRefuseBelow":
    "Below {percent}% free: scheduled backups are skipped",
  "admin.overview.storageNotMeasured": "Not measured on this storage backend",
  "admin.overview.storageNoReadingYet": "No reading yet",
  "admin.overview.storageNoReadingSince": "No reading since {time}",
  "admin.overview.storageLoading": "Loading…",
  "admin.overview.storageLoadError": "Could not load the free space",
  "admin.overview.fleet": "All workers",
  "admin.overview.fleetWorker": "Worker",
  "admin.overview.fleetStatus": "Status",
  "admin.overview.fleetLoad": "Load",
  "admin.overview.fleetHeartbeat": "Heartbeat",
  "admin.overview.fleetEmpty": "No workers registered.",
  "admin.versions.subtitle":
    "Version catalog and shared server downloads — platform administrators only",
  "admin.versions.loading": "Loading version catalog…",
  "admin.versions.loadError": "Could not load the version catalog.",
  "admin.versions.catalog": "Server type catalog",
  "admin.versions.refreshAll": "Refresh all catalogs",
  "admin.versions.refresh": "Refresh",
  "admin.versions.refreshing": "Refreshing…",
  "admin.versions.type": "Server type",
  "admin.versions.count": "Versions",
  "admin.versions.latest": "Latest",
  "admin.versions.empty": "No server types catalogued.",
  "admin.versions.typeError": "unavailable",
  "admin.versions.refreshedAll": "Version lists will reload from upstream.",
  // Interpolated with the server type, e.g. "Refreshed catalog: paper".
  "admin.versions.refreshedOne": "Refreshed catalog: {type}",
  "admin.versions.refreshError": "Could not refresh the catalog.",
  "admin.versions.jarPool": "Server downloads",
  "admin.versions.jarPoolCached": "Downloaded JARs",
  "admin.versions.jarPoolSize": "Total size",
  "admin.versions.gc": "Free up disk space",
  "admin.versions.gcRunning": "Running…",
  "admin.versions.gcHint":
    "Deletes downloaded server JARs that no server uses any more.",
  "admin.versions.gcDialog.title": "Free up disk space?",
  "admin.versions.gcDialog.body":
    "This deletes downloaded server JARs that no live server uses. They are downloaded again when next needed.",
  "admin.versions.gcDialog.confirm": "Delete unused files",
  // Interpolated with freed bytes + deleted count, e.g.
  // "Freed 412 MiB by deleting 3 unused JARs.".
  "admin.versions.gcDone":
    "Freed {bytes} by deleting {count} unused {count:JAR|JARs}.",
  "admin.versions.gcError": "Could not free up disk space.",
  // A GC whose response has failed > 0: the JARs it could not delete stay
  // orphans, so the next pass tries them again (jar_gc.py). It says nothing of
  // the rest: a pass that stops after five failures in a row leaves orphans it
  // never reached, counted in neither total.
  "admin.versions.gcDoneWithFailures":
    "Freed {bytes} by deleting {count} unused {count:JAR|JARs}. {failed} could not be deleted; the next run tries {failed:it|them} again.",
  // 409 store_not_owned. One reason covers four refusals: the API never claimed
  // the store, or its owner marker cannot be read back, names no installation,
  // or names another one. The API's detail shown under this says which. A
  // storage that is missing is brought back first: claiming its stand-in would
  // take the missing files for gone. The steps are STORAGE.md Section 4.3's way
  // to settle a refusal, with their preconditions (this database should own the
  // store, and no other uses it) and what the claim then lets the GCs delete.
  "admin.versions.gcStoreNotOwned":
    "Nothing was deleted: the API could not confirm that the storage belongs to this dashboard's database.\nIf the storage is missing, such as a mount that is absent or a wrong path or bucket, bring it back and restart the API.\nThe steps below let the API's clean-ups delete every file in the storage that this database does not list. Take them only if this database should own the storage and no other dashboard uses it.\nStop every other API that uses the storage, and delete mcsd-owner.json from it if there is one.\nThen run python -m mc_server_dashboard_api.store_claim_cli and restart this API.",
  // Communities (WEBUI_SPEC.md 6.12).
  "admin.communities.subtitle":
    "All communities on the platform. Provisioning is admin-only; self-service creation is not supported.",
  "admin.communities.loading": "Loading communities…",
  "admin.communities.loadError": "Could not load communities.",
  "admin.communities.empty": "No communities yet.",
  "admin.communities.colName": "Name",
  "admin.communities.colId": "ID",
  "admin.communities.colMembers": "Members",
  "admin.communities.colServers": "Servers",
  "admin.communities.colActions": "Actions",
  "admin.communities.delete": "Delete",
  "admin.communities.deleteTitle": "Delete community",
  "admin.communities.deleteBody":
    "This permanently deletes the community with its members, roles and player groups. This cannot be undone. A community that still has servers is not deleted.",
  "admin.communities.deletePrompt": "Type the community name to confirm:",
  "admin.communities.deleteConfirm": "Delete community",
  "admin.communities.deleted": "Community deleted.",
  "admin.communities.deleteError": "Could not delete the community.",
  "admin.communities.deleteHasServers":
    "This community still has servers. Its servers must be deleted first.",
  // The cleanup of a community's servers: the admin sees each server's name and
  // state only, and may stop or delete it.
  "admin.communities.deleteNeedsEmpty": "Delete its servers first.",
  "admin.communities.servers": "View servers",
  "admin.communities.serversTitle": "Servers in {name}",
  "admin.communities.serversHint": "You see each server's name and state only.",
  // The cleanup, a numbered list under the hint.
  "admin.communities.serversStepStop":
    "Stop a server, and wait until it is stopped and released.",
  "admin.communities.serversStepDelete":
    "Delete it. Its latest backup and final archive stay in storage.",
  "admin.communities.serversStepCommunity":
    "Once no server is left, delete the community.",
  "admin.communities.serversLoading": "Loading servers…",
  "admin.communities.serversLoadError": "Could not load the servers.",
  "admin.communities.serversEmpty":
    "No servers left. The community can be deleted now.",
  // dashboard.lifecycle.finalSnapshotRefused for a platform admin who is not a
  // member: the release without saving is on the server's page, which only a
  // member can open.
  "admin.communities.stopFinalSnapshotRefused":
    "The host refused the final save again, so the server stays held. The save is retried automatically, and a later stop retries it at once. To free the server without it, a community member who may stop it can release it without saving.",
  "admin.communities.colState": "State",
  // A server held because host {worker} found its world damaged. Clear it only
  // once the world is recovered (STORAGE.md Section 4.7): a clear before the
  // world is moved aside is undone by the host's next refusal or registration.
  "admin.communities.tornHeld":
    "Held: Worker {worker} found the world damaged. Recover it (STORAGE.md Section 4.7), then clear the hold.",
  "admin.communities.tornClear": "Clear hold",
  "admin.communities.tornCleared": "Hold cleared. The server can start again.",
  "admin.communities.tornClearError": "Could not clear the hold.",
  "admin.communities.prev": "Previous",
  "admin.communities.next": "Next",
  "admin.communities.range": "{from}–{to} of {total}",
  "admin.communities.provision": "Provision community",
  "admin.communities.provisionSubmit": "Provision",
  "admin.communities.dialogTitle": "Provision community",
  "admin.communities.nameLabel": "Community name",
  "admin.communities.namePlaceholder": "e.g. Winter Server 2026",
  "admin.communities.ownerLabel": "Initial owner",
  "admin.communities.ownerPlaceholder": "Select an existing account…",
  "admin.communities.ownerHint":
    "The owner gets the preset Owner role (all community permissions).",
  "admin.communities.usersLoadError": "Could not load the user list.",
  // Truncation hint composed around the loaded/total counts, e.g.
  // "Showing the first 100 of 150 users." The owner picker requests the API
  // max page (100); when more accounts exist the later ones are omitted.
  "admin.communities.usersTruncated": "Showing the first {n} of {total} users.",
  "admin.communities.provisioned": "Community provisioned.",
  "admin.communities.errNameRequired": "Enter a community name.",
  "admin.communities.errOwnerRequired": "Select an initial owner.",
  "admin.communities.errNameTaken":
    "A community with that name already exists.",
  "admin.communities.errInvalidName": "That community name is not valid.",
  "admin.communities.errOwnerNotFound": "That owner account no longer exists.",
  "admin.communities.errGeneric": "Could not provision the community.",

  // Workers fleet page (WEBUI_SPEC.md 6.12).
  "admin.workers.subtitle":
    "Workers self-register over the control plane; drain to relocate servers before maintenance.",
  "admin.workers.loading": "Loading workers…",
  "admin.workers.loadError": "Could not load workers.",
  "admin.workers.empty": "No workers registered.",
  "admin.workers.colWorker": "Worker",
  "admin.workers.colStatus": "Status",
  "admin.workers.colVersion": "Version",
  "admin.workers.colDrivers": "Drivers",
  "admin.workers.colLoad": "Load",
  "admin.workers.colResources": "Resources",
  "admin.workers.colHeartbeat": "Heartbeat",
  // Above the table: the version GET /api/version reports.
  "admin.workers.apiVersion": "API version: {version}",
  // Beside a Worker's version when it and the API's are both release tags
  // and differ.
  "admin.workers.otherRelease": "not the API's release",
  "admin.workers.cpuCores": "c",
  "admin.workers.drain": "Drain",
  "admin.workers.undrain": "Undrain",
  // Beside the status of a drained Worker that is offline.
  "admin.workers.drainedTag": "drained",
  "admin.workers.drainDialogTitle": "Drain worker",
  "admin.workers.drainDialogBody":
    "Draining stops new placements on this worker and stops its running servers with a final snapshot so they can be restarted elsewhere.",
  "admin.workers.drainConfirm": "Drain worker",
  "admin.workers.undrainDialogTitle": "Undrain worker",
  "admin.workers.undrainDialogBody":
    "Undraining lets this worker accept new placements again.",
  "admin.workers.undrainConfirm": "Undrain worker",
  "admin.workers.drained": "Worker draining.",
  // Shown when servers_stopped > 0, interpolated with the count, e.g.
  // "Worker draining. 3 servers marked — keep this worker connected until each is stopped and unassigned."
  "admin.workers.drainedCount":
    "Worker draining. {count} {count:server|servers} marked — keep this worker connected until each is stopped and unassigned.",
  "admin.workers.drainDialogConvergenceWarning.lead":
    "Shutting this worker down before each of its servers is stopped and unassigned leaves them without a final snapshot, so changes since their last snapshot can be lost.",
  "admin.workers.drainDialogConvergenceWarning.connected":
    "Stops and final snapshots only run while the worker stays connected.",
  "admin.workers.drainDialogConvergenceWarning.keepUp":
    "Keep this worker up until every server that was assigned to it shows as stopped and unassigned. Check each server in the server list to confirm it has stopped.",
  "admin.workers.undrained": "Worker undrained.",
  "admin.workers.drainError": "Could not drain the worker.",
  "admin.workers.undrainError": "Could not undrain the worker.",
  "admin.workers.notice":
    "Draining stops new placements on the worker; running servers are stopped with a final snapshot and can be restarted elsewhere. Offline workers reappear automatically when they reconnect.",

  // Admin Users page (WEBUI_SPEC.md 6.12) — user lifecycle, admin flag,
  // create-user dialog.
  "admin.users.loading": "Loading users…",
  "admin.users.loadError": "Could not load users.",
  "admin.users.empty": "No users.",
  "admin.users.count": "{count:account|accounts}",
  "admin.users.colUsername": "Username",
  "admin.users.colEmail": "Email",
  "admin.users.colStatus": "Status",
  "admin.users.colAdmin": "Admin",
  "admin.users.colCreated": "Created",
  "admin.users.you": "you",
  "admin.users.statusActive": "active",
  "admin.users.statusDeactivated": "deactivated",
  "admin.users.adminYes": "admin",
  "admin.users.adminNo": "—",
  "admin.users.prev": "‹ prev",
  "admin.users.next": "next ›",
  "admin.users.range": "{from}–{to} of {total}",
  "admin.users.deactivate": "Deactivate",
  "admin.users.reactivate": "Reactivate",
  "admin.users.makeAdmin": "Make admin",
  "admin.users.revokeAdmin": "Revoke admin",
  "admin.users.delete": "Delete",
  "admin.users.deactivated": "User deactivated.",
  "admin.users.reactivated": "User reactivated.",
  "admin.users.adminGranted": "Platform admin granted.",
  "admin.users.adminRevoked": "Platform admin revoked.",
  "admin.users.deleted": "User deleted.",
  // The API allows self-revoke of your own admin flag (only the last active
  // admin is protected); confirm before the operator locks themselves out.
  "admin.users.selfRevokeTitle": "Revoke your own admin?",
  "admin.users.selfRevokeBody":
    "You are about to revoke your own platform-admin access. You will lose access to the admin area immediately.",
  "admin.users.selfRevokeConfirm": "Revoke my admin",
  "admin.users.deleteTitle": "Delete user",
  "admin.users.deleteBody":
    "This permanently deletes the account. Type the username to confirm.",
  "admin.users.deletePrompt": "Username",
  "admin.users.deleteConfirm": "Delete user",
  // Conflict reasons the lifecycle routes return (admin_users.py).
  "admin.users.error.self_target":
    "You cannot do that to your own account here — use the account page.",
  "admin.users.error.last_platform_admin":
    "Cannot remove the last active platform admin.",
  "admin.users.error.owns_community":
    "This user owns a community and cannot be deleted.",
  "admin.users.error.not_found": "That user no longer exists.",
  "admin.users.error.generic": "The action could not be completed.",
  "admin.users.create": "Create user",
  "admin.users.createTitle": "Create user",
  "admin.users.createSubmit": "Create",
  "admin.users.createSubmitting": "Creating…",
  "admin.users.created": "User created.",
  "admin.users.usernameLabel": "Username",
  "admin.users.emailLabel": "Email",
  "admin.users.passwordLabel": "Password",
  "admin.users.passwordHint":
    "16 characters is always long enough. A shorter password may need mixed cases, digits, or symbols.",

  // Admin global Audit page (WEBUI_SPEC.md 6.12). The filter row, table and
  // paging strings are shared with the community Audit tab
  // (communitySettings.audit.*).
  "admin.audit.filterCommunity": "Community",
  "admin.audit.filterCommunityAll": "All communities",
  "admin.audit.filterCommunityUnlisted": "Not in the list: {id}",
  "admin.audit.colCommunity": "Community",
  // Truncation hint composed around the loaded/total counts, e.g. "Showing the
  // first 100 of 150 communities." The picker requests the API max page (100);
  // when more communities exist the later ones are omitted.
  "admin.audit.communitiesTruncated":
    "Showing the first {n} of {total} communities.",

  // Plugins tab (WEBUI_SPEC.md 6.14).
  "serverDetail.tab.plugins": "Plugins",
  // Loader-aware tab label + noun: Fabric/Forge/NeoForge servers manage mods,
  // Paper manages plugins. Three grammatical forms feed the `{…}` placeholders
  // in the tab strings: `{nouns}` lowercase plural, `{noun}` lowercase
  // singular, `{Noun}` capitalized singular (Japanese has one invariant form).
  "serverDetail.tab.mods": "Mods",
  "plugins.contentNoun.plural.plugins": "plugins",
  "plugins.contentNoun.plural.mods": "mods",
  "plugins.contentNoun.singular.plugins": "plugin",
  "plugins.contentNoun.singular.mods": "mod",
  "plugins.contentNoun.singularCap.plugins": "Plugin",
  "plugins.contentNoun.singularCap.mods": "Mod",
  "plugins.loading": "Loading {nouns}…",
  "plugins.loadError": "Could not load {nouns}.",
  "plugins.noRead": "You do not have permission to view {nouns}.",
  "plugins.empty": "No {nouns} installed.",
  "plugins.unsupported": "This server type does not support plugins or mods.",
  "plugins.serverNotStopped": "Stop the server to manage {nouns}.",
  // Bedrock companion hint: shown on Paper servers only when the deployment's
  // Bedrock gate (/api/meta bedrock_enabled) is on AND Geyser is already
  // installed. The catalog's GeyserMC source offers Floodgate-Spigot, so the
  // hint leads with the one-click install and keeps the manual jar download as
  // a fallback.
  "plugins.bedrockHint.text":
    "Bedrock players also need Floodgate. Install Floodgate-Spigot in one click from the plugin catalog, or download its jar from the",
  "plugins.bedrockHint.link": "GeyserMC download page",
  "plugins.col.name": "Name",
  "plugins.col.version": "Version",
  "plugins.col.source": "Source",
  "plugins.col.side": "Runs on",
  "plugins.col.status": "Status",
  "plugins.col.size": "Size",
  "plugins.col.actions": "Actions",
  "plugins.status.enabled": "Enabled",
  "plugins.status.disabled": "Disabled",
  "plugins.source.local": "Local",
  "plugins.source.modrinth": "Modrinth",
  "plugins.source.geyser": "GeyserMC",
  "plugins.source.unknown": "Unknown",
  // Side (server / client / both).
  "plugins.side.label": "Runs on",
  "plugins.side.apply": "Apply",
  "plugins.side.server": "Server",
  "plugins.side.client": "Client",
  "plugins.side.both": "Both",
  "plugins.enable": "Enable",
  "plugins.disable": "Disable",
  "plugins.remove": "Remove",
  "plugins.update": "Update",
  "plugins.install": "Upload JAR",
  "plugins.browse": "Browse Modrinth",
  "plugins.downloadClientModpack": "Download client modpack",
  "plugins.downloadMrpack": "Download .mrpack",
  "plugins.updateAvailable": "Update available: ",
  // On a row whose jar a client-mods download found missing.
  "plugins.jarMissing": "File missing",
  // `{name}` is the plugin's display_name; `{noun}` the lowercase loader-aware
  // content noun.
  "plugins.removeDialog.title": "Remove {name}?",
  "plugins.removeDialog.body":
    "This will permanently remove this {noun} from the server.",
  "plugins.removeDialog.confirm": "Remove",
  "plugins.dependencies": "Dependencies",
  "plugins.dependencies.loading": "Loading dependencies…",
  "plugins.dependencies.empty": "No dependencies.",
  "plugins.dependencies.count": "Dependencies: {count}",
  "plugins.dependencies.required": "required",
  "plugins.dependencies.optional": "optional",
  "plugins.dependencies.incompatible": "incompatible",
  "plugins.dependencies.embedded": "included",
  "plugins.dependencies.installed": "installed",
  "plugins.dependencies.notInstalled": "not installed",
  "plugins.dependencies.missing": "missing",
  "plugins.search.title": "Browse Modrinth",
  "plugins.search.placeholder": "Search plugins or mods…",
  "plugins.search.empty": "No results.",
  "plugins.search.count": "Results: {count}",
  "plugins.search.downloads": "{count:download|downloads}",
  "plugins.search.by": "by",
  "plugins.search.install": "Install",
  "plugins.search.installing": "Installing…",
  "plugins.search.installed": "Installed",
  "plugins.search.update": "Update",
  "plugins.search.versions": "Versions",
  "plugins.search.versionCount": "Versions: {count}",
  "plugins.search.back": "Back to search",
  // `{Noun}` is the capitalized loader-aware noun.
  "plugins.enabled": "{Noun} enabled.",
  "plugins.disabled": "{Noun} disabled.",
  "plugins.removed": "{Noun} removed.",
  "plugins.updated": "{Noun} updated.",
  "plugins.installed": "{Noun} installed.",
  "plugins.sideUpdated": "{Noun} side updated.",
  "plugins.catalogInstalled": "{Noun} installed from Modrinth.",
  "plugins.error.alreadyExists":
    "A {noun} with the same name or project is already installed.",
  "plugins.error.notStopped": "Stop the server before managing {nouns}.",
  "plugins.error.busy": "Another operation is in progress. Please wait.",
  "plugins.error.invalidPath":
    "Invalid file. Only .jar files can be uploaded as {nouns}.",
  // An enable, a disable, a side change, an install or an update refused by
  // what stands in the way of the jar's file. The Files tab refuses to change
  // anything at a jar's name, so only a file where the content folder should be
  // has a remedy there.
  "plugins.error.inTheWay":
    "Something is in the way of the {noun}'s file: a file, folder or link at the name the file takes, or a file where the {nouns} folder should be. If it is a file where the folder should be, move or delete it in the Files tab, then try again.",
  "plugins.error.invalidFilename":
    "This file name cannot be used for a {noun}. Rename the file so its name has no control characters, / or \\, and is not too long, then upload it again.",
  "plugins.error.catalogInvalidFilename":
    "The catalog file's name cannot be used for a {noun}. Choose another version.",
  "plugins.error.tooLarge":
    "The file is too large. Maximum upload size is 512 MB.",
  "plugins.error.catalogUpstreamFailed":
    "Could not reach Modrinth. Please try again later.",
  "plugins.error.catalogNotFound": "Project or version not found on Modrinth.",
  "plugins.error.checksumMismatch":
    "Download integrity check failed. Please try again.",
  "plugins.error.javaIncompatible":
    "This {noun} needs Java {required}, but this server's Minecraft version runs on Java {server} at most. Choose a version of the {noun} built for an older Java.",
  "plugins.error.unsupportedServerType":
    "This server type does not support {nouns}.",
  "plugins.error.invalidSide": "Invalid side for this server type.",
  "plugins.error.invalidDisplayName":
    "This file name cannot be used as the {noun}'s display name. Rename the file so its name before .jar is 1 to 200 characters long, then upload it again.",
  "plugins.error.bedrockPortRangeExhausted":
    "No free port is available in the Bedrock port range. Please try again later.",
  // 503 seed_failed on any change: it first finishes what an interrupted backup
  // restore or plugin change left, as a start does, and could not.
  "plugins.error.seedFailed":
    "Could not make the change: an earlier backup restore or plugin change was interrupted, and finishing it failed. Try again shortly. If it keeps failing, ask a platform administrator to check the storage.",
  "plugins.error.bedrockPortTaken":
    "The Bedrock port is already in use. Please try again.",
  "plugins.error.notFound": "{Noun} not found. It may have been removed.",
  // 404 not_found from a client-mods download: those routes answer it alike for
  // a server that is gone and for a caller no longer a member of its community
  // (REQUIREMENTS.md Section 6.4), never for a mod.
  "plugins.error.serverNotFound":
    "This server no longer exists, or you no longer have access to it.",
  // 409 plugin_jar_missing: a row whose stored jar is gone. An enable, disable
  // or side change is already saved when this is answered.
  "plugins.error.jarMissing":
    "A {noun}'s stored file is missing. Remove the {noun} and install it again.",
  // The same 409 from a client-mods download, which names them in `{names}`.
  "plugins.error.jarsMissing":
    "Nothing was downloaded, because the stored file is missing for: {names}. Remove each {noun} listed here and install it again.",
  "plugins.error.noCacheStore":
    "This dashboard's storage has no cache for {noun} files, so {nouns} cannot be installed, changed or downloaded. Ask a platform administrator.",
  "plugins.error.storageUnavailable":
    "Storage is unavailable right now, so the request could not be completed. Please try again shortly.",
  "plugins.error.uploadBusy":
    "Too many uploads are being checked right now. Nothing was installed. Please try again shortly.",
  // 503 catalog_unavailable from the .mrpack download.
  "plugins.error.catalogUnavailable":
    "The version catalog cannot be reached, so the server's loader version could not be found. Please try again later.",
  "plugins.error.downloadTooLarge":
    "The client modpack is too large to download in the browser ({size}). The limit is 512 MiB.",
  // 503 seed_failed from a client-mods download: a backup restore or plugin
  // change owes its steps, which the download does not run.
  "plugins.error.downloadStepsOwed":
    "Nothing was downloaded: a backup restore or {noun} change on this server has not finished, so its {nouns} may be out of date. Try again later. Starting the server or retrying the restore finishes it.",
  "plugins.error.generic": "Something went wrong. Please try again.",
  "plugins.validation.heading": "Dependencies & compatibility",
  "plugins.validation.ok": "No issues found.",
  "plugins.validation.missingDep":
    "{mod} requires {dependency} ({range}), which is not installed.",
  "plugins.validation.missingCatalogDep":
    "{mod} requires {dependency}, which is not installed.",
  // A dependency only disabled plugins provide.
  "plugins.validation.missingDepDisabled":
    "{mod} requires {dependency} ({range}), which is installed but disabled.",
  "plugins.validation.missingCatalogDepDisabled":
    "{mod} requires {dependency}, which is installed but disabled.",
  "plugins.validation.versionUnsatisfied":
    "{mod} requires {dependency} ({range}), but the installed {present} does not satisfy it.",
  "plugins.validation.exclusiveRanges":
    "{mod} requires {dependency} ({range}). Others require versions outside that range, and only one copy of {dependency} is loaded. Installed: {present}.",
  "plugins.validation.conflict": "{mod} conflicts with {other}.",
  "plugins.validation.mcMismatch":
    "{mod} does not list MC {serverVersion} (supports {modVersions}).",
  "plugins.resolve.action": "Resolve dependencies",
  "plugins.resolve.loading": "Computing resolution plan…",
  "plugins.resolve.title": "Resolve dependencies",
  "plugins.resolve.plan": "Resolution plan",
  "plugins.resolve.nothing": "All required dependencies are already satisfied.",
  "plugins.resolve.importsHeading": "Will install from Modrinth",
  "plugins.resolve.importItem": "{dependency} → {project} {version}",
  "plugins.resolve.satisfiedHeading": "Already satisfied",
  "plugins.resolve.satisfiedItem": "{dependency}",
  "plugins.resolve.needsEnableHeading": "Installed but disabled",
  "plugins.resolve.needsEnableItem": "{plugin} — enable it in the list.",
  "plugins.resolve.needsServerSideHeading": "Installed for the client only",
  "plugins.resolve.needsServerSideItem":
    "{plugin} — set Runs on to Both in the list.",
  "plugins.resolve.needsClientSideHeading": "Installed for the server only",
  "plugins.resolve.needsOtherVersionHeading": "Installed at the wrong version",
  "plugins.resolve.needsOtherVersionItem":
    "{plugin} — {dependency} must be {range}. Update or replace it in the list.",
  "plugins.resolve.conflictsHeading": "Blocked by conflicts",
  "plugins.resolve.conflictItem":
    "{dependency} cannot be installed — it conflicts with another {noun}.",
  "plugins.resolve.unresolvableHeading": "Cannot be resolved",
  "plugins.resolve.unresolvableItem":
    "{dependency} — no Modrinth version can be installed to meet it.",
  "plugins.resolve.unresolvableRangeItem":
    "{dependency} ({range}) — no Modrinth version can be installed to meet it.",
  "plugins.resolve.exclusiveRangesItem":
    "{dependency} ({range}) — these ranges exclude each other: no one version meets them all.",
  // A manifest and a catalog dependency that share an id.
  "plugins.resolve.catalogDependency": "{dependency} (Modrinth dependency)",
  "plugins.resolve.manifestDependency": "{dependency} (JAR dependency)",
  "plugins.resolve.apply": "Install dependencies",
  "plugins.resolve.cancel": "Cancel",
  "plugins.resolve.retry": "Retry",
  "plugins.resolve.applied": "Dependencies installed.",
  "plugins.resolve.appliedWithFailures":
    "Some dependencies could not be installed.",
  "communitySettings.roles.family.plugin": "Plugins",
  "communitySettings.roles.code.plugin:read": "Read",
  "communitySettings.roles.code.plugin:manage": "Manage",
  "communitySettings.audit.op.plugin:install": "Install plugin",
  "communitySettings.audit.op.plugin:remove": "Remove plugin",
  "communitySettings.audit.op.plugin:enable": "Enable plugin",
  "communitySettings.audit.op.plugin:disable": "Disable plugin",
  "communitySettings.audit.op.plugin:update": "Update plugin",
  "communitySettings.audit.op.plugin:set_side": "Set plugin side",
  "communitySettings.audit.op.plugin:resolve": "Resolve plugin dependencies",
  "communitySettings.audit.targetType.plugin": "Plugin",

  // Resource pack library.
  "nav.resourcePacks": "Resource packs",
  "page.resourcePacks": "Resource packs",
  "resourcePacks.subtitle":
    "Upload and manage resource packs for use with Minecraft servers.",
  "resourcePacks.loading": "Loading resource packs…",
  "resourcePacks.loadError": "Could not load resource packs.",
  "resourcePacks.empty": "No resource packs yet.",
  "resourcePacks.upload": "Upload pack",
  "resourcePacks.col.displayName": "Name",
  "resourcePacks.col.filename": "Filename",
  "resourcePacks.col.size": "Size",
  "resourcePacks.col.sha1": "SHA-1",
  "resourcePacks.col.uploaded": "Uploaded",
  "resourcePacks.col.uploader": "Uploader",
  "resourcePacks.download": "Download",
  "resourcePacks.delete": "Delete",
  "resourcePacks.uploadDialog.title": "Upload resource pack",
  "resourcePacks.uploadDialog.displayName": "Display name",
  "resourcePacks.uploadDialog.file": "File (.zip)",
  "resourcePacks.uploadDialog.submit": "Upload",
  "resourcePacks.uploadDialog.uploading": "Uploading…",
  "resourcePacks.uploaded": "Resource pack uploaded.",
  "resourcePacks.deleted": "Resource pack deleted.",
  "resourcePacks.deleteDialog.title": "Delete resource pack",
  "resourcePacks.deleteDialog.body":
    "This permanently deletes the resource pack. Packs currently assigned to servers cannot be deleted.",
  "resourcePacks.deleteDialog.confirm": "Delete pack",
  "resourcePacks.deleteDialog.prompt":
    "Type the display name to enable deletion",
  "resourcePacks.error.tooLarge": "That file exceeds the 256 MiB upload limit.",
  "resourcePacks.error.uploadFailed": "Could not upload the resource pack.",
  "resourcePacks.error.invalidFilename":
    "This file name cannot be used for a resource pack. Rename the file so its name has no control characters, / or \\, and is not too long, then upload it again.",
  "resourcePacks.error.notZip": "A resource pack's file name must end in .zip.",
  "resourcePacks.error.invalidPack":
    "That file was refused as a resource pack. It must be a ZIP file that can be read, with a valid pack.mcmeta, at most 10,000 files and folders, and at most 512 MiB when unpacked.",
  "resourcePacks.error.invalidDisplayName":
    "This display name cannot be used. Enter a name of up to 200 characters with no control characters.",
  "resourcePacks.error.deleteFailed": "Could not delete the resource pack.",
  "resourcePacks.error.inUse":
    "This resource pack is assigned to one or more servers and cannot be deleted.",
  "resourcePacks.error.gone": "That resource pack no longer exists.",
  "resourcePacks.error.noStore":
    "This dashboard's storage cannot hold resource packs. Ask a platform administrator.",
  "resourcePacks.error.downloadFailed": "Could not download the resource pack.",
  "resourcePacks.error.storageUnavailable":
    "Resource pack storage is unavailable right now. Please try again shortly.",
  "resourcePacks.error.uploadBusy":
    "Too many uploads are being checked right now. Nothing was stored. Please try again shortly.",

  // Server resource pack assignment, a card in the server detail Settings tab.
  "serverDetail.resourcePack.heading": "Resource pack",
  "serverDetail.resourcePack.loadError":
    "Could not load the resource pack assignment.",
  "serverDetail.resourcePack.none": "No resource pack assigned.",
  "serverDetail.resourcePack.assign": "Assign",
  "serverDetail.resourcePack.change": "Change",
  "serverDetail.resourcePack.remove": "Remove",
  "serverDetail.resourcePack.name": "Name",
  "serverDetail.resourcePack.filename": "Filename",
  "serverDetail.resourcePack.size": "Size",
  "serverDetail.resourcePack.sha1": "SHA-1",
  "serverDetail.resourcePack.url": "Public URL",
  "serverDetail.resourcePack.urlCopied": "Copied!",
  "serverDetail.resourcePack.required": "Required",
  "serverDetail.resourcePack.notRequired": "Optional",
  "serverDetail.resourcePack.prompt": "Prompt",
  "serverDetail.resourcePack.promptNone": "None",
  "serverDetail.resourcePack.notAtRest":
    "Stop the server to change resource pack settings.",
  "serverDetail.resourcePack.assigned": "Resource pack assigned.",
  "serverDetail.resourcePack.unassigned": "Resource pack unassigned.",
  "serverDetail.resourcePack.assignError":
    "Could not assign the resource pack.",
  "serverDetail.resourcePack.gone":
    "The resource pack or the server no longer exists, or the pack is no longer assigned.",
  "serverDetail.resourcePack.unassignError":
    "Could not unassign the resource pack.",
  "serverDetail.resourcePack.storageUnavailable":
    "Server file storage is unavailable right now. Please try again shortly.",
  "serverDetail.resourcePack.assignDialog.title": "Assign resource pack",
  "serverDetail.resourcePack.assignDialog.select": "Resource pack",
  "serverDetail.resourcePack.assignDialog.selectPlaceholder": "Select a pack…",
  "serverDetail.resourcePack.assignDialog.require": "Require resource pack",
  "serverDetail.resourcePack.assignDialog.prompt":
    "Custom prompt (shown to players)",
  "serverDetail.resourcePack.assignDialog.submit": "Assign",
  "serverDetail.resourcePack.assignDialog.loading": "Loading packs…",
  "serverDetail.resourcePack.assignDialog.empty": "No packs available.",
  "serverDetail.resourcePack.removeDialog.title": "Remove resource pack",
  "serverDetail.resourcePack.removeDialog.body":
    "Remove the resource pack assignment from this server?",
  "serverDetail.resourcePack.removeDialog.confirm": "Remove",

  // The Worker a platform admin pins the server to, a card in the server detail
  // Settings tab shown only to platform admins.
  "serverDetail.worker.heading": "Worker",
  "serverDetail.worker.label": "Run this server on",
  "serverDetail.worker.automatic": "Automatic",
  // A listed Worker: its short id, status and "assigned / max" load.
  "serverDetail.worker.option": "{id} ({status}, {load} servers)",
  // The pinned Worker when /workers does not list it.
  "serverDetail.worker.notConnected": "{id} (not connected)",
  // The card's hint, shown as a list.
  "serverDetail.worker.hintAutomatic":
    "Automatic lets the system choose a Worker at each start.",
  "serverDetail.worker.hintPinned":
    "A server pinned to a Worker starts only there, and its start is refused while that Worker is not connected, draining or full.",
  "serverDetail.worker.hintAdmins":
    "Only platform administrators see this setting.",
  "serverDetail.worker.apply": "Apply",
  "serverDetail.worker.saved": "Worker setting saved.",
  "serverDetail.worker.notAtRest": "Stop the server to change its Worker.",
  "serverDetail.worker.loadError": "Could not load the Worker setting.",

  // Permission / authorization feedback (WEBUI_SPEC.md 7.3 / 7.4)
  "permissions.denied": "You do not have permission to do that.",
  "permissions.loadError": "Could not load your permissions.",
  // Interpolated with the missing permission code, e.g. "You lack: server:start".
  "permissions.deniedNamed": "You lack: {permission}",
  // Interpolated with the codes the change would give and the caller lacks.
  "permissions.ceiling":
    "You cannot give permissions that you do not hold: {permissions}",

  // Error boundary: shown when an unhandled rendering error crashes a component
  // subtree instead of the default white-screen unmount.
  "errorBoundary.title": "Something went wrong",
  "errorBoundary.body":
    "An unexpected error occurred. Reloading usually fixes it.",
  "errorBoundary.reload": "Reload page",

  "format.secondsAgo": "{value}s ago",
  "format.minutesAgo": "{value}m ago",
  "format.hoursAgo": "{value}h ago",
  // MOTD editor and text (WEBUI_SPEC.md 6.9).
  "motd.add": "Add MOTD",
  "motd.label": "MOTD",
  "motd.rawLabel": "MOTD with its § codes",
  "motd.toolbar": "MOTD formatting",
  "motd.hint":
    "Shown under the server's name in the Minecraft server list, two lines at most. Select text and pick a colour or a format; with nothing selected, they apply to what you type next.",
  "motd.rawHint":
    "The MOTD as it is stored, with its § codes. The buttons insert a code at the cursor.",
  "motd.dropsCodes":
    "This MOTD has codes the text box cannot show, such as a hex colour (§x). An edit here drops them; use Raw codes to keep them.",
  "motd.reset": "Reset",
  "motd.raw": "Raw codes",
  "motd.preview": "Server list preview",
  "motd.format.bold": "Bold",
  "motd.format.italic": "Italic",
  "motd.format.underlined": "Underline",
  "motd.format.strikethrough": "Strikethrough",
  "motd.format.obfuscated": "Obfuscated (random glyphs)",
  "motd.color.black": "Black",
  "motd.color.dark_blue": "Dark blue",
  "motd.color.dark_green": "Dark green",
  "motd.color.dark_aqua": "Dark aqua",
  "motd.color.dark_red": "Dark red",
  "motd.color.dark_purple": "Dark purple",
  "motd.color.gold": "Gold",
  "motd.color.gray": "Gray",
  "motd.color.dark_gray": "Dark gray",
  "motd.color.blue": "Blue",
  "motd.color.green": "Green",
  "motd.color.aqua": "Aqua",
  "motd.color.red": "Red",
  "motd.color.light_purple": "Light purple",
  "motd.color.yellow": "Yellow",
  "motd.color.white": "White",
} as const;
