// @vitest-environment node
// No DOM here, so the test skips the per-file DOM setup.
import { describe, expect, it } from "vitest";
import { ApiError } from "../api/client.ts";
import { en } from "../i18n/en.ts";
import { ja } from "../i18n/ja.ts";
import {
  lifecycleErrorMessage,
  releaseErrorMessage,
} from "./lifecycleErrors.ts";

describe("lifecycleErrorMessage", () => {
  it("maps a 409 port_conflict to its specific message", () => {
    const error = new ApiError(409, { reason: "port_conflict" });
    expect(lifecycleErrorMessage(error)).toBe(
      "dashboard.lifecycle.portConflict",
    );
  });

  it("maps a 409 image_missing to its specific message", () => {
    const error = new ApiError(409, { reason: "image_missing" });
    expect(lifecycleErrorMessage(error)).toBe(
      "dashboard.lifecycle.imageMissing",
    );
  });

  // server.properties is not a regular file, or is over the Worker's 4 MiB read
  // cap. Both refusals arrive as this one reason, and the message is the same
  // on start and on restart (whose relaunch meets it).
  it.each([undefined, "start", "restart"] as const)(
    "maps a 409 server_properties_unreadable to its message (action %s)",
    (action) => {
      const error = new ApiError(409, {
        reason: "server_properties_unreadable",
      });
      expect(lifecycleErrorMessage(error, action)).toBe(
        "dashboard.lifecycle.serverPropertiesUnreadable",
      );
    },
  );

  // The command waited on the Worker past its budget and was not run. Nothing
  // was half-done, so the dispatch-failure message does not apply. A restart
  // leaves nothing pending, so restartPending would be wrong. A stop keeps its
  // intent and is replayed after a grace, but a retry replays it at once, so it
  // keeps "try again" over stopPending. A start stays pending, pinned below.
  it.each([undefined, "stop", "restart"] as const)(
    "maps a 409 command_expired to the not-applied message (action %s)",
    (action) => {
      const error = new ApiError(409, { reason: "command_expired" });
      expect(lifecycleErrorMessage(error, action)).toBe(
        "dashboard.lifecycle.commandExpired",
      );
    },
  );

  it("maps a 409 server_unsettled to the at-rest precondition message", () => {
    const error = new ApiError(409, { reason: "server_unsettled" });
    expect(lifecycleErrorMessage(error)).toBe("serverDetail.error.unsettled");
  });

  // A start of a server whose creation did not finish: no retry clears it, so
  // the message names the remedy, in both locales.
  it.each([undefined, "start"] as const)(
    "maps a 409 creation_incomplete to the delete-and-recreate message (action %s)",
    (action) => {
      const error = new ApiError(409, { reason: "creation_incomplete" });
      const key = lifecycleErrorMessage(error, action);
      expect(key).toBe("dashboard.lifecycle.creationIncomplete");
      expect(en[key]).toMatch(/Delete it and create or import it again\.$/);
      expect(ja[key]).toMatch(/作成またはインポートをやり直してください。$/);
    },
  );

  // A start or a restart refused for a world a region check found damaged: only
  // a platform administrator can recover it, so the message says that, in both
  // locales. A start is refused this way during that recovery too, after the
  // world has left the host, so the message does not say where the world is
  // now.
  it.each([undefined, "start", "restart"] as const)(
    "maps a 409 working_set_torn to the recovery-by-an-administrator message (action %s)",
    (action) => {
      const error = new ApiError(409, { reason: "working_set_torn" });
      const key = lifecycleErrorMessage(error, action);
      expect(key).toBe("dashboard.lifecycle.workingSetTorn");
      expect(en[key]).toBe(
        "Could not start: a region check found damaged region files in the server's world. The server cannot start until a platform administrator has recovered the world.",
      );
      expect(ja[key]).toBe(
        "起動できませんでした: リージョンチェックで、サーバーのワールドに破損したリージョンファイルが見つかりました。プラットフォーム管理者がワールドを復旧するまで、サーバーは起動できません。",
      );
    },
  );

  // A start whose hydrate refused the stored files: not a race, so not the
  // state-changed toast, and no retry clears it.
  it("maps a 409 member_name_refused on start to its remedy message", () => {
    const error = new ApiError(409, { reason: "member_name_refused" });
    expect(lifecycleErrorMessage(error, "start")).toBe(
      "dashboard.lifecycle.memberNameRefused",
    );
  });

  // A start of a server pinned to a Worker that cannot take it: not a race, and
  // the message names why by the Worker's state.
  it.each([
    ["not_connected", "dashboard.lifecycle.pinnedWorkerNotConnected"],
    ["draining", "dashboard.lifecycle.pinnedWorkerDraining"],
    ["full", "dashboard.lifecycle.pinnedWorkerFull"],
  ] as const)(
    "maps a 409 pinned_worker_unavailable with worker_state %s to its message",
    (workerState, expected) => {
      const error = new ApiError(409, {
        reason: "pinned_worker_unavailable",
        worker_state: workerState,
      });
      expect(lifecycleErrorMessage(error, "start")).toBe(expected);
    },
  );

  // A start or a restart's relaunch could not write a player-group file because
  // a folder is at its name. No retry clears it, so the message names the
  // remedy, and not restartPending's automatic comeback.
  it.each(["start", "restart"] as const)(
    "maps a 409 launch_file_is_a_directory to its remedy message (action %s)",
    (action) => {
      const error = new ApiError(409, { reason: "launch_file_is_a_directory" });
      expect(lifecycleErrorMessage(error, action)).toBe(
        "dashboard.lifecycle.launchFileIsADirectory",
      );
    },
  );

  // Contention, not a race: the request was refused without being applied and
  // clears on its own.
  it.each(["worker_busy", "server_busy"])(
    "maps a 409 %s to the busy message",
    (reason) => {
      const error = new ApiError(409, { reason });
      expect(lifecycleErrorMessage(error)).toBe("dashboard.lifecycle.busy");
    },
  );

  // The dispatch reached the Worker and was not applied as asked; whether the
  // server moved depends on the verb, so the toast names the failure rather
  // than claiming a state change.
  it("maps a 409 command_failed to the dispatch-failure message", () => {
    const error = new ApiError(409, { reason: "command_failed" });
    expect(lifecycleErrorMessage(error)).toBe(
      "dashboard.lifecycle.commandFailed",
    );
  });

  // A failed start is compensated back to stopped, so nothing is pending and
  // the verb-agnostic message is right.
  it("keeps the dispatch-failure message for a failed start", () => {
    const error = new ApiError(409, { reason: "command_failed" });
    expect(lifecycleErrorMessage(error, "start")).toBe(
      "dashboard.lifecycle.commandFailed",
    );
  });

  // A failed stop leaves desired_state=stopped committed over a process that
  // may still run, so the stop intent is pending and the reconciler retries it.
  it.each(["command_failed", "worker_busy"])(
    "maps a 409 %s on stop to the pending-stop message",
    (reason) => {
      const error = new ApiError(409, { reason });
      expect(lifecycleErrorMessage(error, "stop")).toBe(
        "dashboard.lifecycle.stopPending",
      );
    },
  );

  // A failed restart leaves desired_state=running, so a server the Worker took
  // down is brought back automatically.
  it("maps a 409 command_failed on restart to the pending-restart message", () => {
    const error = new ApiError(409, { reason: "command_failed" });
    expect(lifecycleErrorMessage(error, "restart")).toBe(
      "dashboard.lifecycle.restartPending",
    );
  });

  // Restart is the one verb for which server_not_running is not a race: the
  // dashboard deliberately offers restart for a server observed unknown that is
  // still desired-running, so "state changed" names nothing that changed. What
  // is left pending is what a failed restart always leaves —
  // desired_state=running — so it shares that message.
  it("maps a 409 server_not_running on restart to the pending-restart message", () => {
    const error = new ApiError(409, { reason: "server_not_running" });
    expect(lifecycleErrorMessage(error, "restart")).toBe(
      "dashboard.lifecycle.restartPending",
    );
  });

  // The Worker refused because it could not confirm an earlier stop, so the
  // server's process may still be running, and it retries that stop on its own.
  // Verb-agnostic: the message names the server's condition, not what the
  // refused verb would have done.
  it.each([undefined, "restart"] as const)(
    "maps a 409 failed_stop_orphan on %s to the orphan message",
    (action) => {
      const error = new ApiError(409, { reason: "failed_stop_orphan" });
      expect(lifecycleErrorMessage(error, action)).toBe(
        "dashboard.lifecycle.failedStopOrphan",
      );
    },
  );

  // worker_busy on restart applied nothing at all, so it stays on the
  // retry-in-a-moment message.
  it("keeps the busy message for a 409 worker_busy on restart", () => {
    const error = new ApiError(409, { reason: "worker_busy" });
    expect(lifecycleErrorMessage(error, "restart")).toBe(
      "dashboard.lifecycle.busy",
    );
  });

  // A start refused with worker_busy keeps desired_state=running, whether the
  // start or the hydrate before it was refused, and the reconciler retries it.
  // The message does not promise the start will be applied, and it drops the
  // "try again" of the generic busy message, which would land on
  // invalid_transition (see below).
  it("maps a 409 worker_busy on start to the start-pending message", () => {
    const error = new ApiError(409, { reason: "worker_busy" });
    expect(lifecycleErrorMessage(error, "start")).toBe(
      "dashboard.lifecycle.startPending",
    );
  });

  // A start that did not hydrate its Worker while that Worker's upload of the
  // server was in flight keeps desired_state=running and its Worker, and the
  // reconciler retries it: the start is pending.
  it("maps a 409 upload_in_flight on start to the start-pending message", () => {
    const error = new ApiError(409, { reason: "upload_in_flight" });
    expect(lifecycleErrorMessage(error, "start")).toBe(
      "dashboard.lifecycle.startPending",
    );
  });

  // server_busy is start-only and never commits an intent, so the verb never
  // changes its message.
  it("keeps the busy message for a 409 server_busy on start", () => {
    const error = new ApiError(409, { reason: "server_busy" });
    expect(lifecycleErrorMessage(error, "start")).toBe(
      "dashboard.lifecycle.busy",
    );
  });

  it.each(["invalid_transition", "transition_conflict", "server_not_running"])(
    "keeps the state-changed treatment for an unmapped 409 reason (%s)",
    (reason) => {
      const error = new ApiError(409, { reason });
      expect(lifecycleErrorMessage(error)).toBe("dashboard.stateChanged");
    },
  );

  // Retrying a start while desired_state=running — the state the pending-start
  // case above leaves behind — raises invalid_transition. The generic
  // state-changed toast contradicts having just been told the start is pending,
  // so start alone gets a message that says the server is already coming up.
  it("maps a 409 invalid_transition on start to the already-running message", () => {
    const error = new ApiError(409, { reason: "invalid_transition" });
    expect(lifecycleErrorMessage(error, "start")).toBe(
      "dashboard.lifecycle.startAlreadyRunning",
    );
  });

  // The message names a running server by the word its state pill shows.
  it("names a running server in the ja already-running message as its pill does", () => {
    expect(ja["dashboard.lifecycle.startAlreadyRunning"]).toContain(
      ja["dashboard.state.running"],
    );
  });

  // Only start leaves a pending intent a retry collides with; stop and restart
  // keep the state-changed treatment for invalid_transition.
  it.each(["stop", "restart"] as const)(
    "keeps the state-changed treatment for a 409 invalid_transition on %s",
    (action) => {
      const error = new ApiError(409, { reason: "invalid_transition" });
      expect(lifecycleErrorMessage(error, action)).toBe(
        "dashboard.stateChanged",
      );
    },
  );

  it("treats a 409 with no reason as state-changed", () => {
    const error = new ApiError(409, undefined);
    expect(lifecycleErrorMessage(error)).toBe("dashboard.stateChanged");
  });

  it("falls back to the generic message for non-409 errors", () => {
    const error = new ApiError(500, { reason: "internal_error" });
    expect(lifecycleErrorMessage(error)).toBe("dashboard.actionFailed");
  });

  it("does not treat a port_conflict reason on a non-409 status as specific", () => {
    const error = new ApiError(503, { reason: "port_conflict" });
    expect(lifecycleErrorMessage(error)).toBe("dashboard.actionFailed");
  });

  it("maps a 503 no_eligible_worker to its specific message", () => {
    const error = new ApiError(503, { reason: "no_eligible_worker" });
    expect(lifecycleErrorMessage(error)).toBe(
      "dashboard.lifecycle.noEligibleWorker",
    );
  });

  // Waiting never helps a server no host has the memory or the slot for, so
  // each such message names what does.
  it.each([
    ["not_connected", "dashboard.lifecycle.noEligibleWorker"],
    ["draining", "dashboard.lifecycle.noWorkerDraining"],
    ["at_server_cap", "dashboard.lifecycle.noWorkerAtServerCap"],
    ["insufficient_memory", "dashboard.lifecycle.noWorkerInsufficientMemory"],
  ] as const)(
    "maps a 503 no_eligible_worker with worker_state %s to its message",
    (workerState, expected) => {
      const error = new ApiError(503, {
        reason: "no_eligible_worker",
        worker_state: workerState,
      });
      expect(lifecycleErrorMessage(error, "start")).toBe(expected);
    },
  );

  it("maps a 503 worker_unavailable to its specific message", () => {
    const error = new ApiError(503, { reason: "worker_unavailable" });
    expect(lifecycleErrorMessage(error)).toBe(
      "dashboard.lifecycle.workerUnavailable",
    );
  });

  // A stop dispatch that timed out or lost its session failed AFTER the API
  // committed desired_state=stopped, so the stop intent stands and the
  // reconciler redispatches it — but the outcome is unknown, so the message can
  // only say it is unconfirmed.
  it("maps a 503 worker_unavailable on stop to the unconfirmed-stop message", () => {
    const error = new ApiError(503, { reason: "worker_unavailable" });
    expect(lifecycleErrorMessage(error, "stop")).toBe(
      "dashboard.lifecycle.stopUnconfirmed",
    );
  });

  // A restart dispatch that could not be confirmed leaves
  // desired_state=running, so a server the Worker took down and failed to
  // relaunch comes back on its own.
  it("maps a 503 worker_unavailable on restart to the unconfirmed-restart message", () => {
    const error = new ApiError(503, { reason: "worker_unavailable" });
    expect(lifecycleErrorMessage(error, "restart")).toBe(
      "dashboard.lifecycle.restartUnconfirmed",
    );
  });

  // Nothing is re-sent to a Worker that is not connected: the reconciler
  // resumes the stop once the Worker is back, or releases the server once a
  // grace lapses.
  it("maps a 503 worker_unavailable from an offline Worker on stop to the offline-stop message", () => {
    const error = new ApiError(503, {
      reason: "worker_unavailable",
      worker_state: "not_connected",
    });
    expect(lifecycleErrorMessage(error, "stop")).toBe(
      "dashboard.lifecycle.stopWorkerOffline",
    );
  });

  it("maps a 503 worker_unavailable from an offline Worker on restart to the offline-restart message", () => {
    const error = new ApiError(503, {
      reason: "worker_unavailable",
      worker_state: "not_connected",
    });
    expect(lifecycleErrorMessage(error, "restart")).toBe(
      "dashboard.lifecycle.restartWorkerOffline",
    );
  });

  // A Worker that did not answer in time is connected and may still finish the
  // command, so the unconfirmed messages stay.
  it.each([
    ["stop", "dashboard.lifecycle.stopUnconfirmed"],
    ["restart", "dashboard.lifecycle.restartUnconfirmed"],
  ] as const)(
    "keeps the unconfirmed message for a 503 worker_unavailable no_answer on %s",
    (action, expected) => {
      const error = new ApiError(503, {
        reason: "worker_unavailable",
        worker_state: "no_answer",
      });
      expect(lifecycleErrorMessage(error, action)).toBe(expected);
    },
  );

  // What the copy promises is the contract for these messages, so each claim is
  // pinned in both locales:
  // - an offline stop is resumed once its host is back in time, and a retry
  //   once it is back does that at once; the copy promises no outcome there,
  //   since the host may refuse it, and names no final snapshot, since none is
  //   taken of a server awaiting its hydrate; a stop again while it is away
  //   releases the server without a final snapshot, and the release stops
  //   nothing on the host; the same holds for the stop that waits for a host to
  //   reconnect after a system restart;
  // - an offline restart is never re-sent;
  // - moving the server is safe only once the old host is down, since nothing
  //   fences an instance still alive there (CONFIGURATION.md 5.6);
  // - the reconciler restarts a server that stays down only while its Worker is
  //   connected.
  const dictionaries = { en, ja };
  it.each([
    [
      "en",
      "dashboard.lifecycle.stopWorkerOffline",
      /^The server host is not reachable\./,
    ],
    [
      "en",
      "dashboard.lifecycle.stopWorkerOffline",
      /if the host comes back in time, the system resumes the stop, and stopping again once it is back does that at once/,
    ],
    [
      "en",
      "dashboard.lifecycle.stopWorkerOffline",
      /If the host is down for good, stop again to release the server without a final snapshot, then start it to move it to another host\. While a save from the host is still being stored, wait for it first\./,
    ],
    [
      "ja",
      "dashboard.lifecycle.stopWorkerOffline",
      /^サーバーホストに接続できません。/,
    ],
    [
      "ja",
      "dashboard.lifecycle.stopWorkerOffline",
      /猶予時間内にホストが戻れば、システムが停止の処理を再開します。ホストが戻ったあとでもう一度停止すれば、すぐに再開します/,
    ],
    [
      "en",
      "dashboard.lifecycle.stopWorkerNotYetReconnected",
      /The host may still come back with the server running, and the system then resumes the stop\.\nIf the host does not come back, .* to release the server without a final snapshot/,
    ],
    [
      "ja",
      "dashboard.lifecycle.stopWorkerNotYetReconnected",
      /ホストがサーバーを動かしたまま戻れば、システムが停止の処理を再開します/,
    ],
    [
      "ja",
      "dashboard.lifecycle.stopWorkerOffline",
      /もう一度停止すると最終スナップショットを取らずに切り離せ、そのあと起動すると別のホストへ移せます。ホストから受け取ったデータの保存中は、終わるまで待ってください/,
    ],
    [
      "en",
      "dashboard.lifecycle.restartWorkerOffline",
      /^The server host is not reachable, so the system cannot restart the server/,
    ],
    [
      "ja",
      "dashboard.lifecycle.restartWorkerOffline",
      /^サーバーホストに接続できないため、システムはこのサーバーを再起動できません/,
    ],
    [
      "en",
      "dashboard.lifecycle.restartWorkerOffline",
      /Restart it again once the host is back/,
    ],
    [
      "ja",
      "dashboard.lifecycle.restartWorkerOffline",
      /ホストが戻ったら、もう一度再起動してください/,
    ],
    [
      "en",
      "dashboard.lifecycle.stopWorkerOffline",
      /only once you know the old host is down/,
    ],
    [
      "en",
      "dashboard.lifecycle.restartWorkerOffline",
      /only once you know the old host is down/,
    ],
    [
      "ja",
      "dashboard.lifecycle.stopWorkerOffline",
      /元のホストが確実に停止していると分かってから/,
    ],
    [
      "ja",
      "dashboard.lifecycle.restartWorkerOffline",
      /元のホストが確実に停止していると分かってから/,
    ],
    [
      "en",
      "dashboard.lifecycle.restartUnconfirmed",
      /if it stays down, .*as long as the host stays connected/,
    ],
    [
      "ja",
      "dashboard.lifecycle.restartUnconfirmed",
      /停止したままの場合は、ホストとの接続が続いている限り/,
    ],
  ] as const)("%s %s states its condition", (locale, key, claim) => {
    expect(dictionaries[locale][key]).toMatch(claim);
  });

  // The steps and the precondition are inline because a member who can stop a
  // server may have no access to the repository docs.
  it.each([
    ["en", "dashboard.lifecycle.stopWorkerOffline"],
    ["en", "dashboard.lifecycle.restartWorkerOffline"],
    ["ja", "dashboard.lifecycle.stopWorkerOffline"],
    ["ja", "dashboard.lifecycle.restartWorkerOffline"],
  ] as const)("%s %s points to no repository doc", (locale, key) => {
    expect(dictionaries[locale][key]).not.toMatch(/CONFIGURATION\.md/);
  });

  // The verb-agnostic call keeps its message for an offline Worker: the
  // offline copy is about a stop or restart intent that stands.
  it.each([undefined] as const)(
    "keeps the worker-unavailable message for an offline Worker on %s",
    (action) => {
      const error = new ApiError(503, {
        reason: "worker_unavailable",
        worker_state: "not_connected",
      });
      expect(lifecycleErrorMessage(error, action)).toBe(
        "dashboard.lifecycle.workerUnavailable",
      );
    },
  );

  // A start answered these is kept pending on its Worker, but for one whose
  // hydrate could not be sent, so a retry would normally answer
  // invalid_transition: the copy names what to do instead of asking for one,
  // the stop the controls offer there, in both locales.
  it.each([
    [409, "worker_busy", undefined, "dashboard.lifecycle.startPending"],
    [409, "command_expired", undefined, "dashboard.lifecycle.startExpired"],
    [
      503,
      "worker_unavailable",
      undefined,
      "dashboard.lifecycle.startUnconfirmed",
    ],
    [
      503,
      "worker_unavailable",
      "no_answer",
      "dashboard.lifecycle.startUnconfirmed",
    ],
    [
      503,
      "worker_unavailable",
      "not_connected",
      "dashboard.lifecycle.startWorkerOffline",
    ],
  ] as const)(
    "maps a %i %s start (worker_state %s) to copy that asks for no retry",
    (status, reason, workerState, expected) => {
      const error = new ApiError(status, { reason, worker_state: workerState });
      const key = lifecycleErrorMessage(error, "start");
      expect(key).toBe(expected);
      expect(en[key]).not.toMatch(/try again/i);
      expect(en[key]).toMatch(/stays pending/);
      expect(en[key]).toMatch(/stop the server/);
      expect(ja[key]).not.toMatch(/お試し|再試行/);
      expect(ja[key]).toMatch(/保留/);
      expect(ja[key]).toMatch(/サーバーを停止/);
    },
  );

  // Only a start answers no_eligible_worker, before any intent is committed, so
  // it has no verb-specific message.
  it("keeps the no-eligible-worker message on stop", () => {
    const error = new ApiError(503, { reason: "no_eligible_worker" });
    expect(lifecycleErrorMessage(error, "stop")).toBe(
      "dashboard.lifecycle.noEligibleWorker",
    );
  });

  it("maps a 503 jar_unavailable to its specific message", () => {
    const error = new ApiError(503, { reason: "jar_unavailable" });
    expect(lifecycleErrorMessage(error)).toBe(
      "dashboard.lifecycle.jarUnavailable",
    );
  });

  // A start whose EULA read or accept_eula write found the store down: nothing
  // was started, and the host is not to blame.
  it("maps a 503 storage_unavailable on start to the storage message", () => {
    const error = new ApiError(503, { reason: "storage_unavailable" });
    const key = lifecycleErrorMessage(error, "start");
    expect(key).toBe("dashboard.lifecycle.storageUnavailable");
    expect(en[key]).toMatch(/^Could not start: the storage .* is unavailable/);
    expect(ja[key]).toMatch(
      /^起動できませんでした: .*ストレージを現在利用できない/,
    );
  });

  // A start that could not write a player-group change it owed into the
  // server's files, or finish an interrupted restore: nothing was started.
  it("maps a 503 seed_failed on start to the message on the server's files", () => {
    const error = new ApiError(503, { reason: "seed_failed" });
    const key = lifecycleErrorMessage(error, "start");
    expect(key).toBe("dashboard.lifecycle.seedFailed");
    expect(en[key]).toMatch(
      /^Could not start: the server's files could not be brought up to date/,
    );
    expect(ja[key]).toMatch(/^起動できませんでした: サーバーのファイルを/);
  });

  // A start that had to finish an interrupted restore of Geyser, with every
  // Bedrock port in use: the storage is not to blame.
  it("maps a 503 bedrock_port_range_exhausted on start to the port message", () => {
    const error = new ApiError(503, { reason: "bedrock_port_range_exhausted" });
    const key = lifecycleErrorMessage(error, "start");
    expect(key).toBe("dashboard.lifecycle.noBedrockPort");
    expect(en[key]).toMatch(/^Could not start: .* no Bedrock port is free/);
    expect(ja[key]).toMatch(/^起動できませんでした: .*Bedrock ポート/);
  });

  it.each(["start", "stop", "restart"] as const)(
    "maps a 503 database_unavailable on %s to the database message (#4010)",
    (action) => {
      const error = new ApiError(503, { reason: "database_unavailable" });
      expect(lifecycleErrorMessage(error, action)).toBe(
        "common.databaseUnavailable",
      );
    },
  );

  it("falls back to the generic message for a 503 with an unknown reason", () => {
    const error = new ApiError(503, { reason: "something_else" });
    expect(lifecycleErrorMessage(error)).toBe("dashboard.actionFailed");
  });

  // A rejected fetch, a status of 0, or a proxy's own error page, such as the
  // tunnel's 524: no answer came from the API, which runs the action to its
  // end. A caller with no verb, the release and the exports, keeps the generic
  // message.
  describe("a request no answer came back for", () => {
    const unanswered = [
      ["a rejected fetch", new TypeError("Failed to fetch")],
      ["status 0", new ApiError(0, undefined)],
      ["a 503 with no reason", new ApiError(503, undefined)],
      ["a 504", new ApiError(504, undefined)],
      ["a 524", new ApiError(524, undefined)],
    ] as const;

    it.each(
      (["start", "stop", "restart"] as const).flatMap((action) =>
        unanswered.map(([name, error]) => [action, name, error] as const),
      ),
    )(
      "says a %s that met %s may still be running (#5990)",
      (action, _name, error) => {
        expect(lifecycleErrorMessage(error, action)).toBe(
          "dashboard.lifecycle.noAnswer",
        );
      },
    );

    it.each(unanswered)(
      "keeps the generic message for %s with no verb",
      (_name, error) => {
        expect(lifecycleErrorMessage(error)).toBe("dashboard.actionFailed");
      },
    );

    it.each([
      ["en", /^No answer came back/],
      ["en", /may still be running/],
      ["en", /Check the server's state before you try again/],
      ["ja", /^応答がなかった/],
      ["ja", /まだ実行中の可能性があります/],
      ["ja", /もう一度試す前に、サーバーの状態を確認してください/],
    ] as const)("%s states %s", (locale, claim) => {
      expect(dictionaries[locale]["dashboard.lifecycle.noAnswer"]).toMatch(
        claim,
      );
    });
  });

  // A stop of a held server retried its final snapshot and the Worker refused
  // it again: no race, so not the state-changed toast.
  it.each([undefined, "stop"] as const)(
    "maps a 409 final_snapshot_refused to its message (action %s)",
    (action) => {
      const error = new ApiError(409, { reason: "final_snapshot_refused" });
      expect(lifecycleErrorMessage(error, action, "busy")).toBe(
        "dashboard.lifecycle.finalSnapshotRefused",
      );
    },
  );

  // A stop of a server held by a refused final snapshot whose Worker is not
  // connected releases nothing, so "stop the server again to release it" is
  // wrong for it. A stop that was never delivered keeps that copy.
  describe("a held server's offline stop", () => {
    const offline = new ApiError(503, {
      reason: "worker_unavailable",
      worker_state: "not_connected",
    });

    it.each(["busy", "unavailable"] as const)(
      "maps it to the held-offline message when the server is held (%s)",
      (refusal) => {
        expect(lifecycleErrorMessage(offline, "stop", refusal)).toBe(
          "dashboard.lifecycle.stopHeldWorkerOffline",
        );
      },
    );

    // A retry of a held server's snapshot whose session ends answers a bare
    // `not_connected` 503 and keeps the refusal: the refusal the caller holds
    // for the server says it is held.
    it("maps a bare 503 to the held-offline message when the server is held", () => {
      const bare = new ApiError(503, {
        reason: "worker_unavailable",
        worker_state: "not_connected",
      });
      expect(lifecycleErrorMessage(bare, "stop", "busy")).toBe(
        "dashboard.lifecycle.stopHeldWorkerOffline",
      );
    });

    // Of the lifecycle 503s, only the API's answer to a held stop carries a
    // `detail`: it says the server is held to a caller that has yet to see
    // the refusal.
    it.each([null, undefined])(
      "maps a 503 that carries a detail to the held-offline message (refusal %s)",
      (refusal) => {
        const detailed = new ApiError(503, {
          reason: "worker_unavailable",
          worker_state: "not_connected",
          detail: "The server's Worker refused its final snapshot …",
        });
        expect(lifecycleErrorMessage(detailed, "stop", refusal)).toBe(
          "dashboard.lifecycle.stopHeldWorkerOffline",
        );
      },
    );

    it("keeps the offline-stop message for a server no refusal holds", () => {
      expect(lifecycleErrorMessage(offline, "stop", null)).toBe(
        "dashboard.lifecycle.stopWorkerOffline",
      );
      expect(lifecycleErrorMessage(offline, "stop")).toBe(
        "dashboard.lifecycle.stopWorkerOffline",
      );
    });

    it("keeps the unconfirmed message for a held server's no_answer", () => {
      const noAnswer = new ApiError(503, {
        reason: "worker_unavailable",
        worker_state: "no_answer",
      });
      expect(lifecycleErrorMessage(noAnswer, "stop", "busy")).toBe(
        "dashboard.lifecycle.stopUnconfirmed",
      );
    });

    // The exits the API's detail names, pinned in both locales: the Worker's
    // return once the stop completes there, which takes no snapshot of a server
    // awaiting its hydrate, the full grace (without the snapshot), and the
    // release without it. And that a second stop releases nothing, whether the
    // host refused the final snapshot or the stop itself.
    it.each([
      ["en", /the host refused the stop or its final save/],
      ["en", /stopping again releases nothing/],
      ["en", /when the host comes back and the stop completes there/],
      [
        "en",
        /without the save once the host has been away for the full reconcile wait/,
      ],
      ["en", /Someone allowed to stop it can also release it without saving/],
      ["ja", /ホストが停止または最終スナップショットを拒否している/],
      ["ja", /もう一度停止しても切り離されません/],
      ["ja", /ホストが戻り、そこで停止が完了したとき/],
      [
        "ja",
        /再調整の待ち時間（既定で約11分）が過ぎたとき（スナップショットなし）/,
      ],
      ["ja", /停止の権限を持つ人が、保存せずに切り離すこともできます/],
    ] as const)("%s states the exit %s", (locale, claim) => {
      expect(
        dictionaries[locale]["dashboard.lifecycle.stopHeldWorkerOffline"],
      ).toMatch(claim);
    });

    it.each(["en", "ja"] as const)(
      "%s never tells a held server to stop again to release it",
      (locale) => {
        expect(
          dictionaries[locale]["dashboard.lifecycle.stopHeldWorkerOffline"],
        ).not.toMatch(/release it now|すぐ切り離せます/);
      },
    );
  });
});

// The release of a held server without its final snapshot answers 409
// invalid_transition when nothing holds the server for that snapshot and 409
// transition_conflict while a stop, a final snapshot or an upload of it is in
// flight. Neither is the lifecycle race the state-changed toast names.
describe("releaseErrorMessage", () => {
  it.each([
    ["invalid_transition", "serverDetail.release.error.notHeld"],
    ["transition_conflict", "serverDetail.release.error.inFlight"],
  ] as const)("maps a 409 %s to its message", (reason, key) => {
    expect(releaseErrorMessage(new ApiError(409, { reason }))).toBe(key);
  });

  it("falls back to the lifecycle mapping for anything else", () => {
    expect(
      releaseErrorMessage(
        new ApiError(503, { reason: "database_unavailable" }),
      ),
    ).toBe("common.databaseUnavailable");
    expect(releaseErrorMessage(new ApiError(409, undefined))).toBe(
      "dashboard.stateChanged",
    );
    expect(releaseErrorMessage(new Error("boom"))).toBe(
      "dashboard.actionFailed",
    );
  });
});
