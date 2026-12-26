import { onSessionEnd } from "../auth/sessionEnd.ts";

/** A drop or a paste of files. */
export interface StoredBatch {
  /** It has ended, or waits for an answer: it stores nothing now, so a listing
   * read sent now holds all that it has stored. */
  idle: boolean;
}

/** A file that a batch stored, or a folder that it created. */
export interface StoredEntry {
  kind: "file" | "directory";
  size: number;
  batch: StoredBatch;
  /** A read sent while the batch was idle has answered, so it holds this entry.
   * The tab drops the entry once it shows that read. */
  listed?: boolean;
}

/** The entries of one server, by path. */
export type StoredFiles = Map<string, StoredEntry>;

// What the drops and pastes have stored on each server. A batch reads the listing
// again only when it ends, and a read sent before that may answer without a file
// stored since. So the Files tab lists these too, and its overwrite checks count
// them, until it shows a read sent while their batch was idle.
//
// They are held at module scope because a batch goes on when the user leaves the
// tab, and is still running when they come back.
const servers = new Map<string, StoredFiles>();
let version = 0;
let timer: ReturnType<typeof setTimeout> | null = null;
const listeners = new Set<() => void>();

/** Tell the Files tab on screen that the entries changed. */
export function storedFilesChanged() {
  version += 1;
  for (const listener of listeners) {
    listener();
  }
}

/** The entries of a server, to read or to delete from. */
export function storedFilesOf(serverId: string): StoredFiles {
  let files = servers.get(serverId);
  if (files === undefined) {
    files = new Map();
    servers.set(serverId, files);
  }
  return files;
}

export function addStoredFile(
  serverId: string,
  path: string,
  entry: StoredEntry,
) {
  storedFilesOf(serverId).set(path, entry);
  // The list is drawn again for many small files at once, not for each.
  if (timer === null) {
    timer = setTimeout(() => {
      timer = null;
      storedFilesChanged();
    }, 200);
  }
}

export function subscribeStoredFiles(listener: () => void) {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

/** Grows with every change of the entries. */
export function getStoredFilesVersion() {
  return version;
}

/** Drop every entry. The next user sees none of this one's. */
export function clearStoredFiles() {
  servers.clear();
}

onSessionEnd(clearStoredFiles);
