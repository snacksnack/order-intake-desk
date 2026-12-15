// The source pane: the original behind a field or exception, with its evidence located (PRD 6.2, ADR 0026).
// - PDF: the page, with a box on each resolved reference (pdf.js; geometry from the parse).
// - Pasted text: the original's text with each resolved segment marked by its code-point offsets.
// - Anything else (.xlsx, .eml until RC1-755) or no bytes yet: the exact page or cell and the segment's text with the
//   quote marked. This is also the fallback whenever a geometric highlight cannot be placed.
// An unresolved reference is never highlighted and never shown as source-confirmed (IN-06).
// All document text is rendered as React text nodes.
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiError } from "../api/http";
import type {
  EvidenceQuote, EvidenceReference, EvidenceResponse, EvidenceSegment, Locator, Source, SourcesResponse,
} from "../api/types";
import { OriginalError, openOriginal } from "./originals";
import { PdfView, type PageBox } from "./PdfView";

export interface PickMode {
  transcription: boolean;      // own originals only
  picked: EvidenceQuote | null;
  onPick: (quote: EvidenceQuote) => void;
}

interface Props {
  caseId: string;
  evidence: EvidenceResponse | null;
  sources: SourcesResponse | null;
  refs: EvidenceReference[];
  selectionLabel: string | null;
  pick: PickMode | null;
  /** Bumped by each user click that asks for the original, so a link is minted per click and never in bulk. */
  openRequest: number;
}

type Load =
  | { state: "idle" }
  | { state: "loading"; sha: string }
  | { state: "ready"; sha: string; bytes: ArrayBuffer }
  | { state: "error"; sha: string; message: string; retryAt: number | null };

export function where(loc: Locator): string {
  if (loc.page !== undefined) return `Page ${loc.page}${loc.line !== undefined ? `, line ${loc.line}` : ""}`;
  if (loc.sheet !== undefined) return `Sheet ${loc.sheet}, cell ${loc.cell ?? "?"}`;
  if (loc.header !== undefined) return `Header ${loc.header}`;
  if (loc.line !== undefined) return `${loc.part === "body" ? "Body line" : "Line"} ${loc.line}`;
  return "Location not recorded";
}

/** Segment text with the quote marked, as text nodes. No mark when the quote is not found verbatim. */
export function QuoteText({ text, quote }: { text: string; quote: string | null }) {
  const at = quote ? text.indexOf(quote) : -1;
  if (!quote || at < 0) return <span className="seg-text">{text}</span>;
  return (
    <span className="seg-text">
      {text.slice(0, at)}<mark>{quote}</mark>{text.slice(at + quote.length)}
    </span>
  );
}

function ReferenceList({ refs, segments }: { refs: EvidenceReference[]; segments: Record<string, EvidenceSegment> }) {
  if (!refs.length) return <p className="muted no-refs">No source reference for this item.</p>;
  return (
    <ul className="ref-list" aria-label="Evidence">
      {refs.map((r, i) => {
        const seg = r.location ? segments[r.location] : undefined;
        const ok = r.status === "resolved";
        return (
          <li key={`${r.path}-${i}`} className={ok ? "ref resolved" : "ref unresolved"} data-status={r.status}>
            <div className="ref-head">
              <span className={ok ? "badge info" : "badge block"}>
                {ok ? "Source-confirmed" : `Not source-confirmed: ${r.reason ?? "UNRESOLVED"}`}
              </span>
              {seg && <span className="muted"> {where(seg.locator)}</span>}
              {r.provenance === "inherited" && <span className="muted"> (granted by an amendment)</span>}
            </div>
            {ok && seg ? <QuoteText text={seg.text} quote={r.quote} />
              : <p className="unverified-quote">Cited text (not verified): <span>{r.quote ?? "(none)"}</span></p>}
          </li>
        );
      })}
    </ul>
  );
}

function codePoints(text: string): string[] {
  return Array.from(text);
}

/** The pasted original as text, each resolved segment marked if its offsets reproduce the segment's text. */
export function TextView({ bytes, marks }: { bytes: ArrayBuffer; marks: EvidenceSegment[] }) {
  const { lines, verified } = useMemo(() => {
    const chars = codePoints(new TextDecoder("utf-8").decode(bytes));
    const ranges: [number, number][] = [];
    let ok = true;
    for (const m of marks) {
      const { start, end } = m.locator;
      if (start === undefined || end === undefined || chars.slice(start, end).join("") !== m.text) {
        ok = false;
        continue;
      }
      ranges.push([start, end]);
    }
    const out: { text: string; marked: boolean }[][] = [[]];
    let i = 0;
    const isMarked = (k: number) => ranges.some(([a, b]) => k >= a && k < b);
    while (i < chars.length) {
      const marked = isMarked(i);
      let j = i;
      let run = "";
      while (j < chars.length && isMarked(j) === marked && chars[j] !== "\n") {
        run += chars[j];
        j += 1;
      }
      if (run) out[out.length - 1]!.push({ text: run, marked });
      if (j < chars.length && chars[j] === "\n") {
        out.push([]);
        j += 1;
      }
      i = j;
    }
    return { lines: out, verified: ok };
  }, [bytes, marks]);
  return (
    <div className="text-original">
      {!verified && <p className="badge warn">Some offsets did not match this original; see the quotes below.</p>}
      <pre>{lines.map((runs, n) => (
        <span key={n} className="text-line">
          {runs.map((r, k) => (r.marked ? <mark key={k}>{r.text}</mark> : <span key={k}>{r.text}</span>))}
          {"\n"}
        </span>
      ))}</pre>
    </div>
  );
}

function PickList({ source, pick }: { source: Source; pick: PickMode }) {
  return (
    <ul className="pick-list" aria-label="Segments of this original">
      {source.segments.map((s) => (
        <li key={s.id}>
          <button type="button" aria-pressed={pick.picked?.segment === s.id}
                  onClick={() => pick.onPick({ artifact: source.sha256, segment: s.id, quote: s.text })}>
            <span className="muted">{where(s.locator)}:</span> <span>{s.text}</span>
          </button>
        </li>
      ))}
    </ul>
  );
}

export function SourcePane({ caseId, evidence, sources, refs, selectionLabel, pick, openRequest }: Props) {
  const segments = evidence?.segments ?? {};
  const resolved = refs.filter((r) => r.status === "resolved" && r.location && segments[r.location]);
  const pickable = (sources?.sources ?? []).filter((s) => !pick || !pick.transcription || s.transcription_allowed);
  const fallbackSha = evidence?.artifacts.find((a) => a.via === "own")?.sha256 ?? null;
  const [chosen, setChosen] = useState<string | null>(null);
  const pickSha = pickable.find((s) => s.sha256 === chosen)?.sha256 ?? pickable[0]?.sha256 ?? null;
  const sha = pick ? pickSha : (resolved[0] && segments[resolved[0].location!]?.artifact) || fallbackSha;
  const artifact = evidence?.artifacts.find((a) => a.sha256 === sha) ?? null;
  const source = sources?.sources.find((s) => s.sha256 === sha) ?? null;
  const kind = source?.kind ?? (artifact?.media_type === "application/pdf" ? "pdf"
    : artifact?.media_type.startsWith("text/plain") ? "text" : "other");

  const [load, setLoad] = useState<Load>({ state: "idle" });
  const [page, setPage] = useState(1);
  const [pages, setPages] = useState<number | null>(artifact?.pages ?? null);
  const [now, setNow] = useState(Date.now());
  const lastRequest = useRef(0);

  const open = useCallback(async (target: string) => {
    setLoad({ state: "loading", sha: target });
    try {
      const bytes = await openOriginal(caseId, target);
      setLoad({ state: "ready", sha: target, bytes });
    } catch (e) {
      if (e instanceof ApiError && e.status === 429) {
        setLoad({ state: "error", sha: target, retryAt: Date.now() + (e.retryAfter ?? 60) * 1000,
                  message: "Too many originals opened in the last minute." });
      } else if (e instanceof OriginalError || e instanceof ApiError) {
        setLoad({ state: "error", sha: target, message: e.message, retryAt: null });
      } else {
        setLoad({ state: "error", sha: target, message: "The original could not be opened.", retryAt: null });
      }
    }
  }, [caseId]);

  // One mint per click: only a new open request (a click on a field, an exception or "Open original") fetches. A click
  // while this original is already downloading joins that download (RC1-770: a second copy of the bytes replaced the
  // first mid-open).
  useEffect(() => {
    if (!sha || openRequest === lastRequest.current) return;
    lastRequest.current = openRequest;
    if ((load.state === "ready" || load.state === "loading") && load.sha === sha) return;
    if (load.state === "error" && load.retryAt && Date.now() < load.retryAt) return;
    void open(sha);
  }, [openRequest, sha, open, load]);

  useEffect(() => {
    const target = resolved.map((r) => segments[r.location!]?.locator.page).find((p) => p !== undefined);
    if (target) setPage(target);
  }, [refs]);   // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (load.state !== "error" || !load.retryAt) return;
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, [load]);

  const boxes: PageBox[] = [];
  for (const r of resolved) {
    const seg = segments[r.location!]!;
    if (seg.artifact === sha && seg.locator.page === page && seg.locator.bbox) {
      boxes.push({ id: `ev-${seg.segment}`, bbox: seg.locator.bbox, label: seg.text, tone: "evidence" });
    }
  }
  if (pick && source && kind === "pdf") {
    for (const s of source.segments) {
      if (s.locator.page === page && s.locator.bbox) {
        boxes.push({ id: s.id, bbox: s.locator.bbox, label: s.text,
                     tone: pick.picked?.segment === s.id && pick.picked.artifact === source.sha256 ? "picked" : "pickable" });
      }
    }
  }
  const unplaced = resolved.some((r) => {
    const seg = segments[r.location!]!;
    return seg.artifact === sha && kind === "pdf" && !seg.locator.bbox;
  });
  const waiting = load.state === "error" && load.retryAt !== null && now < load.retryAt;
  // Nothing selected, nothing being picked, nothing opened: the pane folds to one line above the order.
  const empty = !selectionLabel && !pick && load.state === "idle";

  return (
    <section className="pane source-pane" aria-labelledby="source-title" data-empty={empty}>
      <h2 id="source-title">Source</h2>
      <p className="muted">{selectionLabel ? `Showing: ${selectionLabel}` : "Select a field or an exception."}</p>
      {pick && (
        <p className="badge info" role="note">
          {pick.transcription ? "Choose the segment of this case's own original that shows the value."
            : "Choose a segment to quote (instructions may also cite originals an amendment granted)."}
        </p>
      )}
      {pick && pickable.length > 1 && (
        <label>Original to quote{" "}
          <select value={pickSha ?? ""} onChange={(e) => setChosen(e.target.value)}>
            {pickable.map((s) => (
              <option key={s.sha256} value={s.sha256}>
                {s.own ? `This case, original ${s.position}` : `Granted by an amendment: case ${s.case_id.slice(0, 8)}, original ${s.position}`}
              </option>
            ))}
          </select>
        </label>
      )}
      {sha && (
        <div className="source-actions">
          <button type="button" disabled={waiting || load.state === "loading"}
                  onClick={() => void open(sha)}>
            {load.state === "loading" ? "Opening..." : "Open original"}
          </button>
          {load.state === "error" && (
            <span role="alert" className="badge block">
              {load.message}{waiting ? ` Try again in ${Math.ceil((load.retryAt! - now) / 1000)} s.` : ""}
            </span>
          )}
        </div>
      )}
      {load.state === "ready" && load.sha === sha && kind === "pdf" && (
        <div className="pdf-wrap">
          {pages !== null && pages > 1 && (
            <div className="pager">
              <button type="button" disabled={page <= 1} onClick={() => setPage(page - 1)}>Previous page</button>
              <span>Page {page} of {pages}</span>
              <button type="button" disabled={page >= pages} onClick={() => setPage(page + 1)}>Next page</button>
            </div>
          )}
          {unplaced && <p className="badge warn">No box for some references: see the page and quote below.</p>}
          <PdfView bytes={load.bytes} page={page} boxes={boxes} onPages={setPages}
                   onPick={pick && source ? (id) => {
                     const seg = source.segments.find((s) => s.id === id);
                     if (seg) pick.onPick({ artifact: source.sha256, segment: seg.id, quote: seg.text });
                   } : undefined}
                   onError={(m) => setLoad({ state: "error", sha: sha!, message: m, retryAt: null })} />
        </div>
      )}
      {load.state === "ready" && load.sha === sha && kind === "text" && (
        <TextView bytes={load.bytes}
                  marks={resolved.map((r) => segments[r.location!]!).filter((s) => s.artifact === sha)} />
      )}
      {pick && source && kind !== "pdf" && <PickList source={source} pick={pick} />}
      {pick && !source && <p className="badge block">No original of this case can back this correction.</p>}
      <ReferenceList refs={refs} segments={segments} />
    </section>
  );
}
