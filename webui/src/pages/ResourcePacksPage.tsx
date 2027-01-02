/**
 * Resource pack library management page.
 *
 * Lists all resource packs, with upload (multipart), download (authenticated
 * blob), and delete (typed-confirm) actions. Available to all authenticated
 * users; upload is visible only when the list says the caller may upload, and
 * delete only to the uploader or platform admins.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import {
  ApiError,
  api,
  CREDENTIAL_REQUIRED_FOR_BODY,
  isUploadAbortError,
  postFormWithProgress,
} from "../api/client.ts";
import { downloadFile } from "../api/download.ts";
import { apiPath } from "../api/path.ts";
import type { components } from "../api/schema";
import { useCurrentUser } from "../auth/useCurrentUser.ts";
import { ConfirmDialog } from "../components/ConfirmDialog.tsx";
import { FilePicker } from "../components/FilePicker.tsx";
import { Modal } from "../components/Modal.tsx";
import { PageTitle } from "../components/PageTitle.tsx";
import { useToast } from "../components/Toast.tsx";
import { UploadProgressList } from "../components/UploadProgress.tsx";
import { trackUpload } from "../components/useUploadProgress.ts";
import { formatDateTime, humanizeBytes, shortId } from "../format.ts";
import { type TranslationKey, t } from "../i18n/index.ts";
import { useOnForbidden } from "../permissions/useOnForbidden.ts";
import { classifyQueryResult } from "../queryState.ts";
import { refusedByProxy } from "./unanswered.ts";

type ResourcePackResponse = components["schemas"]["ResourcePackResponse"];

const PACKS_KEY = ["resource-packs"] as const;

// The refusals that name their cause, by reason. Anything else says only which
// action failed.
const REASON_KEY: Record<string, TranslationKey> = {
  // The object store is down. An upload or a download creates no pack, so
  // trying again is the remedy. A delete never answers it: the API removes the
  // pack first and treats the stored file's cleanup as best-effort.
  storage_unavailable: "resourcePacks.error.storageUnavailable",
  // The file's name, not its content: renaming the file is the remedy.
  invalid_filename: "resourcePacks.error.invalidFilename",
  filename_not_zip: "resourcePacks.error.notZip",
  invalid_resource_pack: "resourcePacks.error.invalidPack",
  // The name typed in the dialog.
  invalid_display_name: "resourcePacks.error.invalidDisplayName",
  upload_busy: "resourcePacks.error.uploadBusy",
  insufficient_storage: "common.insufficientStorage",
  // The storage backend keeps no packs at all.
  resource_pack_store_unavailable: "resourcePacks.error.noStore",
  // A lapsed session the client's one refresh could not mend.
  [CREDENTIAL_REQUIRED_FOR_BODY]: "login.sessionExpired",
  resource_pack_in_use: "resourcePacks.error.inUse",
  not_found: "resourcePacks.error.gone",
};

function errorKey(error: unknown, fallback: TranslationKey): TranslationKey {
  if (!(error instanceof ApiError)) {
    return fallback;
  }
  if (refusedByProxy(error.status, error.reason)) {
    return "common.uploadRefusedByProxy";
  }
  return error.reason !== undefined
    ? (REASON_KEY[error.reason] ?? fallback)
    : fallback;
}

export function ResourcePacksPage() {
  const { showToast } = useToast();
  const queryClient = useQueryClient();
  const onForbidden = useOnForbidden();
  const currentUser = useCurrentUser();
  const isAdmin = currentUser.data?.is_platform_admin === true;
  const userId = currentUser.data?.id;

  const [uploadOpen, setUploadOpen] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<ResourcePackResponse | null>(
    null,
  );

  const listQuery = useQuery({
    queryKey: PACKS_KEY,
    queryFn: ({ signal }) => api.get("/api/resource-packs", { signal }),
  });
  const listState = classifyQueryResult(listQuery);
  const canUpload = listQuery.data?.can_upload === true;

  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: PACKS_KEY });
  };

  // A delete or download of a pack another user may have deleted, which leaves
  // the list once it is read again.
  const onPackError = (error: unknown, fallback: TranslationKey) => {
    if (onForbidden(error)) return;
    if (error instanceof ApiError && error.reason === "not_found") {
      refresh();
    }
    showToast(t(errorKey(error, fallback)), "error");
  };

  const remove = useMutation({
    mutationFn: (pack: ResourcePackResponse) =>
      api.delete(
        apiPath("/api/resource-packs/{resource_pack_id}", {
          resource_pack_id: pack.id,
        }),
      ),
    onSuccess: () => {
      showToast(t("resourcePacks.deleted"), "success");
      refresh();
    },
    onError: (error) => onPackError(error, "resourcePacks.error.deleteFailed"),
  });

  const download = useMutation({
    mutationFn: (pack: ResourcePackResponse) =>
      downloadFile(
        apiPath("/api/resource-packs/{resource_pack_id}/download", {
          resource_pack_id: pack.id,
        }),
        pack.filename,
      ),
    onError: (error) =>
      onPackError(error, "resourcePacks.error.downloadFailed"),
  });

  function canDelete(pack: ResourcePackResponse): boolean {
    return isAdmin || pack.uploaded_by === userId;
  }

  return (
    <div className="resource-packs">
      <div className="page-head">
        <div>
          <PageTitle page={t("page.resourcePacks")} />
          <h1>{t("page.resourcePacks")}</h1>
          <div className="sub">{t("resourcePacks.subtitle")}</div>
        </div>
        <div className="actions">
          {canUpload && (
            <button
              type="button"
              className="btn primary"
              onClick={() => setUploadOpen(true)}
            >
              {t("resourcePacks.upload")}
            </button>
          )}
        </div>
      </div>

      {listState.kind === "pending" ? (
        <p className="sub" role="status">
          {t("resourcePacks.loading")}
        </p>
      ) : /* Error only when there is nothing to show (initial load failed).
           A failed background refetch retains `data`, so the cached page
           keeps rendering through transient API blips. */
      listState.kind === "error" ? (
        <p className="field-error" role="alert">
          {t("resourcePacks.loadError")}
        </p>
      ) : (
        <div className="card table-card">
          {listState.data.resource_packs.length === 0 ? (
            <p className="sub">{t("resourcePacks.empty")}</p>
          ) : (
            <table className="data">
              <thead>
                <tr>
                  <th>{t("resourcePacks.col.displayName")}</th>
                  <th>{t("resourcePacks.col.filename")}</th>
                  <th>{t("resourcePacks.col.size")}</th>
                  <th>{t("resourcePacks.col.sha1")}</th>
                  <th>{t("resourcePacks.col.uploaded")}</th>
                  <th>{t("resourcePacks.col.uploader")}</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {listState.data.resource_packs.map((pack) => (
                  <tr key={pack.id}>
                    <td>{pack.display_name}</td>
                    <td>{pack.filename}</td>
                    <td className="num">{humanizeBytes(pack.size_bytes)}</td>
                    <td title={pack.sha1_hash}>{pack.sha1_hash.slice(0, 8)}</td>
                    <td>{formatDateTime(pack.created_at)}</td>
                    <td title={pack.uploaded_by}>
                      {shortId(pack.uploaded_by)}
                    </td>
                    <td className="row-actions">
                      <button
                        type="button"
                        className="btn sm"
                        onClick={() => download.mutate(pack)}
                      >
                        {t("resourcePacks.download")}
                      </button>
                      {canDelete(pack) && (
                        <button
                          type="button"
                          className="btn sm danger"
                          onClick={() => setDeleteTarget(pack)}
                        >
                          {t("resourcePacks.delete")}
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      )}

      {uploadOpen && (
        <UploadDialog
          onSuccess={() => {
            showToast(t("resourcePacks.uploaded"), "success");
            refresh();
          }}
          onClose={() => setUploadOpen(false)}
        />
      )}

      <ConfirmDialog
        open={deleteTarget !== null}
        title={t("resourcePacks.deleteDialog.title")}
        body={t("resourcePacks.deleteDialog.body")}
        confirmPhrase={deleteTarget?.display_name ?? ""}
        confirmLabel={t("resourcePacks.deleteDialog.confirm")}
        promptLabel={t("resourcePacks.deleteDialog.prompt")}
        onConfirm={() => {
          const target = deleteTarget;
          setDeleteTarget(null);
          if (target !== null) {
            remove.mutate(target);
          }
        }}
        onClose={() => setDeleteTarget(null)}
      />
    </div>
  );
}

function UploadDialog({
  onSuccess,
  onClose,
}: {
  /** The pack was uploaded, whether or not this dialog is still open. */
  onSuccess: () => void;
  onClose: () => void;
}) {
  const MAX_UPLOAD_BYTES = 256 * 1024 * 1024;
  const { showToast } = useToast();
  const onForbidden = useOnForbidden();
  const [displayName, setDisplayName] = useState("");
  const [file, setFile] = useState<File | null>(null);

  const upload = useMutation({
    mutationFn: ({ name, f }: { name: string; f: File }) => {
      const form = new FormData();
      form.append("display_name", name);
      form.append("file", f);
      return trackUpload(f, (onProgress, signal) =>
        postFormWithProgress("/api/resource-packs", form, onProgress, signal),
      );
    },
    onSuccess: () => {
      onSuccess();
    },
    onError: (error) => {
      if (isUploadAbortError(error)) return;
      if (onForbidden(error)) return;
      showToast(
        t(errorKey(error, "resourcePacks.error.uploadFailed")),
        "error",
      );
    },
  });

  const nameEmpty = displayName.trim() === "";

  return (
    <Modal
      open={true}
      title={t("resourcePacks.uploadDialog.title")}
      onClose={onClose}
      footer={
        <>
          <button type="button" className="btn ghost" onClick={onClose}>
            {t("common.cancel")}
          </button>
          <button
            type="button"
            className="btn primary"
            disabled={nameEmpty || file === null || upload.isPending}
            onClick={() => {
              if (!nameEmpty && file !== null) {
                if (file.size > MAX_UPLOAD_BYTES) {
                  showToast(t("resourcePacks.error.tooLarge"), "error");
                  return;
                }
                // The callbacks of a `mutate` call do not run once this
                // dialog has closed, so an answer leaves the one opened since
                // alone.
                upload.mutate(
                  { name: displayName.trim(), f: file },
                  { onSuccess: onClose },
                );
              }
            }}
          >
            {upload.isPending
              ? t("resourcePacks.uploadDialog.uploading")
              : t("resourcePacks.uploadDialog.submit")}
          </button>
        </>
      }
    >
      <label className="field">
        {t("resourcePacks.uploadDialog.displayName")}
        <input
          type="text"
          value={displayName}
          onChange={(e) => setDisplayName(e.target.value)}
        />
      </label>
      <label className="field" htmlFor="rp-upload-file">
        {t("resourcePacks.uploadDialog.file")}
      </label>
      <FilePicker
        id="rp-upload-file"
        accept=".zip"
        file={file}
        onSelect={setFile}
      />
      <UploadProgressList />
    </Modal>
  );
}
