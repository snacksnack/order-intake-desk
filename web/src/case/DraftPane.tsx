// The normalized order pane (PRD 6.2): what the document says next to how Harbor interpreted it. Raw values are
// labeled "As written"; values Harbor computed are labeled (Derived, Authoritative, ...). Selecting a cell shows its
// source. Field statuses are the server's (case/model.ts).
import { Fragment } from "react";
import type { CaseView, DraftField, ReferenceDisplay } from "../api/types";
import {
  CORRECTABLE, FIELD_NAMES, HEADER_FIELDS, LINE_FIELDS, type LineRow, PRICE_SOURCES, type Target, blockersFor,
  corrected, customerName, findingText, lineRows, present, productName, refsFor, removedText, unresolved,
} from "./model";
import type { EvidenceResponse } from "../api/types";

interface Props {
  view: CaseView;
  evidence: EvidenceResponse | null;
  reference: ReferenceDisplay | null;
  selected: Target | null;
  canCorrect: boolean;
  onSelect: (t: Target) => void;
  onFix: (line: number | null, field: string) => void;
  onCompare: (line: number) => void;
}

function same(a: Target | null, line: number | null, field: string): boolean {
  return a?.kind === "field" && a.line === line && a.field === field;
}

function Value({ view, evidence, line, field, raw }: {
  view: CaseView; evidence: EvidenceResponse | null; line: number | null; field: string; raw: DraftField | undefined;
}) {
  const fix = corrected(view.revision?.corrections ?? [], line, field);
  const blocking = blockersFor(view, line, field).length > 0;
  const shown = fix
    ? { status: fix.value === null ? "missing" : "present", value: fix.value, evidence: [], candidates: [], note: null }
    : raw;
  const p = present(shown, blocking);
  const refs = refsFor(view, evidence, { kind: "field", line, field });
  const bad = unresolved(refs);
  return (
    <span className="value">
      {p.text && <span className="value-text">{p.text}</span>}
      {p.label && <span className={`badge ${p.tone}`}>{p.label}</span>}
      {fix && <span className="badge info">Corrected ({fix.basis}, r{fix.revision})</span>}
      {p.text && bad.length > 0 && <span className="badge block">Not source-confirmed</span>}
      {raw?.status === "ambiguous" || raw?.status === "contradictory" ? (
        <span className="muted"> {raw.candidates.map((c) => c.value).join(" / ")}</span>
      ) : null}
    </span>
  );
}

/** A removed line: what it said, struck through, and who removed it and why. Not part of the order, so it has no
 * controls and no focus stop; its evidence is listed as text. */
function RemovedRow({ row }: { row: LineRow }) {
  const e = row.removed!;
  const finding = findingText(e.finding);
  return (
    <tr data-line={row.id} data-state="removed" className="line-removed">
      <th scope="row">{row.id}<span className="badge warn">Removed: not in order</span></th>
      {LINE_FIELDS.map((f) => {
        const v = row.fields[f]?.value;
        return <td key={f} className="cell">{v ? <del>{v}</del> : null}</td>;
      })}
      <td colSpan={4} className="removal">
        <p>{removedText(row.id, e)}{row.added ? `; it was added in revision ${row.added.revision} (${row.added.basis})` : ""}.</p>
        <p>Reason: {e.reason}</p>
        {finding && <p>Finding: {finding}</p>}
        {e.evidence.length > 0 && (
          <ul aria-label={`Evidence for removing line ${row.id}`}>
            {e.evidence.map((ev, i) => <li key={i}>{"quote" in ev ? `Quote from ${ev.segment}: "${ev.quote}"` : `Note: ${ev.note}`}</li>)}
          </ul>
        )}
      </td>
    </tr>
  );
}

export function DraftPane({ view, evidence, reference, selected, canCorrect, onSelect, onFix, onCompare }: Props) {
  const rev = view.revision;
  if (!rev) return <section className="pane draft-pane"><h2>Order</h2><p>No draft yet.</p></section>;
  const draft = rev.draft;
  const rows = lineRows(rev);
  const report = view.validation;
  const res = rev.resolution;
  const customer = customerName(reference, res.customer.customer_id);
  const address = reference?.customers.find((c) => c.id === res.customer.customer_id)
    ?.addresses.find((a) => a.id === (report?.order.ship_to_address_id ?? res.customer.ship_to_address_id));

  const cell = (line: number | null, field: string, raw: DraftField | undefined) => (
    <td className={same(selected, line, field) ? "cell selected" : "cell"} data-field={field}>
      <button type="button" className="cell-button" aria-pressed={same(selected, line, field)}
              aria-label={`${FIELD_NAMES[field] ?? field}${line === null ? "" : ` on line ${line}`}: show source`}
              onClick={() => onSelect({ kind: "field", line, field })}>
        <Value view={view} evidence={evidence} line={line} field={field} raw={raw} />
      </button>
      {canCorrect && (line === null ? CORRECTABLE.header : CORRECTABLE.line).includes(field) && (
        <button type="button" className="fix" onClick={() => onFix(line, field)}
                aria-label={`Correct ${FIELD_NAMES[field] ?? field}${line === null ? "" : ` on line ${line}`}`}>
          Correct
        </button>
      )}
    </td>
  );

  return (
    <section className="pane draft-pane" aria-labelledby="draft-title">
      <h2 id="draft-title">Order (revision {rev.number})</h2>
      <table className="header-table">
        <caption>Header: as written in the document</caption>
        <tbody>
          {HEADER_FIELDS.map((f) => (
            <tr key={f}><th scope="row">{FIELD_NAMES[f]}</th>{cell(null, f, draft.header[f])}</tr>
          ))}
          <tr>
            <th scope="row">Customer <span className="badge info">Interpreted</span></th>
            <td className="interpreted">
              {res.customer.customer_id
                ? <span>{customer ?? res.customer.customer_id} <span className="muted">({res.customer.status})</span></span>
                : <span className="badge block">Unresolved</span>}
              {res.customer.candidates.length > 0 && (
                <span className="muted"> Candidates: {res.customer.candidates
                  .map((c) => customerName(reference, c.id) ?? c.id).join(", ")}</span>
              )}
            </td>
          </tr>
          <tr>
            <th scope="row">Ship-to address <span className="badge info">Interpreted</span></th>
            <td className="interpreted">{address
              ? <span>{address.label}: {[...address.lines, `${address.city}, ${address.state} ${address.postal_code}`].join(", ")}</span>
              : <span className="badge block">Unresolved</span>}</td>
          </tr>
        </tbody>
      </table>

      <table className="lines-table">
        <caption>Lines: as written, then as interpreted</caption>
        <thead>
          <tr>
            <th scope="col">Line</th>
            {LINE_FIELDS.map((f) => <th key={f} scope="col">{FIELD_NAMES[f]} <span className="muted">as written</span></th>)}
            <th scope="col">Product <span className="muted">interpreted</span></th>
            <th scope="col">Quantity <span className="muted">normalized</span></th>
            <th scope="col">Price <span className="muted">quoted / authoritative</span></th>
            <th scope="col">Amount <span className="muted">calculated</span></th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => {
            const id = row.id;
            if (row.state === "removed") return <RemovedRow key={id} row={row} />;
            const r = res.lines.find((x) => x.line === id);
            const ol = report?.order.lines.find((x) => x.line === id);
            const sku = ol?.sku ?? r?.sku ?? null;
            return (
              <tr key={id} data-line={id} data-state={row.state} className={row.state === "added" ? "line-added" : undefined}>
                <th scope="row">{id}{row.added && (
                  <span className="badge info">Added: {row.added.basis}@r{row.added.revision}</span>
                )}</th>
                {LINE_FIELDS.map((f) => <Fragment key={f}>{cell(id, f, row.fields[f] as DraftField | undefined)}</Fragment>)}
                <td className="interpreted">
                  {sku ? <span>{sku} <span className="muted product-name">{productName(reference, sku) ?? ""}</span></span>
                    : <span className="badge block">{r?.status === "ambiguous" ? "Ambiguous" : "Unresolved"}</span>}
                  {r?.status === "selected" && <span className="badge info">Selected</span>}
                  {(r?.candidates.length ?? 0) > 0 && (
                    <button type="button" onClick={() => onCompare(id)}>Compare candidates ({r!.candidates.length})</button>
                  )}
                </td>
                <td>
                  {(ol?.order_qty ?? r?.order_qty) ? `${ol?.order_qty ?? r?.order_qty} ${ol?.order_unit ?? r?.order_unit ?? ""}` : ""}
                  {(ol?.base_qty ?? r?.base_qty) !== null && (ol?.base_qty ?? r?.base_qty) !== undefined && (
                    <span className="muted"> = {ol?.base_qty ?? r?.base_qty} {ol?.base_unit ?? r?.base_unit} <span className="badge info">Derived</span></span>
                  )}
                </td>
                <td>
                  {ol?.quoted_price && <span>Quoted {ol.quoted_price} </span>}
                  {ol?.unit_price && <span>{ol.unit_price} / {ol.price_unit} </span>}
                  {ol?.price_source && <span className="badge info">{PRICE_SOURCES[ol.price_source] ?? ol.price_source}</span>}
                  {row.added?.basis === "instruction" && ol?.unit_price && (
                    <span className="muted"> No document quote, so there is no quoted price to accept.</span>
                  )}
                  {!ol?.unit_price && <span className="muted">Not priced</span>}
                </td>
                <td>{ol?.line_amount ? <span>{ol.line_amount} <span className="badge info">Derived</span></span>
                  : <span className="muted">Not calculated</span>}</td>
              </tr>
            );
          })}
        </tbody>
        {report?.order.subtotal && (
          <tfoot><tr><th scope="row" colSpan={LINE_FIELDS.length + 4}>Calculated subtotal <span className="badge info">Derived</span></th>
            <td>{report.order.subtotal} {report.order.currency ?? ""}</td></tr></tfoot>
        )}
      </table>
    </section>
  );
}
