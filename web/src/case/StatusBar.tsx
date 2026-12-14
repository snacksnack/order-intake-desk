// Case status, the revision and report on screen, report freshness, and revalidation (PRD 6.2).
import { useState } from "react";
import { api } from "../api/endpoints";
import { ApiError } from "../api/http";
import { caseStatus, shortTime } from "../format";
import { type CaseState, type CaseStore, pending } from "../state/caseStore";

interface Props {
  caseId: string;
  state: CaseState;
  store: CaseStore;
  canRevalidate: boolean;
}

export function StatusBar({ caseId, state, store, canRevalidate }: Props) {
  const view = state.view!;
  const [message, setMessage] = useState<string | null>(null);
  const busy = pending(view);
  const report = view.validation;

  async function revalidate() {
    const revision = view.revision?.number;
    if (revision === undefined) return;
    setMessage(null);
    store.beginWrite();
    try {
      await api.revalidate(caseId, revision);
    } catch (e) {
      setMessage(e instanceof ApiError
        ? (e.code === "STALE_REVISION" ? `Revision ${revision} is no longer current; the case was refreshed.` : e.message)
        : "Revalidation could not be confirmed; the case was refreshed.");
    } finally {
      void store.load();
    }
  }

  return (
    <div className="status-bar">
      <span className="case-id">Case <code>{view.case_id.slice(0, 8)}</code></span>
      <span className="badge info status-chip" data-status={view.status}>Status: {caseStatus(view.status)}</span>
      <span>Revision {view.revision?.number ?? "none"}</span>
      <span>{report
        ? <>Report {report.report_id}, validated <time dateTime={report.validated_at}>{shortTime(report.validated_at)}</time></>
        : "No report for this revision yet"}</span>
      <span role="status" aria-live="polite" className={busy ? "badge warn" : "sr-only"}>{busy ? "Revalidating" : "Checks complete"}</span>
      {state.refreshing && <span className="muted">Refreshing...</span>}
      {canRevalidate && (
        <button type="button" disabled={busy || state.refreshing || !view.revision} onClick={() => void revalidate()}>
          Revalidate
        </button>
      )}
      {message && <span role="alert" className="badge block">{message}</span>}
    </div>
  );
}
