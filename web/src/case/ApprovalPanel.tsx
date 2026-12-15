// The approval panel (PRD 6.4, ADR 0019): the exact business payload the server would commit, the revision and
// report it comes from, validation age, and why approval is or is not available. Approve posts exactly what is shown:
// revision, report_id, payload_sha256, and a client_request_id fixed to those three. A lost answer is retried with
// the same request id, which the server replays; refusals say why and write nothing.
import { useEffect, useRef, useState } from "react";
import { api } from "../api/endpoints";
import { ApiError, serverNow } from "../api/http";
import type { ApproveResult, BusinessPayload, ReferenceDisplay } from "../api/types";
import { duration, intentStatus, shortTime } from "../format";
import { type CaseState, type CaseStore, approvable } from "../state/caseStore";
import { customerName, productName } from "./model";

export const APPROVE_REFUSALS: Record<string, string> = {
  STALE_REVISION: "A newer revision exists. Review it before approving.",
  REPORT_SUPERSEDED: "A newer validation of this revision exists. Review it before approving.",
  PAYLOAD_CHANGED: "The order Harbor would send is not the one shown. Review the current payload.",
  NOT_READY: "This revision cannot be approved now.",
  ALREADY_APPROVED: "Another revision of this case is already approved.",
  REQUEST_ID_REUSED: "That request id was already used for a different approval. Start the approval again.",
  PRIOR_SUBMISSION_UNRESOLVED: "An earlier submission of this case is still unresolved.",
  SUBMISSION_CONFLICT: "Another active submission holds this PO.",
  CARRY_FORWARD_REQUIRED: "The approved revision must be carried forward first.",
  VALIDATION_PENDING: "Revalidating: approval waits for the checks on the current revision.",
};

interface Props {
  caseId: string;
  state: CaseState;
  store: CaseStore;
  capabilities: readonly string[];
  reference: ReferenceDisplay | null;
  newRequestId?: () => string;
}

type Outcome =
  | { kind: "done"; result: ApproveResult }
  | { kind: "uncertain" }
  | { kind: "refused"; code: string; message: string; refusals: { code: string; message: string }[]; payload?: BusinessPayload };

function Payload({ payload, reference }: { payload: BusinessPayload; reference: ReferenceDisplay | null }) {
  return (
    <div className="payload">
      <dl>
        <dt>Customer</dt><dd>{customerName(reference, payload.customer_id) ?? payload.customer_id}</dd>
        <dt>PO</dt><dd>{payload.po_reference.original}</dd>
        <dt>Ship to</dt><dd>{[...payload.ship_to.lines, `${payload.ship_to.city}, ${payload.ship_to.state} ${payload.ship_to.postal_code}`].join(", ")}</dd>
        <dt>Requested date</dt><dd>{payload.requested_date ?? "Not stated"}</dd>
      </dl>
      <table>
        <caption>Lines to send</caption>
        <thead><tr><th scope="col">Ref</th><th scope="col">SKU</th><th scope="col">Quantity</th><th scope="col">Price basis</th><th scope="col">Amount</th></tr></thead>
        <tbody>
          {payload.lines.map((l) => (
            <tr key={l.line_ref}>
              <td>{l.line_ref}</td>
              <td>{l.sku} <span className="muted product-name">{productName(reference, l.sku) ?? ""}</span></td>
              <td>{l.quantity} {l.unit} <span className="muted">({l.base_quantity} base)</span></td>
              <td>{l.unit_price} per {l.price_unit}</td>
              <td>{l.amount}</td>
            </tr>
          ))}
        </tbody>
        <tfoot><tr><th scope="row" colSpan={4}>Subtotal</th><td>{payload.subtotal} {payload.currency}</td></tr></tfoot>
      </table>
    </div>
  );
}

/** A full hash or key, with a button that copies it. The value is always on screen in full. */
function Hash({ label, value, testId }: { label: string; value: string; testId?: string }) {
  const [copied, setCopied] = useState(false);
  async function copy() {
    try {
      await navigator.clipboard.writeText(value);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      setCopied(false);   // no clipboard access: the value stays selectable on screen
    }
  }
  return (
    <div className="hash-row">
      <span className="label">{label}</span>
      <button type="button" className="copy" aria-label={`Copy ${label}`} onClick={() => void copy()}>
        {copied ? "Copied" : "Copy"}
      </button>
      <code className="hash" data-testid={testId}>{value}</code>
    </div>
  );
}

function seconds(iso: string | null | undefined): number | null {
  if (!iso) return null;
  return Math.round((Date.parse(iso) - serverNow()) / 1000);
}

export function ApprovalPanel({ caseId, state, store, capabilities, reference, newRequestId = () => crypto.randomUUID() }: Props) {
  const preview = state.approval;
  const gate = approvable(state, capabilities);
  const [confirming, setConfirming] = useState(false);
  const [sending, setSending] = useState(false);
  const [outcome, setOutcome] = useState<Outcome | null>(null);
  const [, tick] = useState(0);
  const request = useRef<{ key: string; id: string } | null>(null);

  useEffect(() => {
    const t = setInterval(() => tick((n) => n + 1), 1000);
    return () => clearInterval(t);
  }, []);

  if (!preview) return <section className="pane approval-pane"><h2>Approval</h2><p className="muted">Loading.</p></section>;
  const expires = seconds(preview.report?.facts_expire_at);
  const existing = outcome?.kind === "done" ? outcome.result : preview.approval;
  const observed = preview.report?.facts_observed_at ?? null;
  const refusals = !preview.readiness.ready && !existing ? preview.readiness.refusals : [];
  const whyListed = refusals.some((r) => r.message === gate.why);   // say why once: the list is the description

  async function send(body: { revision: number; report_id: number; payload_sha256: string; client_request_id: string }) {
    setSending(true);
    store.beginWrite();
    try {
      const { data } = await api.approve(caseId, body);
      setOutcome({ kind: "done", result: data });
      setConfirming(false);
    } catch (e) {
      if (!(e instanceof ApiError)) {
        setOutcome({ kind: "uncertain" });
      } else {
        const refusals = Array.isArray(e.body.refusals) ? (e.body.refusals as { code: string; message: string }[]) : [];
        setOutcome({ kind: "refused", code: e.code, message: APPROVE_REFUSALS[e.code] ?? e.message, refusals,
                     payload: e.body.payload as BusinessPayload | undefined });
        request.current = null;
        setConfirming(false);
      }
    } finally {
      setSending(false);
      void store.load();
    }
  }

  function approve() {
    const p = state.approval;
    if (!p?.revision || !p.report || !p.payload_sha256) return;
    const body = { revision: p.revision.number, report_id: p.report.id, payload_sha256: p.payload_sha256 };
    const key = `${body.revision}|${body.report_id}|${body.payload_sha256}`;
    if (!request.current || request.current.key !== key) request.current = { key, id: newRequestId() };
    void send({ ...body, client_request_id: request.current.id });
  }

  function retry() {
    const r = request.current;
    if (!r) return;
    const [revision, report, sha] = r.key.split("|");
    void send({ revision: Number(revision), report_id: Number(report), payload_sha256: sha!, client_request_id: r.id });
  }

  return (
    <section className="pane approval-pane" aria-labelledby="approval-title">
      <h2 id="approval-title">Approval</h2>
      {preview.revision && (
        <p>Revision {preview.revision.number}
          {preview.report ? ` · validation report ${preview.report.id} (${preview.report.ruleset_version})` : " · not validated yet"}</p>
      )}
      {preview.report && (
        <p className="freshness" data-fresh={existing ? undefined : expires !== null && expires > 0}>
          Facts from {preview.report.facts_source ?? "unknown"} read{" "}
          {observed ? <time dateTime={observed}>{shortTime(observed, true)}</time> : "never"}
          {existing ? "." : expires === null ? "; no freshness window."
            : expires > 0 ? `; fresh for ${duration(expires)} more.`
              : `${observed ? `, ${duration((serverNow() - Date.parse(observed)) / 1000)} ago` : ""}; too old to approve: revalidate.`}
        </p>
      )}
      {preview.payload ? <Payload payload={preview.payload} reference={reference} />
        : <p className="muted">No order can be built yet{preview.unbuildable ? `: ${preview.unbuildable.join("; ")}` : "."}</p>}
      {preview.warnings.length > 0 && (
        <ul className="warnings" aria-label="Warnings">{preview.warnings.map((w, i) => <li key={i}><span className="badge warn">Warning</span> {w.message}</li>)}</ul>
      )}
      {refusals.length > 0 && (
        <div className="refusals">
          <p className="label">Approve is off because</p>
          <ul id={whyListed ? "approve-why" : undefined} aria-label="Why approval is not available">
            {refusals.map((r, i) => <li key={i}><span className="badge block">{r.code}</span> {r.message}</li>)}
          </ul>
        </div>
      )}

      {existing && (
        <div className="approved" role="status" data-status={existing.intent.status}>
          <p><strong>Approved</strong> revision {existing.approval.revision} by {existing.approval.approved_by}
            {existing.replayed ? " (this request was already recorded)" : ""}.</p>
          <p>Submission intent <code className="hash">{existing.intent.external_ref}</code>:{" "}
            <span className="badge info status-chip" data-status={existing.intent.status}>{intentStatus(existing.intent.status)}</span>
            {existing.job ? ` · job ${existing.job.state}` : ""}</p>
          <Hash label="Payload SHA-256" value={existing.approval.payload_sha256} testId="approved-hash" />
          <Hash label="Command SHA-256, as sent to the ERP with traceability" value={existing.approval.command_sha256} testId="command-hash" />
          <Hash label="Idempotency key" value={existing.intent.idempotency_key} />
        </div>
      )}

      {outcome?.kind === "uncertain" && (
        <div className="conflict uncertain" role="alert">
          <p>The approval could not be confirmed: the answer was lost. Retrying sends the same request, which is safe:
            the server returns the approval if it was recorded.</p>
          <button type="button" disabled={sending} onClick={retry}>Retry the same approval</button>
        </div>
      )}
      {outcome?.kind === "refused" && (
        <div className="conflict error" role="alert">
          <p><strong>Not approved ({outcome.code}).</strong> {outcome.message}</p>
          {outcome.refusals.length > 0 && <ul>{outcome.refusals.map((r, i) => <li key={i}>{r.code}: {r.message}</li>)}</ul>}
          {outcome.payload && (<><p>The order Harbor would send now:</p><Payload payload={outcome.payload} reference={reference} /></>)}
        </div>
      )}

      {!existing && capabilities.includes("case.approve") && (
        confirming ? (
          <div className="confirm">
            <p className="confirm-head">This exact order will be sent to the ERP: revision {preview.revision?.number}, report {preview.report?.id}.</p>
            <Hash label="Payload SHA-256" value={preview.payload_sha256 ?? ""} testId="confirm-hash" />
            <button type="button" className="primary" disabled={!gate.enabled || sending} onClick={approve}>
              {sending ? "Approving..." : "Confirm approval"}
            </button>
            <button type="button" onClick={() => setConfirming(false)}>Cancel</button>
          </div>
        ) : (
          <>
            <button type="button" className="primary" disabled={!gate.enabled || sending || outcome?.kind === "uncertain"}
                    aria-describedby="approve-why" onClick={() => setConfirming(true)}>Approve</button>
            {!whyListed && <p id="approve-why" className={gate.enabled ? "ready" : "muted"}>{gate.why ?? "Ready to approve."}</p>}
          </>
        )
      )}
    </section>
  );
}
