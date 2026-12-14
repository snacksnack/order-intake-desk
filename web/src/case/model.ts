// Presentation rules for one revision (RC1-760). Nothing here decides validity: field statuses, blockers and
// readiness are the server's, shown as they are. "Not stated" and "Missing" are labels for the same server status
// (`missing`): "Missing" when a blocker targets the field, "Not stated" otherwise. No value is ever inferred to be
// "not applicable", and no blocker is hidden.
import type {
  AddedField, Blocker, CaseView, Correction, DraftField, EvidenceReference, EvidenceResponse, LineEdit,
  ReferenceDisplay, Revision,
} from "../api/types";
import permittedJson from "./permitted.json";

export type Target =
  | { kind: "field"; line: number | null; field: string }
  | { kind: "exception"; key: string };

export const HEADER_FIELDS = ["po_number", "buyer_name", "buyer_account", "ship_to", "bill_to", "po_date",
                              "requested_date", "stated_subtotal", "currency"] as const;
export const LINE_FIELDS = ["item_code", "description", "quantity", "unit", "unit_price", "amount"] as const;
export const CORRECTABLE = { header: ["po_number", "requested_date", "stated_subtotal"], line: ["quantity", "unit", "amount"] };

export const FIELD_NAMES: Record<string, string> = {
  po_number: "PO number", buyer_name: "Buyer", buyer_account: "Account", ship_to: "Ship to", bill_to: "Bill to",
  po_date: "PO date", requested_date: "Requested date", stated_subtotal: "Stated subtotal", currency: "Currency",
  item_code: "Item code", description: "Description", quantity: "Quantity", unit: "Unit", unit_price: "Unit price",
  amount: "Amount", line_ref: "Line ref", customer: "Customer", product: "Product", price: "Price",
};

export interface Presented {
  text: string;            // what to show as the value ("" when there is none)
  label: string | null;    // a text badge (status never relies on color alone)
  tone: "plain" | "warn" | "block" | "info";
}

const STATUS_LABELS: Record<string, Presented["label"]> = {
  ambiguous: "Ambiguous", contradictory: "Conflicting", unreadable: "Unreadable", unverified: "Not source-confirmed",
};

export function present(field: DraftField | undefined, blocking: boolean): Presented {
  const status = field?.status ?? "missing";
  if (status === "present") return { text: field?.value ?? "", label: null, tone: "plain" };
  if (status === "missing") {
    return blocking ? { text: "", label: "Missing", tone: "block" } : { text: "", label: "Not stated", tone: "plain" };
  }
  const label = STATUS_LABELS[status] ?? `Status: ${status}`;
  return { text: field?.value ?? "", label, tone: blocking || status === "unverified" ? "block" : "warn" };
}

export const PRICE_SOURCES: Record<string, string> = {
  quoted: "Quoted", derived: "Derived (no quote)", authoritative: "Authoritative",
  accepted_authoritative: "Accepted authoritative",
};

/** The value in effect for a field after this revision's corrections (transcriptions, then instructions). */
export function corrected(corrections: Correction[], line: number | null, field: string): Correction | null {
  const mine = corrections.filter((c) => c.field === field && (c.line ?? null) === line);
  return mine.find((c) => c.basis === "instruction") ?? mine.find((c) => c.basis === "transcription") ?? null;
}

export function blockersFor(view: CaseView, line: number | null, field: string): Blocker[] {
  return view.blockers.filter((b) => (b.line ?? null) === line && b.field === field);
}

// --- lines by stable ID (RC1-769, ADR 0027) ---------------------------------------------------------------------------
// A revision's lines are the extracted draft lines (ID = line_id, else position) plus the lines its line edits added.
// A removed line keeps its row, in place, but is not part of the order: it is shown, never counted or acted on.

export type LineState = "extracted" | "added" | "removed";

export interface LineRow {
  id: number;
  state: LineState;
  /** The values the row shows: the draft's for an extracted line, the add's for an added one. */
  fields: Partial<Record<string, DraftField | AddedField>>;
  /** The add that created the line (null for an extracted line). */
  added: LineEdit | null;
  /** The latest removal of the line, when it is removed. */
  removed: LineEdit | null;
}

/** Every line the revision has had, by stable ID, extracted first in draft order, then added lines in order. */
export function lineRows(rev: Revision): LineRow[] {
  const edits = rev.line_edits ?? [];
  const removal = (id: number) => [...edits].reverse().find((e) => e.op === "remove" && e.line === id) ?? null;
  const rows: LineRow[] = rev.draft.lines.map((ln, i) => {
    const id = ln.line_id ?? i + 1;
    return { id, state: "extracted", fields: ln as unknown as LineRow["fields"], added: null, removed: removal(id) };
  });
  for (const e of edits) {
    if (e.op !== "add" || rows.some((r) => r.id === e.line)) continue;
    rows.push({ id: e.line, state: "added", fields: e.fields ?? {}, added: e, removed: removal(e.line) });
  }
  return rows.map((r) => (r.removed ? { ...r, state: "removed" } : r));
}

/** The removal of a line in the revision on screen, or null when the line is in the order. */
export function removalOf(view: CaseView, line: number | null): LineEdit | null {
  if (line === null || !view.revision) return null;
  return lineRows(view.revision).find((r) => r.id === line)?.removed ?? null;
}

/** The instruction add that created a line, or null. Such a line has no document text: nothing about it can be
 * transcribed, and its price has no quote to accept (ADR 0027 section 9). */
export function instructionAdd(view: CaseView, line: number | null): LineEdit | null {
  if (line === null || !view.revision) return null;
  const row = lineRows(view.revision).find((r) => r.id === line);
  return row?.added?.basis === "instruction" ? row.added : null;
}

/** "Line 2 was removed in revision 2 (instruction, by dev:local)". */
export function removedText(line: number, e: Pick<LineEdit, "revision" | "basis" | "actor">): string {
  return `Line ${line} was removed in revision ${e.revision} (${e.basis}, by ${e.actor})`;
}

export const FINDINGS: Record<string, string> = {
  not_in_document: "not in the document", duplicate: "a duplicate", not_an_item: "not an item",
};

export function findingText(f: LineEdit["finding"]): string | null {
  if (!f) return null;
  const what = FINDINGS[f.kind] ?? f.kind;
  return f.kind === "duplicate" && f.duplicate_of !== undefined ? `${what} of line ${f.duplicate_of}` : what;
}

/** Where a field's evidence sits in the revision payload: the draft line holding that ID, or the add that made it. */
function linePrefixes(rev: Revision | null, line: number | null, field: string): string[] {
  if (line === null) return [`draft.header.${field}.`];
  if (!rev) return [];
  const index = rev.draft.lines.findIndex((ln, i) => (ln.line_id ?? i + 1) === line);
  if (index >= 0) return [`draft.lines[${index}].${field}.`];
  return (rev.line_edits ?? []).flatMap((e, k) => (e.op === "add" && e.line === line
    ? [`line_edits[${k}].fields.${field}.`] : []));
}

/** Evidence references that support a target, from the evidence of the revision on screen. */
export function refsFor(view: CaseView, evidence: EvidenceResponse | null, target: Target): EvidenceReference[] {
  if (!evidence) return [];
  if (target.kind === "field") {
    const corrections = view.revision?.corrections ?? [];
    const own = corrections.flatMap((c, i) => (c.field === target.field && (c.line ?? null) === target.line
      ? [`corrections[${i}].`] : []));
    const prefixes = [...own, ...linePrefixes(view.revision, target.line, target.field)];
    return evidence.references.filter((r) => r.section === "revision" && prefixes.some((p) => r.path.startsWith(p)));
  }
  const exceptions = view.validation?.exceptions ?? [];
  const index = exceptions.findIndex((e) => e.key === target.key);
  const exc = exceptions[index];
  const own = index < 0 ? [] : evidence.references.filter(
    (r) => r.section === "validation" && r.path.startsWith(`exceptions[${index}].`));
  const field = exc?.field ? refsFor(view, evidence, { kind: "field", line: exc.line, field: exc.field }) : [];
  const seen = new Set<string>();
  return [...own, ...field].filter((r) => {
    const k = `${r.path}|${r.segment}|${r.quote}`;
    if (seen.has(k)) return false;
    seen.add(k);
    return true;
  });
}

export function unresolved(refs: EvidenceReference[]): EvidenceReference[] {
  return refs.filter((r) => r.status !== "resolved");
}

export function productName(reference: ReferenceDisplay | null, sku: string | null): string | null {
  if (!sku) return null;
  return reference?.products.find((p) => p.sku === sku)?.description ?? null;
}

export function customerName(reference: ReferenceDisplay | null, id: string | null): string | null {
  if (!id) return null;
  return reference?.customers.find((c) => c.id === id)?.name ?? null;
}

const PERMITTED = permittedJson as unknown as Record<string, string[]>;

/** What this screen offers for a blocker, from the code map pinned against the server (tests/test_screen_codes.py). */
export function remedies(code: string): string[] {
  return PERMITTED[code] ?? [];
}

/** What this screen offers for one blocker. "No requested date" (`set_field:requested_date:null`, ADR 0036) is offered
 * only when the blocker was raised from delivery-timing cues: a date that was read but is not a date needs a date. */
export function remediesFor(b: Pick<Blocker, "code" | "detail">): string[] {
  const cues = b.detail !== undefined && "cue_version" in b.detail;
  return remedies(b.code).filter((r) => !r.endsWith(":null") || cues);
}

export function knownCode(code: string): boolean {
  return Object.prototype.hasOwnProperty.call(PERMITTED, code) && !code.startsWith("_");
}
