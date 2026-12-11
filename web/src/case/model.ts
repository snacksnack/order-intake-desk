// Presentation rules for one revision (RC1-760). Nothing here decides validity: field statuses, blockers and
// readiness are the server's, shown as they are. "Not stated" and "Missing" are labels for the same server status
// (`missing`): "Missing" when a blocker targets the field, "Not stated" otherwise. No value is ever inferred to be
// "not applicable", and no blocker is hidden.
import type {
  Blocker, CaseView, Correction, DraftField, EvidenceReference, EvidenceResponse, ReferenceDisplay,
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
    return blocking ? { text: "", label: "Missing", tone: "block" } : { text: "", label: "Not stated", tone: "info" };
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

function draftPath(line: number | null, field: string): string {
  return line === null ? `draft.header.${field}.` : `draft.lines[${line - 1}].${field}.`;
}

/** Evidence references that support a target, from the evidence of the revision on screen. */
export function refsFor(view: CaseView, evidence: EvidenceResponse | null, target: Target): EvidenceReference[] {
  if (!evidence) return [];
  if (target.kind === "field") {
    const corrections = view.revision?.corrections ?? [];
    const own = corrections.flatMap((c, i) => (c.field === target.field && (c.line ?? null) === target.line
      ? [`corrections[${i}].`] : []));
    const prefixes = [...own, draftPath(target.line, target.field)];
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

export function knownCode(code: string): boolean {
  return Object.prototype.hasOwnProperty.call(PERMITTED, code) && !code.startsWith("_");
}
