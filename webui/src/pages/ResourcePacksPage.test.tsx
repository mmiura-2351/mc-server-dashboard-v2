import {
  act,
  fireEvent,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { clearAccessToken } from "../auth/tokenStore.ts";
import {
  _resetForTesting as resetUploadProgress,
  useUploadProgress,
} from "../components/useUploadProgress.ts";
import { en } from "../i18n/en.ts";
import { t } from "../i18n/index.ts";
import { ja } from "../i18n/ja.ts";
import {
  installMockXhrUpload,
  reportUploadProgress,
} from "../test/mockXhrUpload.ts";
import { renderApp } from "../test/render.tsx";

// Resource packs library page. Driven through the real router + providers via
// renderApp; a fetch mock dispatches on URL + method so a single case can stand
// up bootstrap (/users/me, /communities, permissions) plus the resource pack
// list, upload, download, and delete.

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function emptyResponse(status = 204): Response {
  return new Response(null, { status });
}

function errorResponse(status: number, reason?: string): Response {
  return new Response(JSON.stringify({ reason }), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function tokenResponse(): Response {
  return jsonResponse({
    access_token: "fresh",
    token_type: "bearer",
  });
}

const fetchMock = vi.fn();

const ADMIN = {
  id: "u1",
  username: "admin",
  email: "admin@example.com",
  is_platform_admin: true,
};

const NON_ADMIN = {
  id: "u2",
  username: "member",
  email: "member@example.com",
  is_platform_admin: false,
};

const PACKS = {
  resource_packs: [
    {
      id: "rp1",
      display_name: "Faithful",
      filename: "faithful-32x.zip",
      size_bytes: 10_485_760,
      sha1_hash: "abc123def456",
      sha256_hash: "abc123def456abc123def456",
      created_at: "2026-06-10T10:00:00Z",
      updated_at: "2026-06-10T10:00:00Z",
      uploaded_by: "u1",
      download_url: "/api/resource-packs/rp1/download",
      description: null,
    },
    {
      id: "rp2",
      display_name: "Sphax",
      filename: "sphax-128x.zip",
      size_bytes: 52_428_800,
      sha1_hash: "789abc012def",
      sha256_hash: "789abc012def789abc012def",
      created_at: "2026-06-11T14:30:00Z",
      updated_at: "2026-06-11T14:30:00Z",
      uploaded_by: "u2",
      download_url: "/api/resource-packs/rp2/download",
      description: "High-res pack",
    },
  ],
};

const EMPTY_PACKS = { resource_packs: [] };

let calls: { url: string; method: string }[] = [];

interface MockOverrides {
  user?: typeof ADMIN | typeof NON_ADMIN;
  packs?: typeof PACKS | typeof EMPTY_PACKS;
  canUpload?: boolean;
  listError?: boolean;
  uploadError?: boolean;
  uploadHeld?: boolean;
  uploadRefusal?: readonly [status: number, reason: string | undefined];
  gone?: boolean;
  uploadStorageUnavailable?: boolean;
  uploadInvalidFilename?: boolean;
  uploadInvalidDisplayName?: boolean;
  downloadStorageUnavailable?: boolean;
  deleteError?: boolean;
  deleteInUse?: boolean;
}

function signedIn(overrides: MockOverrides = {}) {
  const user = overrides.user ?? ADMIN;
  let packs = overrides.packs ?? PACKS;

  fetchMock.mockImplementation(
    (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = (init?.method ?? "GET").toUpperCase();
      calls.push({ url, method });

      if (url === "/api/users/me") return Promise.resolve(jsonResponse(user));
      if (url === "/api/communities")
        return Promise.resolve(jsonResponse([{ id: "c1", name: "Alpha" }]));
      if (url.endsWith("/me/permissions"))
        return Promise.resolve(jsonResponse({ permissions: [], grants: [] }));

      // Another user deletes the pack once the list is read.
      if (overrides.gone && url.startsWith("/api/resource-packs/rp1")) {
        packs = { resource_packs: PACKS.resource_packs.slice(1) };
        return Promise.resolve(errorResponse(404, "not_found"));
      }

      if (url === "/api/resource-packs" && method === "GET") {
        return Promise.resolve(
          overrides.listError
            ? errorResponse(503)
            : jsonResponse({
                ...packs,
                can_upload: overrides.canUpload ?? true,
              }),
        );
      }

      if (url === "/api/resource-packs" && method === "POST") {
        if (overrides.uploadHeld) return new Promise(() => {});
        if (overrides.uploadRefusal !== undefined) {
          const [status, reason] = overrides.uploadRefusal;
          return Promise.resolve(
            reason === undefined
              ? new Response("<html></html>", {
                  status,
                  headers: { "content-type": "text/html" },
                })
              : errorResponse(status, reason),
          );
        }
        if (overrides.uploadStorageUnavailable) {
          return Promise.resolve(errorResponse(503, "storage_unavailable"));
        }
        if (overrides.uploadInvalidFilename) {
          return Promise.resolve(errorResponse(422, "invalid_filename"));
        }
        if (overrides.uploadInvalidDisplayName) {
          return Promise.resolve(errorResponse(422, "invalid_display_name"));
        }
        return Promise.resolve(
          overrides.uploadError
            ? errorResponse(500)
            : jsonResponse(
                {
                  id: "rp-new",
                  display_name: "New Pack",
                  filename: "newpack.zip",
                  size_bytes: 1024,
                  sha1_hash: "newsha1",
                  sha256_hash: "newsha256",
                  created_at: "2026-06-12T00:00:00Z",
                  updated_at: "2026-06-12T00:00:00Z",
                  uploaded_by: user.id,
                  download_url: "/api/resource-packs/rp-new/download",
                  description: null,
                },
                201,
              ),
        );
      }

      if (url.match(/\/api\/resource-packs\/[^/]+$/) && method === "DELETE") {
        if (overrides.deleteInUse) {
          return Promise.resolve(errorResponse(409, "resource_pack_in_use"));
        }
        return Promise.resolve(
          overrides.deleteError ? errorResponse(500) : emptyResponse(),
        );
      }

      // Download endpoint — return a blob-like response.
      if (url.match(/\/api\/resource-packs\/[^/]+\/download/)) {
        if (overrides.downloadStorageUnavailable) {
          return Promise.resolve(errorResponse(503, "storage_unavailable"));
        }
        return Promise.resolve(
          new Response(new Blob(["fake-zip"]), {
            status: 200,
            headers: { "content-type": "application/zip" },
          }),
        );
      }

      return Promise.resolve(tokenResponse());
    },
  );
}

let restoreXhr: () => void;
beforeEach(() => {
  vi.stubGlobal("fetch", fetchMock);
  fetchMock.mockReset();
  calls = [];
  clearAccessToken();
  // Uploads go through postFormWithProgress (XHR); route XHR through the same
  // fetch dispatcher so the upload hits the mocked POST handler.
  restoreXhr = installMockXhrUpload(fetchMock);
});

afterEach(() => {
  restoreXhr();
  vi.unstubAllGlobals();
});

describe("resource packs library", () => {
  it("renders the list with pack names, filenames, and sizes", async () => {
    signedIn();

    renderApp({ path: "/resource-packs" });

    expect(await screen.findByText("Faithful")).toBeInTheDocument();
    expect(screen.getByText("faithful-32x.zip")).toBeInTheDocument();
    expect(screen.getByText("10.0 MiB")).toBeInTheDocument();

    expect(screen.getByText("Sphax")).toBeInTheDocument();
    expect(screen.getByText("sphax-128x.zip")).toBeInTheDocument();
    expect(screen.getByText("50.0 MiB")).toBeInTheDocument();
  });

  it("shows the empty state when there are no packs", async () => {
    signedIn({ packs: EMPTY_PACKS });

    renderApp({ path: "/resource-packs" });

    expect(
      await screen.findByText(t("resourcePacks.empty")),
    ).toBeInTheDocument();
  });

  it("shows an error when the list fails to load", async () => {
    signedIn({ listError: true });

    renderApp({ path: "/resource-packs" });

    expect(
      await screen.findByText(t("resourcePacks.loadError")),
    ).toBeInTheDocument();
  });

  it.each([
    ["member can delete only their own pack", NON_ADMIN, 1],
    ["platform admin can delete every pack", ADMIN, 2],
  ] as const)("%s", async (_caseId, user, expectedDeleteButtons) => {
    signedIn({ user });

    renderApp({ path: "/resource-packs" });

    await screen.findByText("Faithful");

    const deleteButtons = screen.getAllByRole("button", {
      name: t("resourcePacks.delete"),
    });
    expect(deleteButtons).toHaveLength(expectedDeleteButtons);
  });

  it("shows no Upload to a user the API would refuse", async () => {
    signedIn({ user: NON_ADMIN, canUpload: false });

    renderApp({ path: "/resource-packs" });

    await screen.findByText("Faithful");
    expect(
      screen.queryByRole("button", { name: t("resourcePacks.upload") }),
    ).not.toBeInTheDocument();
  });

  it.each([
    ["a platform admin", ADMIN],
    ["a member with server:update by a role", NON_ADMIN],
  ] as const)("shows Upload to %s", async (_caseId, user) => {
    signedIn({ user, canUpload: true });

    renderApp({ path: "/resource-packs" });

    expect(
      await screen.findByRole("button", { name: t("resourcePacks.upload") }),
    ).toBeInTheDocument();
  });

  it("uploads a resource pack through the dialog", async () => {
    signedIn();

    renderApp({ path: "/resource-packs" });

    const uploadButton = await screen.findByRole("button", {
      name: t("resourcePacks.upload"),
    });
    fireEvent.click(uploadButton);

    // Fill display name.
    const nameInput = await screen.findByRole("textbox");
    fireEvent.change(nameInput, { target: { value: "My Pack" } });

    // Select file.
    const fileInput = screen.getByLabelText(
      t("common.chooseFile"),
    ) as HTMLInputElement;
    const file = new File(["content"], "mypack.zip", {
      type: "application/zip",
    });
    fireEvent.change(fileInput, { target: { files: [file] } });

    // Submit.
    const submitButton = screen.getByRole("button", {
      name: t("resourcePacks.uploadDialog.submit"),
    });
    fireEvent.click(submitButton);

    await waitFor(() => {
      expect(
        calls.some(
          (c) => c.method === "POST" && c.url === "/api/resource-packs",
        ),
      ).toBe(true);
    });

    expect(
      await screen.findByText(t("resourcePacks.uploaded")),
    ).toBeInTheDocument();
  });

  it("resets upload progress on successful upload (#1984)", async () => {
    resetUploadProgress();
    signedIn();

    renderApp({ path: "/resource-packs" });

    const uploadButton = await screen.findByRole("button", {
      name: t("resourcePacks.upload"),
    });
    fireEvent.click(uploadButton);

    const nameInput = await screen.findByRole("textbox");
    fireEvent.change(nameInput, { target: { value: "My Pack" } });

    const fileInput = screen.getByLabelText(
      t("common.chooseFile"),
    ) as HTMLInputElement;
    const file = new File(["content"], "mypack.zip", {
      type: "application/zip",
    });
    fireEvent.change(fileInput, { target: { files: [file] } });

    const submitButton = screen.getByRole("button", {
      name: t("resourcePacks.uploadDialog.submit"),
    });
    fireEvent.click(submitButton);

    await screen.findByText(t("resourcePacks.uploaded"));

    // The shared list of uploads must be empty after a successful upload —
    // otherwise other upload surfaces show a stale progress bar.
    const { result } = renderHook(() => useUploadProgress());
    expect(result.current).toEqual([]);
  });

  // Once its body is sent the API stores the pack even if the client goes, so
  // an abort would only hide it.
  it("offers Cancel while the body uploads, not once it is all sent (#5009)", async () => {
    resetUploadProgress();
    signedIn({ uploadHeld: true });

    renderApp({ path: "/resource-packs" });

    fireEvent.click(
      await screen.findByRole("button", { name: t("resourcePacks.upload") }),
    );
    fireEvent.change(await screen.findByRole("textbox"), {
      target: { value: "My Pack" },
    });
    fireEvent.change(screen.getByLabelText(t("common.chooseFile")), {
      target: { files: [new File(["content"], "mypack.zip")] },
    });
    fireEvent.click(
      screen.getByRole("button", {
        name: t("resourcePacks.uploadDialog.submit"),
      }),
    );
    const bar = await screen.findByRole("progressbar");
    // The dialog's footer has a Cancel of its own; this is the bar's.
    const cancel = () =>
      within(bar.closest(".upload-progress") as HTMLElement).queryByRole(
        "button",
        { name: t("common.cancel") },
      );

    act(() => reportUploadProgress(999, 1000));
    expect(cancel()).toBeInTheDocument();

    act(() => reportUploadProgress(1000, 1000));
    expect(bar).toHaveAttribute("aria-valuenow", "100");
    expect(cancel()).toBeNull();

    act(() => resetUploadProgress());
  });

  it("leaves the upload dialog opened next, and its name, as they were at a cancelled upload's answer", async () => {
    resetUploadProgress();
    signedIn();
    const routed = fetchMock.getMockImplementation();
    let answer = () => {};
    fetchMock.mockImplementation(
      (input: RequestInfo | URL, init?: RequestInit) =>
        String(input) === "/api/resource-packs" && init?.method === "POST"
          ? new Promise<Response>((resolve) => {
              answer = () => resolve(jsonResponse({}, 201));
            })
          : routed?.(input, init),
    );
    renderApp({ path: "/resource-packs" });
    const open = async () =>
      fireEvent.click(
        await screen.findByRole("button", { name: t("resourcePacks.upload") }),
      );
    const listReads = () =>
      calls.filter((c) => c.method === "GET" && c.url === "/api/resource-packs")
        .length;
    await open();
    fireEvent.change(await screen.findByRole("textbox"), {
      target: { value: "First" },
    });
    fireEvent.change(screen.getByLabelText(t("common.chooseFile")), {
      target: { files: [new File(["content"], "first.zip")] },
    });
    fireEvent.click(
      screen.getByRole("button", {
        name: t("resourcePacks.uploadDialog.submit"),
      }),
    );
    await screen.findByRole("progressbar");
    fireEvent.keyDown(document, { key: "Escape" });
    await open();
    fireEvent.change(await screen.findByRole("textbox"), {
      target: { value: "Second" },
    });
    const reads = listReads();

    await act(async () => answer());
    expect(
      await screen.findByText(t("resourcePacks.uploaded")),
    ).toBeInTheDocument();
    await waitFor(() => expect(listReads()).toBeGreaterThan(reads));
    expect(screen.getByRole("textbox")).toHaveValue("Second");
  });

  it("shows an error toast when upload fails", async () => {
    signedIn({ uploadError: true });

    renderApp({ path: "/resource-packs" });

    const uploadButton = await screen.findByRole("button", {
      name: t("resourcePacks.upload"),
    });
    fireEvent.click(uploadButton);

    const nameInput = await screen.findByRole("textbox");
    fireEvent.change(nameInput, { target: { value: "Bad Pack" } });

    const fileInput = screen.getByLabelText(
      t("common.chooseFile"),
    ) as HTMLInputElement;
    const file = new File(["content"], "bad.zip", {
      type: "application/zip",
    });
    fireEvent.change(fileInput, { target: { files: [file] } });

    const submitButton = screen.getByRole("button", {
      name: t("resourcePacks.uploadDialog.submit"),
    });
    fireEvent.click(submitButton);

    expect(
      await screen.findByText(t("resourcePacks.error.uploadFailed")),
    ).toBeInTheDocument();
  });

  it("names the storage outage when an upload answers 503 storage_unavailable", async () => {
    // Nothing was stored and no pack was created, so the upload is worth
    // sending again — which the generic toast would not say.
    signedIn({ uploadStorageUnavailable: true });

    renderApp({ path: "/resource-packs" });

    fireEvent.click(
      await screen.findByRole("button", { name: t("resourcePacks.upload") }),
    );

    const nameInput = await screen.findByRole("textbox");
    fireEvent.change(nameInput, { target: { value: "My Pack" } });

    const fileInput = screen.getByLabelText(
      t("common.chooseFile"),
    ) as HTMLInputElement;
    const file = new File(["content"], "pack.zip", {
      type: "application/zip",
    });
    fireEvent.change(fileInput, { target: { files: [file] } });

    fireEvent.click(
      screen.getByRole("button", {
        name: t("resourcePacks.uploadDialog.submit"),
      }),
    );

    expect(
      await screen.findByText(t("resourcePacks.error.storageUnavailable")),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(t("resourcePacks.error.uploadFailed")),
    ).not.toBeInTheDocument();
  });

  it("names the filename when an upload answers 422 invalid_filename", async () => {
    // The file's name cannot be stored as a pack's: renaming the file is the
    // remedy, which the generic toast would not say.
    signedIn({ uploadInvalidFilename: true });

    renderApp({ path: "/resource-packs" });

    fireEvent.click(
      await screen.findByRole("button", { name: t("resourcePacks.upload") }),
    );

    const nameInput = await screen.findByRole("textbox");
    fireEvent.change(nameInput, { target: { value: "My Pack" } });

    const fileInput = screen.getByLabelText(
      t("common.chooseFile"),
    ) as HTMLInputElement;
    const file = new File(["content"], "pack.zip", {
      type: "application/zip",
    });
    fireEvent.change(fileInput, { target: { files: [file] } });

    fireEvent.click(
      screen.getByRole("button", {
        name: t("resourcePacks.uploadDialog.submit"),
      }),
    );

    expect(
      await screen.findByText(t("resourcePacks.error.invalidFilename")),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(t("resourcePacks.error.uploadFailed")),
    ).not.toBeInTheDocument();
  });

  it("names the display name when an upload answers 422 invalid_display_name", async () => {
    // A control character or a name over 200 characters: the remedy is in the
    // name field, which the generic toast would not say.
    signedIn({ uploadInvalidDisplayName: true });

    renderApp({ path: "/resource-packs" });

    fireEvent.click(
      await screen.findByRole("button", { name: t("resourcePacks.upload") }),
    );

    const nameInput = await screen.findByRole("textbox");
    fireEvent.change(nameInput, { target: { value: "My Pack" } });

    const fileInput = screen.getByLabelText(
      t("common.chooseFile"),
    ) as HTMLInputElement;
    const file = new File(["content"], "pack.zip", {
      type: "application/zip",
    });
    fireEvent.change(fileInput, { target: { files: [file] } });

    fireEvent.click(
      screen.getByRole("button", {
        name: t("resourcePacks.uploadDialog.submit"),
      }),
    );

    expect(
      await screen.findByText(t("resourcePacks.error.invalidDisplayName")),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(t("resourcePacks.error.uploadFailed")),
    ).not.toBeInTheDocument();
  });

  it.each([
    [422, "invalid_resource_pack", "resourcePacks.error.invalidPack"],
    [422, "filename_not_zip", "resourcePacks.error.notZip"],
    [507, "insufficient_storage", "common.insufficientStorage"],
    [503, "resource_pack_store_unavailable", "resourcePacks.error.noStore"],
    [413, "credential_required_for_body", "login.sessionExpired"],
    // A proxy's cap on the upload.
    [413, undefined, "common.uploadRefusedByProxy"],
  ] as const)(
    "names the cause of an upload's %i %s (#5728)",
    async (status, reason, key) => {
      signedIn({ uploadRefusal: [status, reason] });
      renderApp({ path: "/resource-packs" });
      fireEvent.click(
        await screen.findByRole("button", { name: t("resourcePacks.upload") }),
      );
      fireEvent.change(await screen.findByRole("textbox"), {
        target: { value: "My Pack" },
      });
      fireEvent.change(screen.getByLabelText(t("common.chooseFile")), {
        target: { files: [new File(["content"], "pack.zip")] },
      });
      fireEvent.click(
        screen.getByRole("button", {
          name: t("resourcePacks.uploadDialog.submit"),
        }),
      );

      expect(await screen.findByText(t(key))).toBeInTheDocument();
    },
  );

  // The API refuses all of these with the one reason.
  it.each([
    ["en", en],
    ["ja", ja],
  ] as const)(
    "names each limit an invalid pack can break (%s)",
    (_language, messages) => {
      for (const limit of ["ZIP", "pack.mcmeta", "10,000", "512 MiB"]) {
        expect(messages["resourcePacks.error.invalidPack"]).toContain(limit);
      }
    },
  );

  it.each(["delete", "download"] as const)(
    "says that a pack is gone and drops its row on a %s of it (#5728)",
    async (action) => {
      signedIn({ gone: true });
      renderApp({ path: "/resource-packs" });
      await screen.findByText("Faithful");
      fireEvent.click(
        screen.getAllByRole("button", {
          name: t(`resourcePacks.${action}`),
        })[0],
      );
      if (action === "delete") {
        fireEvent.change(await screen.findByPlaceholderText("Faithful"), {
          target: { value: "Faithful" },
        });
        fireEvent.click(
          screen.getByRole("button", {
            name: t("resourcePacks.deleteDialog.confirm"),
          }),
        );
      }

      expect(
        await screen.findByText(t("resourcePacks.error.gone")),
      ).toBeInTheDocument();
      await waitFor(() => expect(screen.queryByText("Faithful")).toBeNull());
      expect(screen.getByText("Sphax")).toBeInTheDocument();
    },
  );

  it("names the storage outage when a download answers 503 storage_unavailable", async () => {
    signedIn({ downloadStorageUnavailable: true });

    renderApp({ path: "/resource-packs" });

    await screen.findByText("Faithful");
    fireEvent.click(
      screen.getAllByRole("button", { name: t("resourcePacks.download") })[0],
    );

    expect(
      await screen.findByText(t("resourcePacks.error.storageUnavailable")),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(t("resourcePacks.error.downloadFailed")),
    ).not.toBeInTheDocument();
  });

  it("deletes a resource pack after typed confirmation", async () => {
    signedIn();

    renderApp({ path: "/resource-packs" });

    await screen.findByText("Faithful");

    // Click the first delete button (Faithful).
    const deleteButtons = screen.getAllByRole("button", {
      name: t("resourcePacks.delete"),
    });
    fireEvent.click(deleteButtons[0]);

    // Type the confirm phrase (the display name).
    const input = await screen.findByPlaceholderText("Faithful");
    fireEvent.change(input, { target: { value: "Faithful" } });

    // Confirm.
    fireEvent.click(
      screen.getByRole("button", {
        name: t("resourcePacks.deleteDialog.confirm"),
      }),
    );

    await waitFor(() => {
      expect(
        calls.some(
          (c) => c.method === "DELETE" && c.url === "/api/resource-packs/rp1",
        ),
      ).toBe(true);
    });

    expect(
      await screen.findByText(t("resourcePacks.deleted")),
    ).toBeInTheDocument();
  });

  it("handles 409 resource_pack_in_use on delete", async () => {
    signedIn({ deleteInUse: true });

    renderApp({ path: "/resource-packs" });

    await screen.findByText("Faithful");

    const deleteButtons = screen.getAllByRole("button", {
      name: t("resourcePacks.delete"),
    });
    fireEvent.click(deleteButtons[0]);

    const input = await screen.findByPlaceholderText("Faithful");
    fireEvent.change(input, { target: { value: "Faithful" } });

    fireEvent.click(
      screen.getByRole("button", {
        name: t("resourcePacks.deleteDialog.confirm"),
      }),
    );

    expect(
      await screen.findByText(t("resourcePacks.error.inUse")),
    ).toBeInTheDocument();
  });
});
