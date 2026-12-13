// The review desk for one case (PRD 6.2): source, normalized order and blockers side by side (labeled tabs on narrow
// screens, with a persistent blocker count), the correction tray, and the approval panel.
import { useCallback, useEffect, useMemo, useState, useSyncExternalStore } from "react";
import { api } from "../api/endpoints";
import type { Blocker, EvidenceQuote, Me } from "../api/types";
import { SourcePane } from "../source/SourcePane";
import { CaseStore, type Fetchers } from "../state/caseStore";
import { ApprovalPanel } from "./ApprovalPanel";
import { BlockersPane } from "./BlockersPane";
import { CandidatePanel } from "./CandidatePanel";
import { DraftPane } from "./DraftPane";
import { FIELD_NAMES, type Target, instructionAdd, refsFor, removalOf } from "./model";
import { StatusBar } from "./StatusBar";
import { Tray } from "./Tray";
import { type TrayItem, acceptanceFor, newId } from "./trayModel";

const TABS = ["source", "order", "blockers"] as const;

export function CaseScreen({ caseId, me, fetchers = api as Fetchers }: { caseId: string; me: Me; fetchers?: Fetchers }) {
  const store = useMemo(() => new CaseStore(fetchers, caseId), [fetchers, caseId]);
  useEffect(() => {
    void store.load();
    return () => store.dispose();
  }, [store]);
  const state = useSyncExternalStore(store.subscribe, store.getSnapshot);
  const caps = me.capabilities;
  const canCorrect = caps.includes("case.correct");
  const [selected, setSelected] = useState<Target | null>(null);
  const [openRequest, setOpenRequest] = useState(0);
  const [items, setItems] = useState<TrayItem[]>([]);
  const [picking, setPicking] = useState<string | null>(null);
  const [comparing, setComparing] = useState<number | null>(null);
  const [tab, setTab] = useState<(typeof TABS)[number]>("order");
  const [announce, setAnnounce] = useState("");

  const select = useCallback((t: Target) => {
    setSelected(t);
    setOpenRequest((n) => n + 1);   // a click: one link, if the original is not already held
  }, []);

  const view = state.view;
  // A refresh can remove the line a control was open for (another reviewer saved a removal): close what no longer
  // applies. Prepared tray items stay, held back by the tray until the reviewer removes them.
  useEffect(() => {
    if (!view) return;
    if (comparing !== null && removalOf(view, comparing)) setComparing(null);
    if (selected?.kind === "field" && removalOf(view, selected.line)) setSelected(null);
    const pickingLine = items.find((i) => i.id === picking)?.line ?? null;
    if (picking !== null && removalOf(view, pickingLine)) setPicking(null);
  }, [view, comparing, selected, items, picking]);
  const refs = view && selected ? refsFor(view, state.evidence, selected) : [];
  const label = !selected ? null : selected.kind === "field"
    ? `${FIELD_NAMES[selected.field] ?? selected.field}${selected.line === null ? "" : ` on line ${selected.line}`}`
    : `Exception ${view?.blockers.find((b) => b.key === selected.key)?.code ?? ""}`;
  const pickingItem = items.find((i) => i.id === picking) ?? null;

  const add = (item: Omit<TrayItem, "id">) => setItems((prev) => [...prev, { ...item, id: newId() }]);
  const fix = (line: number | null, field: string, value: string | null = "") => {
    const basis = view && instructionAdd(view, line) ? "instruction" : "transcription";
    add({ kind: "set_field", line, field, value, basis, reason: "", evidence: [] });
    select({ kind: "field", line, field });
  };
  const remedy = (b: Blocker, r: string) => {
    const [kind, field, value] = r.split(":");
    const line = b.line ?? null;
    if (kind === "set_field") fix(line, field ?? b.field ?? "quantity", value === "null" ? null : "");
    else if (kind === "accept_authoritative_price" && line !== null && view) {
      const bound = acceptanceFor(view, line);
      if (bound) add({ kind: "accept_authoritative_price", line, ...bound, reason: "", evidence: [] });
    } else if (kind === "select_product" && line !== null) setComparing(line);
    else if (kind === "select_customer" || kind === "select_address") {
      add({ kind, line: null, reason: "", evidence: [] } as Omit<TrayItem, "id">);
    }
  };

  if (state.notFound) return <main><p role="alert">No such case.</p></main>;
  if (!view) return <main><p role="status">{state.error ?? "Loading the case..."}</p></main>;

  return (
    <main className="case-screen" data-revision={view.revision?.number ?? ""} data-refreshing={state.refreshing}>
      <StatusBar caseId={caseId} state={state} store={store} canRevalidate={caps.includes("case.revalidate")} />
      {state.error && <p role="alert" className="badge block">{state.error}</p>}
      <div className="sr-only" role="status" aria-live="polite">{announce}</div>
      <div className="tabs" role="tablist" aria-label="Review panes">
        {TABS.map((t) => (
          <button key={t} type="button" role="tab" aria-selected={tab === t} onClick={() => setTab(t)}>
            {t === "source" ? "Source" : t === "order" ? "Order" : `Blockers (${view.blockers.length})`}
          </button>
        ))}
      </div>
      <div className="panes" data-tab={tab}>
        <SourcePane caseId={caseId} evidence={state.evidence} sources={state.sources} refs={refs}
                    selectionLabel={label} openRequest={openRequest}
                    pick={pickingItem ? {
                      transcription: pickingItem.kind === "set_field" && pickingItem.basis === "transcription",
                      picked: pickingItem.evidence.find((e): e is EvidenceQuote => "quote" in e) ?? null,
                      onPick: (q) => setItems((prev) => prev.map((it) => (it.id === pickingItem.id
                        ? { ...it, evidence: [...it.evidence.filter((e) => !("quote" in e) || e.segment !== q.segment), q] } : it))),
                    } : null} />
        <div className="pane-stack">
          <DraftPane view={view} evidence={state.evidence} reference={state.reference} selected={selected}
                     canCorrect={canCorrect} onSelect={select} onFix={fix} onCompare={setComparing} />
          {comparing !== null && (
            <CandidatePanel view={view} reference={state.reference} line={comparing} canCorrect={canCorrect}
                            onChoose={(sku, override) => {
                              add({ kind: "select_product", line: comparing, sku, override, reason: "", evidence: [] });
                              setComparing(null);
                            }}
                            onClose={() => setComparing(null)} />
          )}
          {canCorrect && (
            <Tray caseId={caseId} view={view} refreshing={state.refreshing} reference={state.reference} store={store} items={items} setItems={setItems} picking={picking}
                  onPick={(id) => { setPicking(id); if (id) setOpenRequest((n) => n + 1); }}
                  onSaved={setAnnounce} />
          )}
        </div>
        <div className="pane-stack">
          <BlockersPane view={view} selected={selected} canCorrect={canCorrect}
                        canRevalidate={caps.includes("case.revalidate")} onSelect={select} onRemedy={remedy} />
          <ApprovalPanel caseId={caseId} state={state} store={store} capabilities={caps} reference={state.reference} />
        </div>
      </div>
    </main>
  );
}
