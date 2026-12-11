// Compare a line's candidate products (PRD 6.2) without touching the correction tray: choosing one adds a selection
// to the tray; closing changes nothing.
import { useState } from "react";
import type { CaseView, ReferenceDisplay } from "../api/types";

interface Props {
  view: CaseView;
  reference: ReferenceDisplay | null;
  line: number;
  canCorrect: boolean;
  onChoose: (sku: string, override: boolean) => void;
  onClose: () => void;
}

export function CandidatePanel({ view, reference, line, canCorrect, onChoose, onClose }: Props) {
  const res = view.revision?.resolution.lines.find((l) => l.line === line);
  const [search, setSearch] = useState("");
  const candidates = res?.candidates ?? [];
  const others = search.trim().length >= 2 ? (reference?.products ?? []).filter((p) => p.status === "active"
    && !candidates.some((c) => c.id === p.sku)
    && `${p.sku} ${p.description}`.toLowerCase().includes(search.trim().toLowerCase())).slice(0, 20) : [];
  return (
    <section className="candidates" aria-labelledby="cand-title">
      <h3 id="cand-title">Candidates for line {line}</h3>
      <table>
        <thead><tr><th scope="col">SKU</th><th scope="col">Description</th><th scope="col">Units</th><th scope="col" /></tr></thead>
        <tbody>
          {candidates.map((c) => {
            const p = reference?.products.find((x) => x.sku === c.id);
            return (
              <tr key={c.id}>
                <td>{c.id}</td><td>{p?.description ?? "Unknown product"}</td>
                <td>{p?.units.map((u) => `${u.unit} (${u.base_units} ${p.base_unit})`).join(", ")}</td>
                <td>{canCorrect && <button type="button" onClick={() => onChoose(c.id, false)}>Use {c.id}</button>}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
      {canCorrect && (
        <div>
          <label>Override with another active product <input value={search} onChange={(e) => setSearch(e.target.value)} /></label>
          <ul>{others.map((p) => (
            <li key={p.sku}>{p.sku} {p.description} <button type="button" onClick={() => onChoose(p.sku, true)}>Override with {p.sku}</button></li>
          ))}</ul>
        </div>
      )}
      <button type="button" onClick={onClose}>Close</button>
    </section>
  );
}
