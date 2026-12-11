// Presentation labels never change the server's statuses: "Missing" only when a blocker names the field.
import { describe, expect, it } from "vitest";
import { fx } from "../test/fixtures";
import { blockersFor, knownCode, present, refsFor, remedies, unresolved } from "./model";

describe("present", () => {
  it("says Missing for a blocked missing field and Not stated otherwise", () => {
    const missing = { status: "missing", value: null, evidence: [], candidates: [], note: null };
    expect(present(missing as never, true)).toMatchObject({ label: "Missing", tone: "block" });
    expect(present(missing as never, false)).toMatchObject({ label: "Not stated", tone: "info" });
  });

  it("keeps unknown statuses visible instead of guessing", () => {
    expect(present({ status: "redacted", value: "x" } as never, false).label).toBe("Status: redacted");
    expect(present({ status: "unverified", value: "x" } as never, false)).toMatchObject(
      { label: "Not source-confirmed", tone: "block" });
  });
});

describe("blockers and evidence for a field", () => {
  it("ties line 2's missing quantity to its blocker, with no citation", () => {
    const view = fx.caseBlocked();
    expect(blockersFor(view, 2, "quantity").map((b) => b.code)).toEqual(["INVALID_QUANTITY"]);
    const refs = refsFor(view, fx.evidenceR1(), { kind: "field", line: 2, field: "quantity" });
    expect(refs).toEqual([]);
    expect(present(view.revision!.draft.lines[1]!.quantity, true).label).toBe("Missing");
  });

  it("finds the resolved citation of a cited field", () => {
    const refs = refsFor(fx.caseBlocked(), fx.evidenceR1(), { kind: "field", line: null, field: "po_number" });
    expect(refs.length).toBeGreaterThan(0);
    expect(unresolved(refs)).toEqual([]);
  });

  it("offers no remedy for an unknown code", () => {
    expect(knownCode("SOMETHING_NEW")).toBe(false);
    expect(remedies("SOMETHING_NEW")).toEqual([]);
    expect(remedies("INVALID_QUANTITY")).toEqual(["set_field:quantity"]);
  });
});
