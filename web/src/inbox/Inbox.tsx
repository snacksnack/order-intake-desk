// The review inbox (RC1-818, ADR 0047; PRD 6.1): the cases a reviewer can open, oldest waiting first. Read-only:
// every action happens on the case screen. Search matches a case ID prefix or part of the PO; filters are the
// case state and, on request, cases from retired datasets (readable, never approvable).
import { useEffect, useRef, useState } from "react";
import { api } from "../api/endpoints";
import { ApiError } from "../api/http";
import type { InboxRow } from "../api/types";
import { caseStatus, shortTime } from "../format";

export const STATES = [
  "received", "extracting", "draft_ready", "technical_hold", "needs_manual", "approved", "submitting",
  "outcome_unknown", "submitted", "submission_hold", "submission_rejected", "rejected", "linked_repeat",
  "linked_closed",
] as const;

const PENDING = new Set(["received", "extracting"]);

export function age(fromIso: string, now: number = Date.now()): string {
  const minutes = Math.max(0, Math.floor((now - Date.parse(fromIso)) / 60000));
  if (minutes < 60) return `${minutes} min`;
  const hours = Math.floor(minutes / 60);
  if (hours < 48) return `${hours} h ${minutes % 60} min`;
  return `${Math.floor(hours / 24)} d ${hours % 24} h`;
}

const when = (iso: string) => <time dateTime={iso} title={new Date(iso).toLocaleString()}>{shortTime(iso)}</time>;

function Customer({ row }: { row: InboxRow }) {
  if (row.customer) return <>{row.customer.name ?? row.customer.id}</>;
  if (row.revision === null && PENDING.has(row.status)) return <span className="muted">Not extracted yet</span>;
  return <span className="badge block">Unresolved</span>;
}

function Po({ row }: { row: InboxRow }) {
  if (row.po) return <>{row.po}</>;
  if (row.revision === null && PENDING.has(row.status)) return <span className="muted">Not extracted yet</span>;
  return <span className="badge block">Missing</span>;
}

export function Inbox({ onOpen }: { onOpen: (id: string) => void }) {
  const [q, setQ] = useState("");
  const [search, setSearch] = useState("");
  const [state, setState] = useState("");
  const [sort, setSort] = useState("oldest");
  const [retired, setRetired] = useState(false);
  const [rows, setRows] = useState<InboxRow[] | null>(null);
  const [next, setNext] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loadingMore, setLoadingMore] = useState(false);
  const generation = useRef(0);

  useEffect(() => {   // search as the reviewer types, once they pause
    const t = setTimeout(() => setSearch(q.trim()), 250);
    return () => clearTimeout(t);
  }, [q]);

  const params = { q: search, state, sort, include_retired: retired };

  useEffect(() => {
    const gen = ++generation.current;
    const controller = new AbortController();
    setRows(null);
    setError(null);
    api.inbox(params, controller.signal).then(({ data }) => {
      if (gen !== generation.current) return;
      setRows(data.cases);
      setNext(data.next_cursor);
    }, (e) => {
      if (gen !== generation.current || (e as Error).name === "AbortError") return;
      setError(e instanceof ApiError ? e.message : "The inbox could not be loaded.");
    });
    return () => controller.abort();
  }, [search, state, sort, retired]);

  async function more() {
    if (!next) return;
    const gen = generation.current;
    setLoadingMore(true);
    try {
      const { data } = await api.inbox({ ...params, cursor: next });
      if (gen !== generation.current) return;
      setRows((prev) => [...(prev ?? []), ...data.cases]);
      setNext(data.next_cursor);
    } catch (e) {
      if (gen === generation.current) setError(e instanceof ApiError ? e.message : "More cases could not be loaded.");
    } finally {
      setLoadingMore(false);
    }
  }

  return (
    <main className="inbox">
      <h2>Review inbox</h2>
      <form className="inbox-filters" role="search" onSubmit={(e) => e.preventDefault()}>
        <label>Search <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Case ID or PO"
                             aria-describedby="inbox-search-help" /></label>
        <span id="inbox-search-help" className="sr-only">A case ID prefix or part of the PO number</span>
        <label>State{" "}
          <select value={state} onChange={(e) => setState(e.target.value)}>
            <option value="">All</option>
            {STATES.map((s) => <option key={s} value={s}>{caseStatus(s)}</option>)}
          </select>
        </label>
        <label>Sort{" "}
          <select value={sort} onChange={(e) => setSort(e.target.value)}>
            <option value="oldest">Oldest waiting first</option>
            <option value="newest">Newest first</option>
          </select>
        </label>
        <label><input type="checkbox" checked={retired} onChange={(e) => setRetired(e.target.checked)} />{" "}
          Include retired datasets</label>
      </form>
      {error && <p role="alert" className="badge block">{error}</p>}
      <p role="status" className="muted">
        {rows === null ? "Loading cases..." : `${rows.length}${next ? "+" : ""} case${rows.length === 1 ? "" : "s"}`}
      </p>
      {rows !== null && rows.length > 0 && (
        <table className="inbox-table">
          <thead>
            <tr>
              <th scope="col">Case</th><th scope="col">Customer</th><th scope="col">PO</th>
              <th scope="col">Received</th><th scope="col" className="num">Age</th><th scope="col">State</th>
              <th scope="col">Blockers</th><th scope="col">Last activity</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.case_id}>
                <td>
                  <a href={`/cases/${r.case_id}`} onClick={(e) => {
                    if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;   // new tab: let the browser
                    e.preventDefault();
                    onOpen(r.case_id);
                  }}><code>{r.case_id.slice(0, 8)}</code></a>
                  {r.dataset.status !== "open" && r.dataset.status !== "unbound" && (
                    <span className="badge warn" title="Readable, never approvable">{r.dataset.status} dataset</span>
                  )}
                </td>
                <td><Customer row={r} /></td>
                <td><Po row={r} /></td>
                <td>{when(r.received_at)}</td>
                <td className="num">{age(r.received_at)}</td>
                <td><span className="badge info status-chip" data-status={r.status}>{caseStatus(r.status)}</span></td>
                <td>{r.blockers > 0 ? <span className="badge block">{r.blockers}</span>
                  : <span className="none">0</span>}</td>
                <td>{when(r.last_activity_at)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {rows !== null && rows.length === 0 && !error && <p>No cases match.</p>}
      {next && <button type="button" disabled={loadingMore} onClick={() => void more()}>
        {loadingMore ? "Loading..." : "Load more"}</button>}
    </main>
  );
}
