// Open an original: one presigned link per click (RC1-762), the bytes fetched over CORS and checked against the
// SHA-256 the case names before anything displays them. The URL is used once and dropped.
import { request } from "../api/http";
import { sourceCache, type SourceCache } from "./cache";

export interface MintedLink {
  url: string;
  expires_at: string;
  sha256: string;
  media_type: string;
  size_bytes: number;
}

export type OriginalProblem = "LINK_EXPIRED" | "FETCH_FAILED" | "HASH_MISMATCH";

export class OriginalError extends Error {
  readonly problem: OriginalProblem;
  constructor(problem: OriginalProblem, message: string) {
    super(message);
    this.problem = problem;
  }
}

export async function sha256Hex(bytes: ArrayBuffer): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("");
}

/** Bytes of one original. Rate limits (429) surface as ApiError with retryAfter; nothing is retried here. */
export async function openOriginal(caseId: string, sha256: string, cache: SourceCache = sourceCache,
                                   signal?: AbortSignal): Promise<ArrayBuffer> {
  const held = cache.get(sha256);
  if (held) return held;
  const { data: link } = await request<MintedLink>("POST",
    `/api/cases/${encodeURIComponent(caseId)}/originals/${encodeURIComponent(sha256)}/link`, undefined, { signal });
  let res: Response;
  try {
    res = await fetch(link.url, { mode: "cors", credentials: "omit", referrerPolicy: "no-referrer", cache: "no-store",
                                  signal });
  } catch (e) {
    if ((e as Error).name === "AbortError") throw e;
    throw new OriginalError("FETCH_FAILED", "The original could not be downloaded.");
  }
  if (res.status === 403 && Date.now() >= Date.parse(link.expires_at) - 5_000) {
    throw new OriginalError("LINK_EXPIRED", "The link expired before the download finished. Open it again.");
  }
  if (!res.ok) throw new OriginalError("FETCH_FAILED", `The store refused the download (${res.status}). Open it again.`);
  const bytes = await res.arrayBuffer();
  if ((await sha256Hex(bytes)) !== sha256) {
    throw new OriginalError("HASH_MISMATCH", "The downloaded bytes do not match this original. Not shown.");
  }
  cache.put(sha256, bytes);
  return bytes;
}
