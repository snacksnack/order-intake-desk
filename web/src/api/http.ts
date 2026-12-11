// One way to call the API: same origin, cookies, JSON. The browser adds the Origin header the server checks on
// writes. A 401 means the session is gone: listeners clear anything held for it (the source cache).

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly body: Record<string, unknown>;
  readonly retryAfter: number | null;

  constructor(status: number, code: string, message: string, body: Record<string, unknown>, retryAfter: number | null) {
    super(message);
    this.status = status;
    this.code = code;
    this.body = body;
    this.retryAfter = retryAfter;
  }
}

type AuthListener = () => void;
const authListeners = new Set<AuthListener>();

export function onAuthLost(listener: AuthListener): () => void {
  authListeners.add(listener);
  return () => authListeners.delete(listener);
}

export function authLost(): void {
  for (const l of authListeners) l();
}

/** Server time minus client time, in ms, from the last response's Date header (freshness countdowns). */
let clockOffset = 0;
export function serverNow(): number {
  return Date.now() + clockOffset;
}

export interface Result<T> {
  status: number;
  data: T;
}

export async function request<T>(method: string, path: string, body?: unknown,
                                 init: { signal?: AbortSignal } = {}): Promise<Result<T>> {
  const res = await fetch(path, {
    method,
    credentials: "same-origin",
    headers: body === undefined ? { Accept: "application/json" }
      : { Accept: "application/json", "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
    signal: init.signal,
  });
  const date = res.headers.get("Date");
  if (date) {
    const t = Date.parse(date);
    if (!Number.isNaN(t)) clockOffset = t - Date.now();
  }
  let parsed: unknown = null;
  const text = await res.text();
  if (text) {
    try {
      parsed = JSON.parse(text);
    } catch {
      parsed = null;
    }
  }
  if (!res.ok) {
    if (res.status === 401) authLost();
    const obj = (parsed && typeof parsed === "object" ? parsed : {}) as Record<string, unknown>;
    const err = (obj.error && typeof obj.error === "object" ? obj.error : obj) as Record<string, unknown>;
    const retry = res.headers.get("Retry-After");
    throw new ApiError(res.status, typeof err.code === "string" ? err.code : `HTTP_${res.status}`,
                       typeof err.message === "string" ? err.message : `Request failed (${res.status}).`,
                       { ...obj, ...err }, retry && /^\d+$/.test(retry) ? Number(retry) : null);
  }
  return { status: res.status, data: parsed as T };
}
