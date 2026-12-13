// The correction tray: corrections a reviewer is preparing, kept apart from what the panes show, so comparing
// candidates, opening sources or a refused save never loses them. Saved as one RC1-746 batch (one revision).
import type { CaseView, EvidenceItem } from "../api/types";
import { instructionAdd, removalOf, removedText } from "./model";

export type Basis = "transcription" | "instruction";

export interface TrayItem {
  id: string;
  kind: "set_field" | "select_product" | "select_customer" | "select_address" | "accept_authoritative_price";
  line: number | null;
  field?: string;
  /** null is the "no requested date" decision (ADR 0036): only on requested_date, never a guessed date. */
  value?: string | null;
  basis?: Basis;
  sku?: string;
  override?: boolean;
  customer_id?: string;
  address_id?: string;
  price?: string;
  price_unit?: string;
  currency?: string;
  reason: string;
  evidence: EvidenceItem[];
  /** Set when a server-bound acceptance was rebuilt from a newer report and must be looked at again. */
  refreshed?: boolean;
}

let counter = 0;
export function newId(): string {
  counter += 1;
  return `t${counter}`;
}

export function toRequest(item: TrayItem): Record<string, unknown> {
  const base = { kind: item.kind, reason: item.reason.trim(), evidence: item.evidence };
  switch (item.kind) {
    case "set_field":
      return { ...base, basis: item.basis, field: item.field, ...(item.line === null ? {} : { line: item.line }),
               value: item.value };
    case "select_product":
      return { ...base, line: item.line, sku: item.sku, ...(item.override ? { override: true } : {}) };
    case "select_customer":
      return { ...base, customer_id: item.customer_id };
    case "select_address":
      return { ...base, address_id: item.address_id };
    case "accept_authoritative_price":
      return { ...base, line: item.line, sku: item.sku, price: item.price, price_unit: item.price_unit,
               currency: item.currency };
  }
}

/** Why an item cannot be saved yet, or null. The server checks again; this only spares a round trip. With `view`,
 * an item on a line the revision on screen removed is held back (the server would refuse it as LINE_REMOVED), and a
 * transcription on a line added by instruction is refused (the document never stated that line). */
export function problem(item: TrayItem, view?: CaseView): string | null {
  const gone = view ? removalOf(view, item.line) : null;
  if (gone && item.line !== null) return `${removedText(item.line, gone)}. Remove this correction.`;
  if (view && item.kind === "set_field" && item.basis === "transcription" && instructionAdd(view, item.line)) {
    return `Line ${item.line} was added by instruction: the document never stated it. Use an instruction.`;
  }
  if (item.reason.trim().length < 3) return "Give a reason.";
  if (item.kind === "set_field" && item.value === null) {
    if (item.field !== "requested_date") return "Only the requested date can be recorded as not requested.";
    if (item.basis === "transcription" && !item.evidence.some((e) => "quote" in e)) {
      return "A transcription needs a quote from this case's own original.";
    }
  } else if (item.kind === "set_field") {
    if (!item.value?.trim()) return "Enter the value.";
    const quotes = item.evidence.filter((e) => "quote" in e);
    if (item.basis === "transcription") {
      if (!quotes.length) return "A transcription needs a quote from this case's own original.";
      if (!quotes.some((q) => "quote" in q && q.quote.includes(item.value!.trim()))) {
        return "The quote must contain the corrected value.";
      }
    }
  }
  if (item.kind === "select_customer" && !item.customer_id) return "Choose the customer.";
  if (item.kind === "select_address" && !item.address_id) return "Choose the address.";
  if (!item.evidence.length) return "Add evidence: a quote or a note.";
  return null;
}

/** The authoritative price a reviewer can accept for a line, bound to the report on screen (ADR 0018). */
export function acceptanceFor(view: CaseView, line: number): Pick<TrayItem, "sku" | "price" | "price_unit" | "currency"> | null {
  const report = view.validation;
  if (!report || removalOf(view, line) || instructionAdd(view, line)) return null;
  const flagged = report.checks.some((c) => c.rule === "line.price" && c.line === line && c.outcome !== "pass"
    && (c.code === "PRICE_MISMATCH" || c.code === "SOURCE_CONFLICT") && !c.blocked_by);
  const ol = report.order.lines.find((l) => l.line === line);
  if (!flagged || !ol?.sku || !ol.unit_price || !ol.price_unit) return null;
  return { sku: ol.sku, price: ol.unit_price, price_unit: ol.price_unit, currency: "USD" };
}

/** Rebind every acceptance to the newer report before resubmitting; one that no longer applies is dropped. */
export function refreshAcceptances(items: TrayItem[], view: CaseView): { items: TrayItem[]; dropped: TrayItem[] } {
  const kept: TrayItem[] = [];
  const dropped: TrayItem[] = [];
  for (const item of items) {
    if (item.kind !== "accept_authoritative_price" || item.line === null) {
      kept.push(item);
      continue;
    }
    const now = acceptanceFor(view, item.line);
    if (!now) {
      dropped.push(item);
      continue;
    }
    const changed = now.sku !== item.sku || now.price !== item.price || now.price_unit !== item.price_unit;
    kept.push({ ...item, ...now, refreshed: changed || item.refreshed });
  }
  return { items: kept, dropped };
}
