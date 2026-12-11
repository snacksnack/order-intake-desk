// Original bytes held in memory for the session, bounded by a byte budget with least-recently-used eviction.
// Cleared on sign-out and whenever the server says the session is gone. URLs are never kept: only verified bytes.

export const DEFAULT_BUDGET_BYTES = 32 * 1024 * 1024;

export class SourceCache {
  private readonly entries = new Map<string, ArrayBuffer>();   // insertion order = recency
  private used = 0;
  readonly budget: number;

  constructor(budget = DEFAULT_BUDGET_BYTES) {
    this.budget = budget;
  }

  get(sha256: string): ArrayBuffer | undefined {
    const hit = this.entries.get(sha256);
    if (hit !== undefined) {
      this.entries.delete(sha256);
      this.entries.set(sha256, hit);
    }
    return hit;
  }

  /** Keep bytes under the budget. A single original larger than the whole budget is not kept at all. */
  put(sha256: string, bytes: ArrayBuffer): void {
    this.delete(sha256);
    if (bytes.byteLength > this.budget) return;
    this.entries.set(sha256, bytes);
    this.used += bytes.byteLength;
    for (const [key, value] of this.entries) {
      if (this.used <= this.budget) break;
      this.entries.delete(key);
      this.used -= value.byteLength;
    }
  }

  delete(sha256: string): void {
    const old = this.entries.get(sha256);
    if (old !== undefined) {
      this.entries.delete(sha256);
      this.used -= old.byteLength;
    }
  }

  clear(): void {
    this.entries.clear();
    this.used = 0;
  }

  get bytesHeld(): number {
    return this.used;
  }

  get size(): number {
    return this.entries.size;
  }
}

export const sourceCache = new SourceCache();
