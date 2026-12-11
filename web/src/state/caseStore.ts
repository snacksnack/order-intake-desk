// One case's screen state, kept revision-consistent (RC1-760, ADR 0026).
//
// Three resources are read together: the case view, the evidence of the revision that view shows (asked for by
// number, never "current"), and the approval preview. Every load carries a generation number; navigating, writing,
// or starting a newer load bumps it, and an answer from an older generation is dropped. The screen is `consistent`
// only when all three name the same revision and the preview's report is the case view's report. Approval is
// enabled only when consistent, not refreshing, and the server says ready; the server still re-checks everything.
import { ApiError } from "../api/http";
import type {
  ApprovalPreview, CaseView, EvidenceResponse, ReferenceDisplay, SourcesResponse,
} from "../api/types";

export interface Fetchers {
  case(id: string, signal?: AbortSignal): Promise<{ data: { case: CaseView } }>;
  evidence(id: string, revision: number, signal?: AbortSignal): Promise<{ data: EvidenceResponse }>;
  approval(id: string, signal?: AbortSignal): Promise<{ data: ApprovalPreview }>;
  sources(id: string, signal?: AbortSignal): Promise<{ data: SourcesResponse }>;
  reference(version: string, signal?: AbortSignal): Promise<{ data: ReferenceDisplay }>;
}

export interface CaseState {
  caseId: string;
  view: CaseView | null;
  evidence: EvidenceResponse | null;
  approval: ApprovalPreview | null;
  sources: SourcesResponse | null;
  reference: ReferenceDisplay | null;
  refreshing: boolean;
  error: string | null;
  notFound: boolean;
}

export const POLL_MS = [1000, 1500, 2500, 4000];

/** Why the screen's three resources do not describe one revision and one report, or null when they do. */
export function inconsistency(s: Pick<CaseState, "view" | "evidence" | "approval">): string | null {
  const { view, evidence, approval } = s;
  if (!view || !approval) return "loading";
  const revision = view.revision?.number ?? null;
  if (revision === null) return "no revision yet";
  if (!evidence || evidence.revision !== revision) return "evidence is for another revision";
  if ((approval.revision?.number ?? null) !== revision) return "the approval preview is for another revision";
  const report = view.validation?.report_id ?? null;
  if ((approval.report?.id ?? null) !== report) return "the approval preview is for another validation report";
  if (evidence.references.some((r) => r.section === "validation" && r.report_id !== report)) {
    return "evidence is for another validation report";
  }
  return null;
}

export function pending(view: CaseView | null): boolean {
  if (!view?.revision) return false;
  return view.revalidating || view.approval.revalidating || view.validation === null
    || view.validation.revision !== view.revision.number;
}

export class CaseStore {
  private state: CaseState;
  private generation = 0;
  private controller: AbortController | null = null;
  private timer: ReturnType<typeof setTimeout> | null = null;
  private polls = 0;
  private readonly listeners = new Set<() => void>();
  private referenceVersion: string | null = null;
  private disposed = false;

  constructor(private readonly fetchers: Fetchers, caseId: string) {
    this.state = { caseId, view: null, evidence: null, approval: null, sources: null, reference: null,
                   refreshing: false, error: null, notFound: false };
  }

  get snapshot(): CaseState {
    return this.state;
  }

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };

  getSnapshot = (): CaseState => this.state;

  private set(patch: Partial<CaseState>): void {
    this.state = { ...this.state, ...patch };
    for (const l of this.listeners) l();
  }

  /** Invalidate everything in flight (navigation, a write, sign-out). */
  invalidate(): number {
    this.generation += 1;
    this.controller?.abort();
    this.controller = null;
    if (this.timer) clearTimeout(this.timer);
    this.timer = null;
    return this.generation;
  }

  dispose(): void {
    this.disposed = true;
    this.invalidate();
    this.listeners.clear();
  }

  /** Before a write: drop in-flight answers and mark the screen as refreshing (approval disabled). */
  beginWrite(): void {
    this.invalidate();
    this.set({ refreshing: true });
  }

  async load(): Promise<void> {
    if (this.disposed) return;
    const gen = this.invalidate();
    const controller = new AbortController();
    this.controller = controller;
    const { signal } = controller;
    const id = this.state.caseId;
    this.set({ refreshing: true });
    try {
      const { data } = await this.fetchers.case(id, signal);
      if (gen !== this.generation) return;
      const view = data.case;
      const revision = view.revision?.number ?? null;
      const version = view.revision?.rule_versions.reference ?? null;
      const [evidence, approval, sources, reference] = await Promise.all([
        revision === null ? Promise.resolve(null) : this.fetchers.evidence(id, revision, signal).then((r) => r.data),
        this.fetchers.approval(id, signal).then((r) => r.data),
        this.fetchers.sources(id, signal).then((r) => r.data),
        version === null || version === this.referenceVersion ? Promise.resolve(this.state.reference)
          : this.fetchers.reference(version, signal).then((r) => r.data),
      ]);
      if (gen !== this.generation) return;
      this.referenceVersion = version;
      const next = { view, evidence, approval, sources, reference };
      const mismatch = inconsistency(next);
      // A mismatch means the case moved between reads (a validation finished, a write landed): read again.
      const again = mismatch !== null && mismatch !== "no revision yet";
      this.set({ ...next, refreshing: again, error: null, notFound: false });
      if (again || pending(view)) this.schedule(gen);
      else this.polls = 0;
    } catch (e) {
      if (gen !== this.generation || (e as Error).name === "AbortError") return;
      if (e instanceof ApiError && e.status === 404) {
        this.set({ refreshing: false, notFound: true, error: null });
        return;
      }
      this.set({ refreshing: false, error: e instanceof ApiError ? e.message : "The case could not be loaded." });
    }
  }

  private schedule(gen: number): void {
    const delay = POLL_MS[Math.min(this.polls, POLL_MS.length - 1)] ?? 4000;
    this.polls += 1;
    this.timer = setTimeout(() => {
      if (gen === this.generation) void this.load();
    }, delay);
  }
}

export function approvable(s: CaseState, capabilities: readonly string[]): { enabled: boolean; why: string | null } {
  if (!capabilities.includes("case.approve")) return { enabled: false, why: "Your role cannot approve." };
  if (s.refreshing) return { enabled: false, why: "Refreshing." };
  const mismatch = inconsistency(s);
  if (mismatch) return { enabled: false, why: `Not approvable while ${mismatch}.` };
  if (pending(s.view)) return { enabled: false, why: "Revalidating: approval waits for the checks to finish." };
  const a = s.approval;
  if (!a?.readiness.ready) return { enabled: false, why: a?.readiness.refusals[0]?.message ?? "Not ready." };
  if (!a.payload_sha256 || !a.report) return { enabled: false, why: "No payload to approve." };
  return { enabled: true, why: null };
}
