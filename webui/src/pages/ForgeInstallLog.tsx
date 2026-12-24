/**
 * The "View install log" affordance of the crash banner.
 *
 * When a Forge or NeoForge server crashed in its supervised install phase, the
 * installer's output is in `logs/forge-install.log` in the working set. This
 * reads it through the ordinary files API — no dedicated endpoint, no streaming
 * — only once the operator opens it, and shows the tail: the log holds one
 * start's install, every attempt of it, and the failure is at the end. Past
 * 3 MiB the Worker keeps its start and its latest output, with one line for what
 * it dropped between them.
 *
 * The files API serves a file only for a server at rest or running
 * (REQUIREMENTS.md Section 6.9). A server that crashed under a running intent
 * is neither, so the read is refused 409 `server_unsettled` until the operator
 * stops it; that, a log that was never written (404) and one past the read cap
 * (413) each get their own line instead of an error.
 */

import { useQuery } from "@tanstack/react-query";
import { useLayoutEffect, useRef, useState } from "react";
import { ApiError, api } from "../api/client.ts";
import { apiPath } from "../api/path.ts";
import type { components } from "../api/schema";
import { type TranslationKey, t } from "../i18n/index.ts";
import { decodeBase64Text } from "./fileText.ts";
import type { AtRestWriteRefusal } from "./serverState.ts";

type FileContent = components["schemas"]["FileContentResponse"];

/** Where the Worker writes the installer's output (worker `ForgeInstallLogRelpath`). */
const INSTALL_LOG_PATH = "logs/forge-install.log";

/** How many trailing lines of the install log are shown. */
export const INSTALL_LOG_TAIL_LINES = 200;

/** The last `max` lines of `text`, and whether earlier ones were cut. */
export function tailLines(
  text: string,
  max: number,
): { text: string; truncated: boolean } {
  const lines = text.split("\n");
  if (lines.at(-1) === "") {
    lines.pop();
  }
  return {
    text: lines.slice(-max).join("\n"),
    truncated: lines.length > max,
  };
}

function loadErrorKey(error: unknown): TranslationKey {
  if (error instanceof ApiError) {
    if (error.status === 404) {
      return "serverDetail.installLog.missing";
    }
    if (error.status === 409 && error.reason === "server_unsettled") {
      return "serverDetail.installLog.unsettled";
    }
    if (error.status === 413) {
      return "serverDetail.installLog.tooLarge";
    }
  }
  return "serverDetail.installLog.error";
}

export function ForgeInstallLog({
  communityId,
  serverId,
  loader,
  refusal,
}: {
  communityId: string;
  serverId: string;
  /** Why the server is not at rest and released, if it is not. While a stop's
   * Worker still holds it, the stored copy, which the API reads, is the one from
   * before the run. */
  refusal: AtRestWriteRefusal | null;
  /** The loader the log's label names, "Forge" or "NeoForge". */
  loader: string;
}) {
  const [open, setOpen] = useState(false);
  return (
    <div>
      <button
        type="button"
        className="link"
        aria-expanded={open}
        onClick={() => setOpen((value) => !value)}
      >
        {t(
          open
            ? "serverDetail.installLog.hide"
            : "serverDetail.installLog.view",
        )}
      </button>
      {open &&
        (refusal === "server_assigned" ? (
          <div>{t("files.heldRead")}</div>
        ) : (
          <InstallLogPanel
            // Read again at the release, also when the page saw no hold.
            key={refusal}
            communityId={communityId}
            serverId={serverId}
            loader={loader}
          />
        ))}
    </div>
  );
}

function InstallLogPanel({
  communityId,
  serverId,
  loader,
}: {
  communityId: string;
  serverId: string;
  loader: string;
}) {
  const query = useQuery({
    // Not the Files tab's key: while a stop holds the server, that tab reads no
    // file and drops what it holds from before the run.
    queryKey: ["files", "install-log", communityId, serverId],
    queryFn: ({ signal }) =>
      api.get(
        `${apiPath(
          "/api/communities/{community_id}/servers/{server_id}/files",
          { community_id: communityId, server_id: serverId },
        )}?path=${encodeURIComponent(INSTALL_LOG_PATH)}` as never,
        { signal },
      ) as Promise<FileContent>,
    // A closed panel, or one a hold replaced, keeps no log: the next one may be
    // another run's.
    gcTime: 0,
    // None of the refusals above changes on a retry.
    retry: false,
  });

  if (query.data === undefined) {
    return (
      <div>
        {t(
          query.isError
            ? loadErrorKey(query.error)
            : "serverDetail.installLog.loading",
        )}
      </div>
    );
  }
  // A failed refetch keeps the log loaded earlier, in the same place so the
  // view keeps its scroll position, under a banner that says so.
  const tail = tailLines(
    decodeBase64Text(query.data.content_base64, {
      path: INSTALL_LOG_PATH,
      mcVersion: null,
    }).text,
    INSTALL_LOG_TAIL_LINES,
  );
  return (
    <>
      {query.isError && (
        <div role="alert">
          {t(loadErrorKey(query.error))} {t("serverDetail.installLog.stale")}
        </div>
      )}
      {tail.truncated && (
        <div>
          {t("serverDetail.installLog.truncated", {
            count: INSTALL_LOG_TAIL_LINES,
          })}
        </div>
      )}
      <InstallLogView text={tail.text} loader={loader} />
    </>
  );
}

/**
 * The tail itself, opened at its end, where the failure is. It scrolls there
 * once, on mount: the log of a finished install does not grow.
 */
function InstallLogView({ text, loader }: { text: string; loader: string }) {
  const ref = useRef<HTMLPreElement>(null);
  useLayoutEffect(() => {
    if (ref.current !== null) {
      ref.current.scrollTop = ref.current.scrollHeight;
    }
  }, []);
  return (
    <pre
      ref={ref}
      className="log-view install-log-view"
      role="log"
      aria-label={t("serverDetail.installLog.label", { loader })}
    >
      {text}
    </pre>
  );
}
