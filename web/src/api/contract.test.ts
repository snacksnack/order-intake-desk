// The TypeScript contracts against real, normalized server answers (scripts/gen_web_fixtures.py). Each assignment is
// checked by `tsc` (npm run typecheck includes this file); the runtime checks pin the facts the screen relies on.
import { describe, expect, it } from "vitest";
import type {
  ApiError, ApprovalPreview, ApproveResult, CaseResponse, EvidenceResponse, Me, MintedLinkResponse, ReferenceDisplay,
  RevisionCreated, SourcesResponse, StaleRevisionError,
} from "./types";
import approvalApproved from "../../test-fixtures/approval_approved.json";
import approvalBlocked from "../../test-fixtures/approval_blocked.json";
import approvalLineEdits from "../../test-fixtures/approval_line_edits.json";
import approvalPending from "../../test-fixtures/approval_pending.json";
import approvalReady from "../../test-fixtures/approval_ready.json";
import approve201 from "../../test-fixtures/approve_201.json";
import approveReplay from "../../test-fixtures/approve_replay_200.json";
import caseApproved from "../../test-fixtures/case_approved.json";
import caseBlocked from "../../test-fixtures/case_blocked.json";
import caseCleared from "../../test-fixtures/case_cleared.json";
import casePending from "../../test-fixtures/case_pending.json";
import caseLineEdits from "../../test-fixtures/case_line_edits.json";
import caseRevalidating from "../../test-fixtures/case_revalidating.json";
import errorLineEditsDisabled from "../../test-fixtures/error_line_edits_disabled.json";
import errorLineRemoved from "../../test-fixtures/error_line_removed.json";
import errorStaleLineRemoved from "../../test-fixtures/error_stale_line_removed.json";
import errorStale from "../../test-fixtures/error_stale_revision.json";
import evidenceLineEdits from "../../test-fixtures/evidence_line_edits.json";
import evidenceR1 from "../../test-fixtures/evidence_r1.json";
import evidenceR2 from "../../test-fixtures/evidence_r2.json";
import link from "../../test-fixtures/link.json";
import me from "../../test-fixtures/me.json";
import reference from "../../test-fixtures/reference_v1.json";
import revision201 from "../../test-fixtures/revision_201.json";
import revisionLineEdits from "../../test-fixtures/revision_line_edits_201.json";
import sources from "../../test-fixtures/sources.json";

const cases: CaseResponse[] = [caseBlocked.body, casePending.body, caseCleared.body, caseRevalidating.body,
                               caseApproved.body];
const previews: ApprovalPreview[] = [approvalBlocked.body, approvalPending.body, approvalReady.body,
                                     approvalApproved.body];
const approvals: ApproveResult[] = [approve201.body, approveReplay.body];
const evidences: EvidenceResponse[] = [evidenceR1.body, evidenceR2.body];
const sourceList: SourcesResponse = sources.body;
const ref: ReferenceDisplay = reference.body;
const who: Me = me.body;
const minted: MintedLinkResponse = link.body;
const stale: StaleRevisionError = errorStale.body.error;
const lineEditCase: CaseResponse = caseLineEdits.body;
const created: RevisionCreated[] = [revision201.body, revisionLineEdits.body];
const disabled: ApiError = errorLineEditsDisabled.body;
const staleLine: StaleRevisionError = errorStaleLineRemoved.body.error;
const lineEditEvidence: EvidenceResponse = evidenceLineEdits.body;
const lineEditPreview: ApprovalPreview = approvalLineEdits.body;
const lineRemoved: ApiError = errorLineRemoved.body;

describe("contract fixtures", () => {
  it("carry line edits (RC1-763) without changing anything else", () => {
    expect(created.map((c) => c.revision.added_lines)).toEqual([[], [{ position: 1, line: 3 }]]);
    expect(lineEditCase.case.revision?.line_edits.map((e) => [e.op, e.line, e.basis]))
      .toEqual([["add", 3, "instruction"], ["remove", 2, "instruction"]]);
    expect(caseBlocked.body.case.revision?.line_edits).toEqual([]);
    expect(disabled.error.code).toBe("LINE_EDITS_DISABLED");
    expect(staleLine.diff?.map((d) => [d.path, d.field])).toEqual([["lines.2", "line"], ["lines.3", "line"]]);
  });

  it("give the line-edit case's other reads and the refusal of a correction to a removed line (RC1-769)", () => {
    expect(lineEditEvidence.revision).toBe(2);
    expect(lineEditPreview.payload?.lines.map((l) => [l.line_ref, l.sku])).toEqual([["L1", "PAP-1001"], ["L3", "PAP-1002"]]);
    expect([errorLineRemoved.status, lineRemoved.error.code, lineRemoved.error.item]).toEqual([422, "LINE_REMOVED", 0]);
  });

  it("cover the scripted case end to end", () => {
    expect(cases.map((c) => [c.case.status, c.case.revision?.number, c.case.validation?.report_id ?? null,
                             c.case.revalidating]))
      .toEqual([["draft_ready", 1, 1, false], ["draft_ready", 2, null, true], ["draft_ready", 2, 2, false],
                ["draft_ready", 2, 2, true], ["approved", 2, 3, false]]);
    expect(caseBlocked.body.case.blockers.map((b) => b.code)).toEqual(["INVALID_QUANTITY"]);
    expect(caseCleared.body.case.blockers).toEqual([]);
    expect(previews.map((p) => p.readiness.ready)).toEqual([false, false, true, false]);
    expect(approvals.map((a) => [a.outcome, a.replayed, a.intent.id])).toEqual(
      [["approved", false, approve201.body.intent.id], ["approved", true, approve201.body.intent.id]]);
  });

  it("carry each revision's own draft and evidence for that revision", () => {
    expect(evidences.map((e) => e.revision)).toEqual([1, 2]);
    expect(caseBlocked.body.case.revision?.draft.lines[1]?.quantity.status).toBe("missing");
    expect(evidenceR2.body.references.some((r) => r.path.startsWith("corrections[0]"))).toBe(true);
  });

  it("list the case's own original for transcription and hold no prices in reference data", () => {
    expect(sourceList.sources.map((s) => [s.own, s.transcription_allowed])).toEqual([[true, true]]);
    expect(JSON.stringify(ref)).not.toMatch(/list_price|"price"/);
    expect(who.capabilities).toContain("case.correct");
    expect(minted.lifetime_seconds).toBe(120);
    expect(stale.current_revision.number).toBe(2);
  });
});
