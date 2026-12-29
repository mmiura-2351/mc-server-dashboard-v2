// @vitest-environment node
// DOM-free contract test: the Files tab renders the selected presentation.
import { describe, expect, it } from "vitest";
import { ApiError } from "../api/client.ts";
import { FileTooLargeToEditError, UnencodableTextError } from "./fileText.ts";
import {
  fileChangeErrorPresentation,
  fileListErrorPresentation,
  fileOperationErrorPresentation,
  fileReadErrorPresentation,
  fileRollbackErrorPresentation,
  fileSaveErrorPresentation,
} from "./serverFilesErrorPresentation.ts";

describe("fileSaveErrorPresentation", () => {
  it.each([
    "path_too_deep",
    "name_too_long",
    "path_too_long",
    "invalid_name_character",
  ])(
    "asks for a rename when the saved file's name is refused: %s (#3973)",
    (reason) => {
      expect(fileSaveErrorPresentation(new ApiError(422, { reason }))).toEqual({
        key: "files.error.nameNoLongerAllowed",
      });
    },
  );

  it.each([
    ["another 422", new ApiError(422, { reason: "platform_managed_key" })],
    [
      "the reason on another status",
      new ApiError(409, { reason: "name_too_long" }),
    ],
    ["a local refusal", new UnencodableTextError()],
  ])("leaves %s to the operation's presentation", (_label, error) => {
    expect(fileSaveErrorPresentation(error)).toBeUndefined();
  });
});

describe("fileRollbackErrorPresentation", () => {
  it("names the rollback when the server is not stopped (#4147)", () => {
    expect(
      fileRollbackErrorPresentation(
        new ApiError(409, { reason: "server_not_stopped" }),
      ),
    ).toEqual({ key: "files.error.rollbackServerMustBeStopped" });
  });

  it.each([
    ["another 409", new ApiError(409, { reason: "server_assigned" })],
    [
      "the reason on another status",
      new ApiError(422, { reason: "server_not_stopped" }),
    ],
    ["a 403", new ApiError(403, { reason: "forbidden" })],
    ["a non-API error", new Error("boom")],
  ])("leaves %s to the operation's presentation", (_label, error) => {
    expect(fileRollbackErrorPresentation(error)).toBeUndefined();
  });
});

describe("fileChangeErrorPresentation (#3317)", () => {
  it("says a change the store stopped answering during may have been applied", () => {
    expect(
      fileChangeErrorPresentation(
        new ApiError(503, { reason: "storage_unavailable" }),
      ),
    ).toEqual({ key: "files.error.storageMayHaveApplied" });
  });

  it.each([
    ["another 503", new ApiError(503, { reason: "worker_unavailable" })],
    [
      "the reason on another status",
      new ApiError(409, { reason: "storage_unavailable" }),
    ],
    ["a 404", new ApiError(404, { reason: "not_found" })],
    ["a non-API error", new Error("boom")],
  ])("leaves %s to the operation's presentation", (_label, error) => {
    expect(fileChangeErrorPresentation(error)).toBeUndefined();
  });
});

describe("fileOperationErrorPresentation", () => {
  it.each([
    [
      "maps a local encoding refusal",
      new UnencodableTextError(),
      { key: "files.error.unencodableText" },
    ],
    [
      "maps a local over-size refusal",
      new FileTooLargeToEditError(),
      { key: "files.error.editTooLarge" },
    ],
    [
      "maps a missing file by status",
      new ApiError(404, { reason: "not_found" }),
      { key: "files.error.notFound" },
    ],
    [
      // One neutral reason for every operation, upload and folder creation
      // included.
      "maps server_unsettled to the neutral stop message",
      new ApiError(409, { reason: "server_unsettled" }),
      { key: "files.error.notStopped" },
    ],
    [
      "maps server_not_stopped to the neutral stop message",
      new ApiError(409, { reason: "server_not_stopped" }),
      { key: "files.error.notStopped" },
    ],
    [
      "maps server_busy to the contention message",
      new ApiError(409, { reason: "server_busy" }),
      { key: "files.error.serverBusy" },
    ],
    [
      // A write the stop's Worker still holds the server for: waiting for the
      // release is the remedy, not stopping the server.
      "maps server_assigned to the release message",
      new ApiError(409, { reason: "server_assigned" }),
      { key: "common.serverAssigned" },
    ],
    [
      "says that a file is in the way of the path",
      new ApiError(409, { reason: "destination_exists" }),
      { key: "files.error.fileInTheWay" },
    ],
    [
      "maps an otherwise unclassified conflict",
      new ApiError(409, { reason: "some_future_reason" }),
      { key: "files.error.conflict" },
    ],
    [
      "names an archive's own limits apart from an upload's (#5760)",
      new ApiError(413, { reason: "archive_too_large" }),
      { key: "files.error.archiveTooLarge" },
    ],
    [
      "maps an oversized file by status",
      new ApiError(413, { reason: "file_too_large" }),
      { key: "files.error.fileTooLarge" },
    ],
    [
      "tells a proxy's cap on an upload apart (#5758)",
      new ApiError(413, undefined),
      { key: "common.uploadRefusedByProxy" },
    ],
    [
      "maps a body refused for want of a credential to the lapsed session",
      new ApiError(413, { reason: "credential_required_for_body" }),
      { key: "login.sessionExpired" },
    ],
    [
      "maps an invalid path",
      new ApiError(422, { reason: "invalid_path" }),
      { key: "files.error.invalidPath" },
    ],
    [
      "maps a directory targeted as a file",
      new ApiError(422, { reason: "is_a_directory" }),
      { key: "files.error.isDirectory" },
    ],
    [
      "maps a file targeted as a directory",
      new ApiError(422, { reason: "not_a_directory" }),
      { key: "files.error.notDirectory" },
    ],
    [
      "maps a refused symlink",
      new ApiError(422, { reason: "symlink_refused" }),
      { key: "files.error.symlinkRefused" },
    ],
    [
      "maps an overlong name",
      new ApiError(422, { reason: "name_too_long" }),
      { key: "files.error.nameTooLong" },
    ],
    [
      "maps an upload's file name no file can carry (#3922)",
      new ApiError(422, { reason: "invalid_filename" }),
      { key: "files.error.invalidFilename" },
    ],
    [
      "maps a platform-managed key with its targeted key",
      new ApiError(422, {
        reason: "platform_managed_key",
        key: "rcon.password",
      }),
      {
        key: "files.error.platformManagedKey",
        params: { key: "rcon.password" },
      },
    ],
    [
      "falls back when a platform-managed key has no target",
      new ApiError(422, { reason: "platform_managed_key" }),
      { key: "files.error.invalidInput" },
    ],
    [
      "maps a platform-managed path",
      new ApiError(422, { reason: "platform_managed_path" }),
      { key: "files.error.platformManagedPath" },
    ],
    [
      "maps the reserved generation-marker name (#3433)",
      new ApiError(422, { reason: "reserved_name" }),
      { key: "files.error.reservedName" },
    ],
    [
      "maps a destination nested too deep (#3973)",
      new ApiError(422, { reason: "path_too_deep" }),
      { key: "files.error.pathTooDeep" },
    ],
    [
      "maps a destination path too long (#3973)",
      new ApiError(422, { reason: "path_too_long" }),
      { key: "files.error.pathTooLong" },
    ],
    [
      "maps a destination name with a character no name may carry (#3973)",
      new ApiError(422, { reason: "invalid_name_character" }),
      { key: "files.error.invalidNameCharacter" },
    ],
    [
      "maps an archive that does not read back (#3769)",
      new ApiError(422, { reason: "invalid_archive" }),
      { key: "files.error.invalidArchive" },
    ],
    [
      "shows no detail for an archive refusal whose detail is empty (#3892)",
      new ApiError(422, { reason: "invalid_archive", detail: "" }),
      { key: "files.error.invalidArchive" },
    ],
    [
      "maps an otherwise invalid input",
      new ApiError(422, { reason: "unknown_validation_reason" }),
      { key: "files.error.invalidInput" },
    ],
    [
      "maps an unavailable worker by status",
      new ApiError(503, { reason: "worker_unavailable" }),
      { key: "files.error.workerUnavailable" },
    ],
    [
      "maps a reason-less 503 to the unavailable worker",
      new ApiError(503, {}),
      { key: "files.error.workerUnavailable" },
    ],
    [
      "maps unavailable storage apart from the unavailable worker",
      new ApiError(503, { reason: "storage_unavailable" }),
      { key: "files.error.storageUnavailable" },
    ],
    [
      "maps too many archive uploads at once apart from the worker (#3843)",
      new ApiError(503, { reason: "upload_busy" }),
      { key: "files.error.uploadBusy" },
    ],
    [
      "names the database for a 503 database_unavailable apart from the worker (#4010)",
      new ApiError(503, { reason: "database_unavailable" }),
      { key: "common.databaseUnavailable" },
    ],
    [
      "names an interrupted operation for a 503 lifecycle_lock_lost apart from the worker (#4498)",
      new ApiError(503, { reason: "lifecycle_lock_lost" }),
      { key: "common.lifecycleLockLost" },
    ],
    [
      "falls back for an unknown API status",
      new ApiError(500, { reason: "internal_error" }),
      { key: "files.error.generic" },
    ],
    [
      "falls back for a non-API error",
      new Error("boom"),
      { key: "files.error.generic" },
    ],
  ])("%s", (_name, error, expected) => {
    expect(fileOperationErrorPresentation(error)).toEqual(expected);
  });
});

describe("fileReadErrorPresentation", () => {
  it.each([
    [
      "maps a missing file",
      new ApiError(404, { reason: "not_found" }),
      { key: "files.error.notFound" },
    ],
    [
      "maps a special file the API refuses to read",
      new ApiError(422, { reason: "invalid_path" }),
      { key: "files.error.invalidPath" },
    ],
    [
      "maps a refused symlink",
      new ApiError(422, { reason: "symlink_refused" }),
      { key: "files.error.symlinkRefused" },
    ],
    [
      "maps a directory opened as a file",
      new ApiError(422, { reason: "is_a_directory" }),
      { key: "files.error.isDirectory" },
    ],
    [
      "maps an oversized file to the read cap, not the edit cap",
      new ApiError(413, { reason: "file_too_large" }),
      { key: "files.error.readTooLarge" },
    ],
    [
      "maps a server in transition to the read wording",
      new ApiError(409, { reason: "server_unsettled" }),
      { key: "files.error.readUnsettled" },
    ],
    [
      "maps an unavailable worker",
      new ApiError(503, { reason: "worker_unavailable" }),
      { key: "files.error.workerUnavailable" },
    ],
    [
      "maps unavailable storage",
      new ApiError(503, { reason: "storage_unavailable" }),
      { key: "files.error.storageUnavailable" },
    ],
    [
      "falls back to the open message for an unclassified API failure",
      new ApiError(500, { reason: "internal_error" }),
      { key: "files.openError" },
    ],
    [
      "falls back to the open message for a denied read",
      new ApiError(403, { reason: "permission_denied" }),
      { key: "files.openError" },
    ],
    [
      "falls back to the open message for a non-API error",
      new Error("boom"),
      { key: "files.openError" },
    ],
  ])("%s", (_name, error, expected) => {
    expect(fileReadErrorPresentation(error, false)).toEqual(expected);
  });
});

describe("fileListErrorPresentation (#3323)", () => {
  it.each([
    [
      "maps unavailable storage to the operations' storage message",
      new ApiError(503, { reason: "storage_unavailable" }),
      { key: "files.error.storageUnavailable" },
    ],
    [
      "keeps the list message for an unavailable worker",
      new ApiError(503, { reason: "worker_unavailable" }),
      { key: "files.listError" },
    ],
    [
      "keeps the list message for an unclassified API failure",
      new ApiError(500, { reason: "internal_error" }),
      { key: "files.listError" },
    ],
    [
      "keeps the list message for a non-API error",
      new Error("boom"),
      { key: "files.listError" },
    ],
  ])("%s", (_name, error, expected) => {
    expect(fileListErrorPresentation(error)).toEqual(expected);
  });
});
