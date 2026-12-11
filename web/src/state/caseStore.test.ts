// The three resources stay revision-consistent: answers delivered out of order, after navigation or after a write
// are dropped, and approval is disabled during refresh or on any mismatch.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ApprovalPreview, CaseView, EvidenceResponse } from "../api/types";
import { deferred, fx } from "../test/fixtures";
import { CaseStore, type Fetchers, approvable, inconsistency } from "./caseStore";

const CAPS = ["case.read", "case.approve", "case.correct", "case.revalidate"];

function scripted() {
  type Pending = ReturnType<typeof deferred<{ data: unknown }>>;
  const calls: Record<"case" | "evidence" | "approval" | "sources" | "reference", Pending[]> = {
    case: [], evidence: [], approval: [], sources: [], reference: [],
  };
  const evidenceRevisions: number[] = [];
  const fetchers: Fetchers = {
    case: () => { const d = deferred<{ data: unknown }>(); calls.case.push(d); return d.promise as never; },
    evidence: (_id, revision) => {
      evidenceRevisions.push(revision);
      const d = deferred<{ data: unknown }>(); calls.evidence.push(d); return d.promise as never;
    },
    approval: () => { const d = deferred<{ data: unknown }>(); calls.approval.push(d); return d.promise as never; },
    sources: () => { const d = deferred<{ data: unknown }>(); calls.sources.push(d); return d.promise as never; },
    reference: () => { const d = deferred<{ data: unknown }>(); calls.reference.push(d); return d.promise as never; },
  };
  return { fetchers, calls, evidenceRevisions };
}

async function flush() {
  for (let i = 0; i < 5; i++) await Promise.resolve();
}

async function answer(calls: ReturnType<typeof scripted>["calls"], n: number,
                      view: CaseView, evidence: EvidenceResponse | null, approval: ApprovalPreview) {
  // The case answer of load n, then the newest call of each follow-up read (a dropped case answer starts none).
  const before = calls.evidence.length;
  calls.case[n]!.resolve({ data: { case: view } });
  await flush();
  if (calls.evidence.length === before) return;
  if (evidence) calls.evidence.at(-1)!.resolve({ data: evidence });
  calls.approval.at(-1)!.resolve({ data: approval });
  calls.sources.at(-1)!.resolve({ data: fx.sources() });
  calls.reference.at(-1)?.resolve({ data: fx.reference() });
  await flush();
}

describe("CaseStore", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it("asks for the evidence of the revision the case view shows, by number", async () => {
    const s = scripted();
    const store = new CaseStore(s.fetchers, "c1");
    void store.load();
    await answer(s.calls, 0, fx.caseReady(), fx.evidenceReady(), fx.approvalReady());
    expect(s.evidenceRevisions).toEqual([2]);
    expect(inconsistency(store.snapshot)).toBeNull();
    expect(approvable(store.snapshot, CAPS)).toEqual({ enabled: true, why: null });
  });

  it("drops an older load's answers that arrive after a newer load's", async () => {
    const s = scripted();
    const store = new CaseStore(s.fetchers, "c1");
    void store.load();                           // load 0: will answer with the old, blocked revision 1
    s.calls.case[0]!.resolve({ data: { case: fx.caseBlocked() } });
    await flush();
    void store.load();                           // load 1 starts before load 0's other answers arrive
    await answer(s.calls, 1, fx.caseReady(), fx.evidenceReady(), fx.approvalReady());
    // Load 0's late answers: revision 1 evidence and a blocked preview.
    s.calls.evidence[0]!.resolve({ data: fx.evidenceR1() });
    s.calls.approval[0]!.resolve({ data: fx.approvalBlocked() });
    s.calls.sources[0]!.resolve({ data: fx.sources() });
    s.calls.reference[0]?.resolve({ data: fx.reference() });
    await flush();
    expect(store.snapshot.view?.revision?.number).toBe(2);
    expect(store.snapshot.evidence?.revision).toBe(2);
    expect(store.snapshot.approval?.readiness.ready).toBe(true);
  });

  it("drops a case answer that arrives after the load it belongs to was superseded", async () => {
    const s = scripted();
    const store = new CaseStore(s.fetchers, "c1");
    void store.load();
    void store.load();
    await answer(s.calls, 1, fx.caseReady(), fx.evidenceReady(), fx.approvalReady());
    s.calls.case[0]!.resolve({ data: { case: fx.caseBlocked() } });   // very late
    await flush();
    expect(store.snapshot.view?.revision?.number).toBe(2);
    expect(s.calls.evidence).toHaveLength(1);    // the late answer started nothing
  });

  it("drops everything in flight when a write begins, and stays non-approvable until reloaded", async () => {
    const s = scripted();
    const store = new CaseStore(s.fetchers, "c1");
    void store.load();
    await answer(s.calls, 0, fx.caseReady(), fx.evidenceReady(), fx.approvalReady());
    void store.load();
    store.beginWrite();
    expect(approvable(store.snapshot, CAPS).enabled).toBe(false);
    await answer(s.calls, 1, fx.caseReady(), fx.evidenceReady(), fx.approvalReady());
    expect(store.snapshot.refreshing).toBe(true);
    expect(approvable(store.snapshot, CAPS).why).toBe("Refreshing.");
  });

  it("drops answers after navigation (dispose)", async () => {
    const s = scripted();
    const store = new CaseStore(s.fetchers, "c1");
    const seen = vi.fn();
    store.subscribe(seen);
    void store.load();
    store.dispose();
    await answer(s.calls, 0, fx.caseReady(), fx.evidenceReady(), fx.approvalReady());
    expect(store.snapshot.view).toBeNull();
  });

  it("disables approval when the preview names another revision or report, and reads again", async () => {
    const s = scripted();
    const store = new CaseStore(s.fetchers, "c1");
    void store.load();
    // The case view is at report 2 (before revalidation), the preview already at report 3.
    await answer(s.calls, 0, fx.caseCleared(), fx.evidenceR2(), fx.approvalReady());
    expect(inconsistency(store.snapshot)).toBe("the approval preview is for another validation report");
    expect(approvable(store.snapshot, CAPS).enabled).toBe(false);
    expect(store.snapshot.refreshing).toBe(true);
    vi.advanceTimersByTime(1000);
    expect(s.calls.case).toHaveLength(2);        // a mismatch schedules another read

    const otherRevision = fx.approvalReady();
    otherRevision.revision!.number = 1;
    expect(inconsistency({ view: fx.caseReady(), evidence: fx.evidenceReady(), approval: otherRevision }))
      .toBe("the approval preview is for another revision");
    expect(inconsistency({ view: fx.caseReady(), evidence: fx.evidenceR1(), approval: fx.approvalReady() }))
      .toBe("evidence is for another revision");
    expect(inconsistency({ view: fx.caseReady(), evidence: fx.evidenceR2(), approval: fx.approvalReady() }))
      .toBe("evidence is for another validation report");
  });

  it("polls while a validation is pending and stops when it is done", async () => {
    const s = scripted();
    const store = new CaseStore(s.fetchers, "c1");
    void store.load();
    await answer(s.calls, 0, fx.casePending(), fx.evidenceR2(), fx.approvalPending());
    expect(approvable(store.snapshot, CAPS).enabled).toBe(false);
    vi.advanceTimersByTime(1000);
    expect(s.calls.case).toHaveLength(2);
    await answer(s.calls, 1, fx.caseReady(), fx.evidenceReady(), fx.approvalReady());
    vi.advanceTimersByTime(10_000);
    expect(s.calls.case).toHaveLength(2);
    expect(approvable(store.snapshot, CAPS).enabled).toBe(true);
  });

  it("never enables approval without the capability", async () => {
    const s = scripted();
    const store = new CaseStore(s.fetchers, "c1");
    void store.load();
    await answer(s.calls, 0, fx.caseReady(), fx.evidenceReady(), fx.approvalReady());
    expect(approvable(store.snapshot, ["case.read", "case.correct"])).toEqual(
      { enabled: false, why: "Your role cannot approve." });
  });
});
