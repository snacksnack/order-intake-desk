// The correction tray (PRD 6.2, ADR 0018): prepare evidenced corrections, save them as one revision, and handle what
// the server says. The tray survives everything short of a successful save.
//
// Refusals are not all the same:
// - STALE_REVISION (someone saved first): the diff is shown; "Apply to revision N" is offered only after the reviewer
//   confirms they reviewed it and the screen has loaded revision N (RC1-770: a click before the reload landed was
//   read as "the case moved" and saved nothing), and server-bound price acceptances are rebuilt from the newer report
//   first.
// - A case that cannot take corrections now (frozen, closed, rejected, repeat, carry-forward required, submission
//   conflict, external amendment): explained, with no resubmit.
// - Item refusals (evidence, values, acceptance figures): shown against the item; the tray stays editable.
import { useState } from "react";
import { api } from "../api/endpoints";
import { ApiError } from "../api/http";
import type { CaseView, EvidenceQuote, ReferenceDisplay, StaleRevisionError } from "../api/types";
import type { CaseStore } from "../state/caseStore";
import { FIELD_NAMES, instructionAdd } from "./model";
import { type TrayItem, problem, refreshAcceptances, toRequest } from "./trayModel";

export const CLOSED: Record<string, string> = {
  CASE_FROZEN: "This case was approved and is frozen until its submission is reconciled. Nothing can be corrected now.",
  CASE_REJECTED: "This case was rejected. It cannot be revised.",
  CASE_IS_REPEAT: "This case is a repeat delivery. Correct the case it repeats.",
  CASE_LINK_CLOSED: "This case was closed by a decision on its link. Correct the other case.",
  REOPEN_REQUIRES_PROOF: "The ERP rejected the submission. Reopening needs proof that no order was created.",
  NO_DRAFT: "This case has no draft to correct yet.",
  CARRY_FORWARD_REQUIRED: "The approved revision must be carried forward before anything else can change.",
  REOPEN_BLOCKED_BY_CONFLICT: "Another active submission holds this PO. Resolve that first.",
  SUBMISSION_CONFLICT: "Another active submission holds this PO. Resolve that first.",
  EXTERNAL_AMENDMENT_REQUIRED: "This order was submitted. Changes go through the external amendment process.",
};

type Conflict =
  | { kind: "stale"; error: StaleRevisionError; reviewed: boolean }
  | { kind: "closed"; code: string; message: string }
  | { kind: "item"; code: string; message: string; item: number | null; server?: Record<string, unknown> }
  | { kind: "info"; message: string };

interface Props {
  caseId: string;
  view: CaseView;
  /** The case store is reading; the view may not be the revision a refusal named yet. */
  refreshing: boolean;
  reference: ReferenceDisplay | null;
  store: CaseStore;
  items: TrayItem[];
  setItems: (items: TrayItem[]) => void;
  picking: string | null;
  onPick: (itemId: string | null) => void;
  onSaved: (message: string) => void;
}

function describe(item: TrayItem): string {
  const where = item.line === null ? "Header" : `Line ${item.line}`;
  switch (item.kind) {
    case "set_field":
      return `${where} · ${FIELD_NAMES[item.field ?? ""] ?? item.field}${item.value === null ? ": none requested" : ""}`;
    case "select_product": return `${where} · product ${item.sku ?? "?"}${item.override ? " (override)" : ""}`;
    case "select_customer": return `Customer ${item.customer_id ?? "?"}`;
    case "select_address": return `Ship-to address ${item.address_id ?? "?"}`;
    case "accept_authoritative_price":
      return `${where} · accept ${item.price} per ${item.price_unit} (${item.currency}) for ${item.sku}`;
  }
}

function Diff({ error }: { error: StaleRevisionError }) {
  return (
    <div className="diff">
      <p>Revision {error.current_revision.number} was saved{error.current_revision.created_by ? ` by ${error.current_revision.created_by}` : ""}
        {error.current_revision.reason ? `: "${error.current_revision.reason}"` : ""}.</p>
      {error.diff && error.diff.length > 0 ? (
        <table>
          <caption>What changed since the revision you corrected</caption>
          <thead><tr><th scope="col">Field</th><th scope="col">Before</th><th scope="col">After</th><th scope="col">By</th></tr></thead>
          <tbody>
            {error.diff.map((d, i) => d.field === "line" ? <LineDiff key={i} d={d} /> : (
              <tr key={i}>
                <td>{d.line !== null ? `Line ${d.line} · ` : ""}{FIELD_NAMES[d.field] ?? d.field}</td>
                <td><code>{JSON.stringify(d.before)}</code></td>
                <td><code>{JSON.stringify(d.after)}</code></td>
                <td>{d.changed_by ? `r${d.changed_by.revision}, ${d.changed_by.actor}` : ""}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : <p className="muted">No field-level difference was reported.</p>}
    </div>
  );
}

type DiffEntry = NonNullable<StaleRevisionError["diff"]>[number];
type Snapshot = Record<string, { value?: string | null; sku?: string | null; order_qty?: string | null;
                                 order_unit?: string | null; state?: string; basis?: string; revision?: number } | null>;

/** A line as a diff snapshot shows it: product, quantity and amount, in words. */
function lineSummary(s: Snapshot | null): string {
  if (!s) return "";
  const sku = s.product?.sku ?? "no product";
  const qty = s.quantity?.value ?? "no quantity";
  const unit = s.unit?.value ?? s.normalized?.order_unit ?? "";
  const amount = s.amount?.value ? `, amount ${s.amount.value}` : "";
  return `${sku}, ${qty} ${unit}`.trim() + amount;
}

/** A whole-line entry of a stale-revision diff (ADR 0027): a line added or removed, not fields going to null. */
function LineDiff({ d }: { d: DiffEntry }) {
  const before = d.before as Snapshot | null;
  const after = d.after as Snapshot | null;
  const status = after?.status ?? null;
  const added = before === null;
  const how = status ? ` (${status.basis}@r${status.revision})` : "";
  return (
    <tr className={added ? "diff-line-added" : "diff-line-removed"}>
      <td>Line {d.line} {added ? "added" : "removed"}{how}</td>
      <td>{added ? <span className="muted">Not in the order</span> : <del>{lineSummary(before)}</del>}</td>
      <td>{added ? lineSummary(after) : <span className="muted">Removed: not in order</span>}</td>
      <td>{d.changed_by ? `r${d.changed_by.revision}, ${d.changed_by.actor}` : ""}</td>
    </tr>
  );
}

export function Tray({ caseId, view, refreshing, reference, store, items, setItems, picking, onPick, onSaved }: Props) {
  const [conflict, setConflict] = useState<Conflict | null>(null);
  const [saving, setSaving] = useState(false);
  const revision = view.revision?.number ?? null;
  const update = (id: string, patch: Partial<TrayItem>) =>
    setItems(items.map((it) => (it.id === id ? { ...it, ...patch } : it)));
  const problems = items.map((it) => problem(it, view));
  const closed = conflict?.kind === "closed";
  const canSave = !saving && !closed && items.length > 0 && problems.every((p) => p === null) && revision !== null
    && conflict?.kind !== "stale";
  // Apply only once the screen shows the revision the refusal named (or a later one, which applyToCurrent explains).
  const staleLoading = conflict?.kind === "stale"
    && (refreshing || revision === null || revision < conflict.error.current_revision.number);

  async function save(asRevision: number, batch: TrayItem[]) {
    setSaving(true);
    setConflict(null);
    store.beginWrite();
    try {
      const { data } = await api.revise(caseId, asRevision, batch.map(toRequest));
      setItems([]);
      onPick(null);
      onSaved(`Saved as revision ${data.revision.number}. Revalidating.`);
    } catch (e) {
      if (!(e instanceof ApiError)) {
        setConflict({ kind: "info", message: "The save could not be confirmed. The case was refreshed; if your corrections now appear in a new revision, they were saved." });
      } else if (e.code === "STALE_REVISION") {
        setConflict({ kind: "stale", error: e.body as unknown as StaleRevisionError, reviewed: false });
      } else if (CLOSED[e.code]) {
        setConflict({ kind: "closed", code: e.code, message: CLOSED[e.code]! });
      } else if (e.code === "VALIDATION_PENDING") {
        setConflict({ kind: "info", message: "The current revision is still being validated. Save once its checks finish." });
      } else {
        const detail = (e.body.detail ?? {}) as Record<string, unknown>;
        setConflict({ kind: "item", code: e.code, message: e.message,
                      item: typeof e.body.item === "number" ? e.body.item : null,
                      server: (detail.server as Record<string, unknown> | undefined) });
      }
    } finally {
      setSaving(false);
      void store.load();
    }
  }

  function applyToCurrent() {
    if (conflict?.kind !== "stale" || revision === null) return;
    if (revision !== conflict.error.current_revision.number) {
      setConflict({ kind: "info", message: `The case moved again (now revision ${revision}). Review it, then save.` });
      return;
    }
    const { items: next, dropped } = refreshAcceptances(items, view);
    setItems(next);
    if (dropped.length || next.some((i) => i.refreshed)) {
      setConflict({ kind: "info", message: dropped.length
        ? `${dropped.length} price acceptance(s) no longer apply on revision ${revision} and were removed. Check the tray, then save.`
        : `Price acceptances were rebound to revision ${revision}'s report. Check them, then save.` });
      return;
    }
    void save(revision, next);
  }

  const quoteSegment = (q: EvidenceQuote) => q.segment;

  return (
    <section className="tray" aria-labelledby="tray-title">
      <h2 id="tray-title">Corrections <span className="count">({items.length})</span></h2>
      {items.length === 0 && <p className="muted">Nothing prepared. Use "Correct" on a field or an action on a blocker.</p>}
      <ol>
        {items.map((it, i) => {
          const fieldId = `tray-${it.id}`;
          const itemError = conflict?.kind === "item" && conflict.item === i ? conflict : null;
          return (
            <li key={it.id} className="tray-item">
              <p className="tray-what">{describe(it)}{it.refreshed && <span className="badge warn">Rebound to the current report</span>}</p>
              {it.kind === "set_field" && (
                <>
                  {it.value === null ? (
                    <p className="muted">No requested date: the order will carry none. To enter a date instead,
                      remove this and use "Correct Requested date".</p>
                  ) : (
                    <>
                      <label htmlFor={`${fieldId}-value`}>New value</label>
                      <input id={`${fieldId}-value`} value={it.value ?? ""} disabled={closed}
                             onChange={(e) => update(it.id, { value: e.target.value })} />
                    </>
                  )}
                  <fieldset disabled={closed}>
                    <legend>Basis</legend>
                    <label><input type="radio" name={`${fieldId}-basis`} checked={it.basis === "transcription"}
                                  disabled={instructionAdd(view, it.line) !== null}
                                  onChange={() => update(it.id, { basis: "transcription", evidence: it.evidence.filter((e) => "quote" in e) })} />
                      Transcription: the document says this</label>
                    <label><input type="radio" name={`${fieldId}-basis`} checked={it.basis === "instruction"}
                                  onChange={() => update(it.id, { basis: "instruction" })} />
                      Instruction: the customer asked for this</label>
                  </fieldset>
                </>
              )}
              {it.kind === "select_customer" && (
                <>
                  <label htmlFor={`${fieldId}-customer`}>Customer</label>
                  <select id={`${fieldId}-customer`} value={it.customer_id ?? ""} disabled={closed}
                          onChange={(e) => update(it.id, { customer_id: e.target.value || undefined })}>
                    <option value="">Choose...</option>
                    {(reference?.customers ?? []).map((c) => <option key={c.id} value={c.id}>{c.name} ({c.account_number})</option>)}
                  </select>
                </>
              )}
              {it.kind === "select_address" && (
                <>
                  <label htmlFor={`${fieldId}-address`}>Ship-to address</label>
                  <select id={`${fieldId}-address`} value={it.address_id ?? ""} disabled={closed}
                          onChange={(e) => update(it.id, { address_id: e.target.value || undefined })}>
                    <option value="">Choose...</option>
                    {(reference?.customers.find((c) => c.id === view.revision?.resolution.customer.customer_id)?.addresses ?? [])
                      .map((a) => <option key={a.id} value={a.id}>{a.label}: {a.lines.join(", ")}</option>)}
                  </select>
                </>
              )}
              <label htmlFor={`${fieldId}-reason`}>Reason</label>
              <input id={`${fieldId}-reason`} value={it.reason} disabled={closed} aria-describedby={`${fieldId}-problem`}
                     onChange={(e) => update(it.id, { reason: e.target.value })} />
              <div className="evidence-editor">
                <p>Evidence</p>
                <ul>
                  {it.evidence.map((ev, k) => (
                    <li key={k}>
                      {"quote" in ev ? (
                        <>
                          <span className="muted">Quote from {quoteSegment(ev)}:</span>{" "}
                          <input aria-label="Quoted text" value={ev.quote} disabled={closed}
                                 onChange={(e) => update(it.id, { evidence: it.evidence.map((x, n) => (n === k ? { ...ev, quote: e.target.value } : x)) })} />
                        </>
                      ) : <span>Note: {ev.note}</span>}
                      <button type="button" disabled={closed} onClick={() => update(it.id, { evidence: it.evidence.filter((_, n) => n !== k) })}>Remove</button>
                    </li>
                  ))}
                </ul>
                <button type="button" disabled={closed} aria-pressed={picking === it.id}
                        onClick={() => onPick(picking === it.id ? null : it.id)}>
                  {picking === it.id ? "Stop choosing" : "Choose a source segment"}
                </button>
                {!(it.kind === "set_field" && it.basis === "transcription") && (
                  <NoteAdder disabled={closed} onAdd={(note) => update(it.id, { evidence: [...it.evidence, { note }] })} />
                )}
              </div>
              <p id={`${fieldId}-problem`} className={problems[i] || itemError ? "field-error" : "sr-only"} role={itemError ? "alert" : undefined}>
                {itemError ? `${itemError.code}: ${itemError.message}` : problems[i] ?? ""}
              </p>
              {itemError?.server && it.kind === "accept_authoritative_price" && (
                <button type="button" onClick={() => {
                  const s = itemError.server!;
                  update(it.id, { sku: String(s.sku), price: String(s.unit_price), price_unit: String(s.price_unit),
                                  currency: String(s.currency), refreshed: true });
                  setConflict(null);
                }}>Use the server's figures ({String(itemError.server.unit_price)} per {String(itemError.server.price_unit)})</button>
              )}
              <button type="button" className="remove" disabled={closed} onClick={() => setItems(items.filter((x) => x.id !== it.id))}>
                Remove correction
              </button>
            </li>
          );
        })}
      </ol>

      {conflict?.kind === "stale" && (
        <div className="conflict" role="alert">
          <p><strong>Not saved: someone saved revision {conflict.error.current_revision.number} first.</strong> Your corrections are kept.</p>
          <Diff error={conflict.error} />
          <label>
            <input type="checkbox" checked={conflict.reviewed}
                   onChange={(e) => setConflict({ ...conflict, reviewed: e.target.checked })} />
            I reviewed these changes and my corrections still apply.
          </label>
          <button type="button" aria-describedby="tray-apply-wait"
                  disabled={!conflict.reviewed || saving || staleLoading || problems.some((p) => p !== null)}
                  onClick={applyToCurrent}>
            Apply to revision {conflict.error.current_revision.number}
          </button>
          {staleLoading && (
            <span id="tray-apply-wait" className="muted">Loading revision {conflict.error.current_revision.number}...</span>
          )}
          <button type="button" onClick={() => setConflict(null)}>Edit first</button>
        </div>
      )}
      {conflict?.kind === "closed" && (
        <div className="conflict" role="alert">
          <p><strong>Not saved ({conflict.code}).</strong> {conflict.message}</p>
          <p className="muted">Your corrections are kept here for reference; they cannot be applied to this case now.</p>
        </div>
      )}
      {conflict?.kind === "item" && conflict.item === null && (
        <p className="field-error" role="alert">{conflict.code}: {conflict.message}</p>
      )}
      {conflict?.kind === "info" && <p className="badge warn" role="status">{conflict.message}</p>}

      <button type="button" className="primary" disabled={!canSave} onClick={() => revision !== null && void save(revision, items)}>
        {saving ? "Saving..." : `Save as a new revision (from revision ${revision ?? "?"})`}
      </button>
    </section>
  );
}

function NoteAdder({ disabled, onAdd }: { disabled: boolean; onAdd: (note: string) => void }) {
  const [text, setText] = useState("");
  return (
    <span className="note-adder">
      <label>Reviewer note <input value={text} disabled={disabled} onChange={(e) => setText(e.target.value)} /></label>
      <button type="button" disabled={disabled || text.trim().length < 3} onClick={() => { onAdd(text.trim()); setText(""); }}>
        Add note
      </button>
    </span>
  );
}
