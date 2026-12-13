// The exception pane (PRD 6.2/6.3): every blocker the server reports, what it affects, what this screen can do about
// it, and its history across revisions. Nothing is hidden or dismissed here; resolved and superseded exceptions stay
// listed under history.
import type { Blocker, CaseView } from "../api/types";
import { FIELD_NAMES, type Target, knownCode, remedies, remediesFor } from "./model";

interface Props {
  view: CaseView;
  selected: Target | null;
  canCorrect: boolean;
  canRevalidate: boolean;
  onSelect: (t: Target) => void;
  onRemedy: (blocker: Blocker, remedy: string) => void;
}

const REMEDY_LABELS: Record<string, string> = {
  select_address: "Choose the address", select_product: "Choose the product", select_customer: "Choose the customer",
  accept_authoritative_price: "Accept the authoritative price", revalidate: "Revalidate", set_field: "Correct a field",
};

function remedyLabel(r: string): string {
  const [kind, field, value] = r.split(":");
  if (kind === "set_field" && field === "requested_date" && value === "null") return "Record no requested date";
  if (kind === "set_field" && field) return `Correct ${FIELD_NAMES[field] ?? field}`;
  return REMEDY_LABELS[kind ?? r] ?? r;
}

function scope(b: { line?: number | null; field?: string | null; sku?: string | null }): string {
  const parts = [];
  if (b.line !== null && b.line !== undefined) parts.push(`Line ${b.line}`);
  if (b.field) parts.push(FIELD_NAMES[b.field] ?? b.field);
  if (b.sku) parts.push(b.sku);
  return parts.join(" · ") || "Whole order";
}

export function BlockersPane({ view, selected, canCorrect, canRevalidate, onSelect, onRemedy }: Props) {
  const history = view.exception_history;
  const open = view.blockers;
  const closed = history.filter((h) => h.status !== "open" && !open.some((b) => b.key === h.key));
  return (
    <section className="pane blockers-pane" aria-labelledby="blockers-title">
      <h2 id="blockers-title">Blockers <span className="count">({open.length})</span></h2>
      {open.length === 0 && <p className="badge ok">No blocking exceptions on this revision.</p>}
      <ul className="blocker-list">
        {open.map((b, i) => {
          const key = b.key ?? `${b.source}-${i}`;
          const h = history.find((x) => x.key === b.key);
          const isSel = selected?.kind === "exception" && selected.key === key;
          const options = remediesFor(b).filter((r) => (r === "revalidate" ? canRevalidate : canCorrect));
          return (
            <li key={key} className={isSel ? "blocker selected" : "blocker"}>
              <button type="button" className="blocker-head" aria-pressed={isSel}
                      onClick={() => onSelect({ kind: "exception", key })}>
                <span className="badge block">{b.code}</span> <span>{scope(b)}</span>
              </button>
              <p>{b.message}</p>
              <p className="muted">
                {b.source === "identity" ? "From the PO check across cases." : "From validation."}
                {h && h.events.length > 1 ? ` ${h.status === "open" ? "Open" : h.status} since revision ${h.open_since_revision ?? "?"}; ${h.events.length} events.` : ""}
              </p>
              {!knownCode(b.code) && <p className="badge warn">Unknown exception code: no action offered here.</p>}
              {options.length > 0 ? (
                <div className="remedies">
                  {options.map((r) => <button key={r} type="button" onClick={() => onRemedy(b, r)}>{remedyLabel(r)}</button>)}
                </div>
              ) : knownCode(b.code) && remedies(b.code).length === 0 ? (
                <p className="muted">Resolved outside this screen (link decision or rejection).</p>
              ) : null}
            </li>
          );
        })}
      </ul>
      {closed.length > 0 && (
        <details className="history">
          <summary>History: {closed.length} resolved or superseded</summary>
          <ul>
            {closed.map((h) => {
              const last = h.events[h.events.length - 1];
              return (
                <li key={h.key}>
                  <span className="badge ok">{h.status}</span> {h.code} · {scope(h)}
                  {last && <span className="muted"> ({last.event} at revision {last.revision}, cause {last.cause}{last.actor ? `, by ${last.actor}` : ""}{last.reason ? `: ${last.reason}` : ""})</span>}
                </li>
              );
            })}
          </ul>
        </details>
      )}
    </section>
  );
}
