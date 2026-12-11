// Contract fixtures for component tests: real server answers (scripts/gen_web_fixtures.py), typed by api/types.ts.
import type {
  ApprovalPreview, CaseView, EvidenceResponse, Me, ReferenceDisplay, SourcesResponse, StaleRevisionError,
} from "../api/types";
import approvalApproved from "../../test-fixtures/approval_approved.json";
import approvalBlocked from "../../test-fixtures/approval_blocked.json";
import approvalPending from "../../test-fixtures/approval_pending.json";
import approvalReady from "../../test-fixtures/approval_ready.json";
import approve201 from "../../test-fixtures/approve_201.json";
import approveReplay from "../../test-fixtures/approve_replay_200.json";
import caseApproved from "../../test-fixtures/case_approved.json";
import caseBlocked from "../../test-fixtures/case_blocked.json";
import caseCleared from "../../test-fixtures/case_cleared.json";
import casePending from "../../test-fixtures/case_pending.json";
import caseReady from "../../test-fixtures/case_ready.json";
import errorFrozen from "../../test-fixtures/error_case_frozen.json";
import errorPayload from "../../test-fixtures/error_payload_changed.json";
import errorReport from "../../test-fixtures/error_report_superseded.json";
import errorStale from "../../test-fixtures/error_stale_revision.json";
import errorPending from "../../test-fixtures/error_validation_pending.json";
import evidenceR1 from "../../test-fixtures/evidence_r1.json";
import evidenceR2 from "../../test-fixtures/evidence_r2.json";
import evidenceReady from "../../test-fixtures/evidence_ready.json";
import me from "../../test-fixtures/me.json";
import reference from "../../test-fixtures/reference_v1.json";
import sources from "../../test-fixtures/sources.json";

const clone = <T>(v: T): T => structuredClone(v);

export const fx = {
  caseBlocked: () => clone(caseBlocked.body.case) as CaseView,
  casePending: () => clone(casePending.body.case) as CaseView,
  caseCleared: () => clone(caseCleared.body.case) as CaseView,
  caseReady: () => clone(caseReady.body.case) as CaseView,
  evidenceReady: () => clone(evidenceReady.body) as EvidenceResponse,
  caseApproved: () => clone(caseApproved.body.case) as CaseView,
  evidenceR1: () => clone(evidenceR1.body) as EvidenceResponse,
  evidenceR2: () => clone(evidenceR2.body) as EvidenceResponse,
  approvalBlocked: () => clone(approvalBlocked.body) as ApprovalPreview,
  approvalPending: () => clone(approvalPending.body) as ApprovalPreview,
  approvalReady: () => clone(approvalReady.body) as ApprovalPreview,
  approvalApproved: () => clone(approvalApproved.body) as ApprovalPreview,
  approve201: () => clone(approve201.body),
  approveReplay: () => clone(approveReplay.body),
  sources: () => clone(sources.body) as SourcesResponse,
  reference: () => clone(reference.body) as ReferenceDisplay,
  me: () => clone(me.body) as Me,
  errorStale: () => clone(errorStale.body.error) as StaleRevisionError,
  errorFrozen: () => clone(errorFrozen.body.error),
  errorPayload: () => clone(errorPayload.body.error),
  errorReport: () => clone(errorReport.body.error),
  errorPending: () => clone(errorPending.body.error),
};

/** A promise the test resolves when it chooses: lets a test deliver answers in any order. */
export function deferred<T>() {
  let resolve!: (v: T) => void;
  let reject!: (e: unknown) => void;
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

/** A fetch Response with a JSON body. */
export function json(status: number, body: unknown, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json", ...headers } });
}
