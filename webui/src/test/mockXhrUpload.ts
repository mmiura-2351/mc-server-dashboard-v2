/**
 * Mock `XMLHttpRequest` that routes uploads through an existing `fetch` mock.
 *
 * `postFormWithProgress` is built on XHR, so a page test that dispatches its
 * API by URL + method through a `fetch` mock would never see the upload. This
 * double forwards the XHR request to that same `fetch` mock and copies the
 * resolved `Response` back onto the XHR fields the client reads (status,
 * responseText, content-type), so the existing dispatch table covers uploads
 * too.
 */

type FetchLike = (
  input: RequestInfo | URL,
  init?: RequestInit,
) => Promise<Response>;

class MockUploadXHR {
  upload = { onprogress: null as ((e: ProgressEvent) => void) | null };
  onload: (() => void) | null = null;
  onerror: (() => void) | null = null;
  withCredentials = false;
  status = 0;
  responseText = "";
  private method = "";
  private url = "";
  private contentType = "application/json";
  private headers: Record<string, string> = {};

  constructor(private readonly fetchMock: FetchLike) {}

  open(method: string, url: string): void {
    this.method = method;
    this.url = url;
  }

  setRequestHeader(name: string, value: string): void {
    this.headers[name.toLowerCase()] = value;
  }

  getResponseHeader(name: string): string | null {
    return name.toLowerCase() === "content-type" ? this.contentType : null;
  }

  send(body: FormData): void {
    void this.dispatch(body);
  }

  private async dispatch(body: FormData): Promise<void> {
    try {
      const response = await this.fetchMock(this.url, {
        method: this.method,
        body,
        headers: this.headers,
      });
      this.status = response.status;
      this.contentType =
        response.headers.get("content-type") ?? "application/json";
      this.responseText = await response.text();
      this.upload.onprogress?.({
        lengthComputable: true,
        loaded: 1,
        total: 1,
      } as ProgressEvent);
      this.onload?.();
    } catch {
      this.onerror?.();
    }
  }
}

let last: MockUploadXHR | null = null;

/** Report progress on the upload sent last, as the browser does. */
export function reportUploadProgress(loaded: number, total: number): void {
  last?.upload.onprogress?.({
    lengthComputable: true,
    loaded,
    total,
  } as ProgressEvent);
}

/** Install the upload XHR double over the global; returns a restore function. */
export function installMockXhrUpload(fetchMock: FetchLike): () => void {
  const original = globalThis.XMLHttpRequest;
  // biome-ignore lint/suspicious/noExplicitAny: test double over the DOM global.
  (globalThis as any).XMLHttpRequest = class extends MockUploadXHR {
    constructor() {
      super(fetchMock);
      last = this;
    }
  };
  return () => {
    globalThis.XMLHttpRequest = original;
  };
}
