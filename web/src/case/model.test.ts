// Presentation labels never change the server's statuses: "Missing" only when a blocker names the field.
import { describe, expect, it } from "vitest";
import { fx } from "../test/fixtures";
import {
  blockersFor, findingText, instructionAdd, knownCode, lineRows, present, refsFor, remedies, remediesFor, removalOf, unresolved,
} from "./model";

describe("present", () => {
  it("says Missing for a blocked missing field and Not stated otherwise", () => {
    const missing = { status: "missing", value: null, evidence: [], candidates: [], note: null };
    expect(present(missing as never, true)).toMatchObject({ label: "Missing", tone: "block" });
    expect(present(missing as never, false)).toMatchObject({ label: "Not stated", tone: "plain" });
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

  it("offers 'no requested date' only for a blocker raised from delivery-timing cues (ADR 0036, RC1-805)", () => {
    const code = "REQUESTED_DATE_UNSUPPORTED";
    expect(remediesFor({ code, detail: { cue_version: "date-cues-1", cues: 1 } }))
      .toEqual(["set_field:requested_date", "set_field:requested_date:null"]);
    // A date that was read but is not a date ("end of next week") needs a date, not a decision that none applies.
    expect(remediesFor({ code, detail: { refused: "relative" } })).toEqual(["set_field:requested_date"]);
    expect(remediesFor({ code })).toEqual(["set_field:requested_date"]);
  });
});

// RC1-769: lines by stable ID. Removed lines keep their row and leave the order; added lines are appended.
describe("lines by stable ID", () => {
  it("lists extracted, removed and added lines from the line-edit fixture", () => {
    const rev = fx.caseLineEdits().revision!;
    expect(lineRows(rev).map((r) => [r.id, r.state, r.added?.basis ?? null, r.removed?.revision ?? null]))
      .toEqual([[1, "extracted", null, null], [2, "removed", null, 2], [3, "added", "instruction", null]]);
    expect(lineRows(fx.caseBlocked().revision!).map((r) => r.state)).toEqual(["extracted", "extracted"]);
  });

  it("names a removal and an instruction add, and nothing for an ordinary line", () => {
    const view = fx.caseLineEdits();
    expect(removalOf(view, 2)?.reason).toBe("The buyer cancelled the pens.");
    expect(removalOf(view, 1)).toBeNull();
    expect(instructionAdd(view, 3)?.revision).toBe(2);
    expect(instructionAdd(view, 1)).toBeNull();
    expect(findingText({ kind: "duplicate", duplicate_of: 1 })).toBe("a duplicate of line 1");
    expect(findingText(undefined)).toBeNull();
  });

  it("finds a field's evidence by line ID, not by position", () => {
    const view = fx.caseLineEdits();
    const rev = view.revision!;
    // The draft line holding ID 7 sits at position 1; an added line's evidence sits in its add.
    rev.draft.lines[0]!.line_id = 7;
    rev.line_edits = [{ ...rev.line_edits[0]!, basis: "transcription" }];
    const ref = (path: string) => ({ section: "revision", path, artifact: null, segment: "s", quote: "q",
                                     provenance: "own", status: "resolved", reason: null, location: null });
    const evidence = { ...fx.evidenceLineEdits(), references: [
      ref("draft.lines[0].quantity.evidence[0]"), ref("line_edits[0].fields.quantity.evidence[0]"),
    ] };
    expect(refsFor(view, evidence, { kind: "field", line: 7, field: "quantity" }).map((r) => r.path))
      .toEqual(["draft.lines[0].quantity.evidence[0]"]);
    expect(refsFor(view, evidence, { kind: "field", line: 1, field: "quantity" })).toEqual([]);
    expect(refsFor(view, evidence, { kind: "field", line: 3, field: "quantity" }).map((r) => r.path))
      .toEqual(["line_edits[0].fields.quantity.evidence[0]"]);
  });

  it("reads the line-edit fixture's real evidence for the lines the draft holds", () => {
    const view = fx.caseLineEdits();
    const refs = refsFor(view, fx.evidenceLineEdits(), { kind: "field", line: 1, field: "item_code" });
    expect(refs.map((r) => [r.path, r.quote])).toEqual([["draft.lines[0].item_code.evidence[0]", "PAP-1001"]]);
    // The instruction add cited only a note: no source highlight is invented for it.
    expect(refsFor(view, fx.evidenceLineEdits(), { kind: "field", line: 3, field: "quantity" })).toEqual([]);
  });
});
