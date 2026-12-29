import { useId } from "react";
import { humanizeBytes } from "../format.ts";
import { t } from "../i18n/index.ts";
import { useUploadProgress } from "./useUploadProgress.ts";

// The progress bar of one upload: its name and a percentage-filled bar plus the
// transferred / total bytes and elapsed time.
interface UploadProgressProps {
  name: string;
  loaded: number;
  total: number;
  percent: number;
  elapsedMs: number;
  /** When provided, a cancel button is rendered. */
  onCancel?: () => void;
}

export function UploadProgress({
  name,
  loaded,
  total,
  percent,
  elapsedMs,
  onCancel,
}: UploadProgressProps) {
  const nameId = useId();
  const seconds = Math.round(elapsedMs / 1000);
  const bytes = t("upload.bytes", {
    loaded: humanizeBytes(loaded),
    total: humanizeBytes(total),
  });

  return (
    <div className="upload-progress">
      <div
        className="upload-bar"
        role="progressbar"
        aria-label={t("upload.label")}
        aria-describedby={nameId}
        aria-valuenow={percent}
        aria-valuemin={0}
        aria-valuemax={100}
      >
        <div className="upload-bar-fill" style={{ width: `${percent}%` }} />
      </div>
      <div className="upload-progress-meta">
        <span id={nameId} className="upload-progress-name">
          {name}
        </span>
        <span>{t("upload.percent", { percent })}</span>
        {total > 0 && <span>{bytes}</span>}
        <span>{t("upload.elapsed", { seconds })}</span>
        {onCancel !== undefined && (
          <button
            type="button"
            className="btn ghost small"
            aria-describedby={nameId}
            onClick={onCancel}
          >
            {t("common.cancel")}
          </button>
        )}
      </div>
    </div>
  );
}

// A bar for each upload being sent, driven by `useUploadProgress`. Used by every
// upload site (resource packs, backups, files, plugins, server import, server
// from a modpack) so the feedback is identical everywhere.
export function UploadProgressList() {
  return useUploadProgress().map((upload) => (
    <UploadProgress
      key={upload.id}
      name={upload.name}
      loaded={upload.loaded}
      total={upload.total}
      percent={upload.percent}
      elapsedMs={upload.elapsedMs}
      onCancel={upload.cancel}
    />
  ));
}
