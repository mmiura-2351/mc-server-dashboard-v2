import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { hardLogout } from "../auth/session.ts";
import {
  _resetForTesting,
  startUpload,
  type Upload,
  useUploadProgress,
} from "./useUploadProgress.ts";

describe("useUploadProgress", () => {
  beforeEach(() => {
    _resetForTesting();
    vi.useFakeTimers();
    vi.setSystemTime(0);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  function start(name: string, total: number): Upload {
    let upload!: Upload;
    act(() => {
      upload = startUpload(name, total);
    });
    return upload;
  }

  it("starts with no upload", () => {
    const { result } = renderHook(() => useUploadProgress());

    expect(result.current).toEqual([]);
  });

  it("lists an upload with its total once started", () => {
    const { result } = renderHook(() => useUploadProgress());

    start("a.zip", 2000);

    expect(result.current).toMatchObject([
      { name: "a.zip", loaded: 0, total: 2000, percent: 0 },
    ]);
  });

  it("tracks loaded bytes and computes the percentage", () => {
    const { result } = renderHook(() => useUploadProgress());

    const upload = start("a.zip", 2000);
    act(() => upload.onProgress(500, 2000));

    expect(result.current).toMatchObject([{ loaded: 500, percent: 25 }]);
  });

  it("clamps the percentage to 100 when loaded exceeds total", () => {
    const { result } = renderHook(() => useUploadProgress());

    const upload = start("a.zip", 2000);
    act(() => upload.onProgress(2001, 2000));

    expect(result.current).toMatchObject([{ percent: 100 }]);
  });

  it("reports zero percent while the total is unknown", () => {
    const { result } = renderHook(() => useUploadProgress());

    const upload = start("a.zip", 0);
    act(() => upload.onProgress(500, 0));

    expect(result.current).toMatchObject([{ percent: 0 }]);
  });

  it("measures elapsed time from start", () => {
    const { result } = renderHook(() => useUploadProgress());

    const upload = start("a.zip", 2000);
    act(() => {
      vi.setSystemTime(3000);
      upload.onProgress(1000, 2000);
    });

    expect(result.current).toMatchObject([{ elapsedMs: 3000 }]);
  });

  it("aborts the signal and drops the upload when it is cancelled", () => {
    const { result } = renderHook(() => useUploadProgress());

    const upload = start("a.zip", 2000);
    expect(upload.signal.aborted).toBe(false);
    act(() => result.current[0].cancel?.());

    expect(upload.signal.aborted).toBe(true);
    expect(result.current).toEqual([]);
  });

  it("keeps each of two uploads' bytes and Cancel its own (#5625)", () => {
    const { result } = renderHook(() => useUploadProgress());

    const large = start("large.zip", 2000);
    const small = start("small.zip", 100);
    act(() => large.onProgress(500, 2000));
    act(() => small.onProgress(100, 100));
    expect(result.current).toMatchObject([
      { name: "large.zip", loaded: 500, total: 2000 },
      { name: "small.zip", loaded: 100, total: 100, cancel: undefined },
    ]);

    act(() => small.end());
    expect(result.current).toMatchObject([{ name: "large.zip", loaded: 500 }]);

    act(() => result.current[0].cancel?.());
    expect(large.signal.aborted).toBe(true);
    expect(small.signal.aborted).toBe(false);
  });

  it("cancels every upload when the session ends (#5586, #5625)", () => {
    const { result } = renderHook(() => useUploadProgress());

    const first = start("first.zip", 2000);
    const second = start("second.zip", 2000);
    act(() => hardLogout());

    expect(first.signal.aborted).toBe(true);
    expect(second.signal.aborted).toBe(true);
    expect(result.current).toEqual([]);

    // The next user's bar shows no byte of them.
    start("next.zip", 3);
    act(() => first.onProgress(1500, 2000));
    expect(result.current).toMatchObject([{ name: "next.zip", loaded: 0 }]);
  });
});
