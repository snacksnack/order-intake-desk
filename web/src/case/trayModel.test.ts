// RC1-769: the tray holds back what the server would refuse on an edited line, and offers nothing it would refuse.
import { describe, expect, it } from "vitest";
import { fx } from "../test/fixtures";
import { type TrayItem, acceptanceFor, problem, toRequest } from "./trayModel";

const note = [{ note: "Buyer, by phone" }];
const item = (patch: Partial<TrayItem>): TrayItem => ({
  id: "t1", kind: "set_field", line: 2, field: "quantity", value: "3", basis: "instruction",
  reason: "A second reviewer's reading.", evidence: note, ...patch,
});

describe("tray items on edited lines", () => {
  it("holds back a correction to a line the revision on screen removed, naming the removal", () => {
    const stranded = item({});
    expect(problem(stranded)).toBeNull();                       // without the view: nothing known
    expect(problem(stranded, fx.caseBlocked())).toBeNull();      // revision 1: line 2 is still there
    expect(problem(stranded, fx.caseLineEdits()))
      .toBe("Line 2 was removed in revision 2 (instruction, by dev:local). Remove this correction.");
    // The same removal the server names when it refuses the item (422 LINE_REMOVED, a real answer).
    const refused = fx.errorLineRemoved();
    expect([refused.status, refused.body.error.code]).toEqual([422, "LINE_REMOVED"]);
    expect(refused.body.error.detail.removed).toEqual({ revision: 2, basis: "instruction", actor: "dev:local" });
  });

  it("refuses a transcription on a line added by instruction, and allows an instruction", () => {
    const view = fx.caseLineEdits();
    expect(problem(item({ line: 3, basis: "transcription", evidence: [{ segment: "a1.p1.l6.c3", quote: "3" }] }), view))
      .toMatch(/^Line 3 was added by instruction: the document never stated it/);
    expect(problem(item({ line: 3 }), view)).toBeNull();
  });

  it("offers no price acceptance on an instruction-added line or a removed one", () => {
    const view = fx.caseLineEdits();
    // Flag every price on the order as a mismatch: only the extracted line may be offered an acceptance.
    for (const line of [1, 2, 3]) {
      view.validation!.checks.push({ rule: "line.price", outcome: "fail", severity: "blocking", code: "PRICE_MISMATCH",
        message: "", line, field: null, sku: null, lines: [], observed: null, expected: null, evidence: [],
        detail: {}, blocked_by: null, index: null });
    }
    expect(acceptanceFor(view, 1)).toMatchObject({ sku: "PAP-1001", price: "54.00" });
    expect(acceptanceFor(view, 3)).toBeNull();
    expect(acceptanceFor(view, 2)).toBeNull();
  });
});

// RC1-805: "no requested date" (ADR 0036) is a set_field with a null value. The screen never puts a date in it.
describe("the no-requested-date decision", () => {
  const none = (patch: Partial<TrayItem>) => item({ line: null, field: "requested_date", value: null, ...patch });
  const quote = [{ artifact: "a", segment: "a1.p1.l9", quote: "Please deliver by end of next week" }];

  it("sends value null on the header field", () => {
    expect(toRequest(none({ basis: "transcription", evidence: quote }))).toEqual({
      kind: "set_field", basis: "transcription", field: "requested_date", value: null,
      reason: "A second reviewer's reading.", evidence: quote });
  });

  it("needs a quote as a transcription, but no value inside it", () => {
    expect(problem(none({ basis: "transcription", evidence: note })))
      .toBe("A transcription needs a quote from this case's own original.");
    expect(problem(none({ basis: "transcription", evidence: quote }))).toBeNull();
    expect(problem(none({ basis: "instruction" }))).toBeNull();
    expect(problem(none({ basis: "instruction", evidence: [] }))).toBe("Add evidence: a quote or a note.");
    expect(problem(none({ reason: "" }))).toBe("Give a reason.");
  });

  it("is refused on any other field", () => {
    expect(problem(item({ value: null }))).toBe("Only the requested date can be recorded as not requested.");
  });
});
