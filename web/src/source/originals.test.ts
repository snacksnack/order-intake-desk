// Originals: bytes are shown only when their SHA-256 matches; the cache is bounded and cleared on auth loss.
import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError, authLost, onAuthLost } from "../api/http";
import { json } from "../test/fixtures";
import { SourceCache } from "./cache";
import { OriginalError, openOriginal, sha256Hex } from "./originals";

const bytes = (s: string) => new TextEncoder().encode(s).buffer as ArrayBuffer;
const LINK = (sha: string, expiresIn = 300_000) => ({
  url: "http://bucket.test/o?X-Amz-Signature=abc", expires_at: new Date(Date.now() + expiresIn).toISOString(),
  sha256: sha, media_type: "application/pdf", size_bytes: 5,
});

afterEach(() => vi.unstubAllGlobals());

describe("SourceCache", () => {
  it("evicts the least recently used original to stay under its byte budget", () => {
    const c = new SourceCache(10);
    c.put("a", new ArrayBuffer(4));
    c.put("b", new ArrayBuffer(4));
    c.get("a");                                  // a is now the most recent
    c.put("c", new ArrayBuffer(4));
    expect(c.get("b")).toBeUndefined();
    expect(c.get("a")).toBeDefined();
    expect(c.bytesHeld).toBe(8);
  });

  it("keeps nothing larger than the whole budget", () => {
    const c = new SourceCache(10);
    c.put("big", new ArrayBuffer(11));
    expect(c.size).toBe(0);
  });

  it("is cleared by whoever listens for a lost session", () => {
    const c = new SourceCache(10);
    c.put("a", new ArrayBuffer(4));
    const off = onAuthLost(() => c.clear());
    authLost();
    off();
    expect(c.size).toBe(0);
    expect(c.bytesHeld).toBe(0);
  });
});

describe("openOriginal", () => {
  it("returns verified bytes, keeps them, and fetches without credentials or referrer", async () => {
    const body = bytes("%PDF-");
    const sha = await sha256Hex(body);
    const fetch = vi.fn()
      .mockResolvedValueOnce(json(201, LINK(sha)))
      .mockResolvedValueOnce(new Response(body, { status: 200 }));
    vi.stubGlobal("fetch", fetch);
    const cache = new SourceCache();
    expect(new Uint8Array(await openOriginal("c1", sha, cache))).toEqual(new Uint8Array(body));
    const init = fetch.mock.calls[1]![1];
    expect(init).toMatchObject({ mode: "cors", credentials: "omit", referrerPolicy: "no-referrer" });
    await openOriginal("c1", sha, cache);       // held: no second link
    expect(fetch).toHaveBeenCalledTimes(2);
  });

  it("refuses bytes whose hash does not match and keeps none", async () => {
    const sha = await sha256Hex(bytes("%PDF-"));
    vi.stubGlobal("fetch", vi.fn()
      .mockResolvedValueOnce(json(201, LINK(sha)))
      .mockResolvedValueOnce(new Response(bytes("other"), { status: 200 })));
    const cache = new SourceCache();
    await expect(openOriginal("c1", sha, cache)).rejects.toMatchObject({ problem: "HASH_MISMATCH" });
    expect(cache.size).toBe(0);
  });

  it("reports an expired link and a rate limit with its Retry-After", async () => {
    const sha = await sha256Hex(bytes("x"));
    vi.stubGlobal("fetch", vi.fn()
      .mockResolvedValueOnce(json(201, LINK(sha, 1000)))
      .mockResolvedValueOnce(new Response("", { status: 403 })));
    await expect(openOriginal("c1", sha, new SourceCache())).rejects.toBeInstanceOf(OriginalError);

    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(
      json(429, { error: { code: "RATE_LIMITED", message: "slow down" } }, { "Retry-After": "17" })));
    const err = await openOriginal("c1", sha, new SourceCache()).catch((e) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).retryAfter).toBe(17);
  });
});
