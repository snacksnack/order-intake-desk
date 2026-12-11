// Spike: one PDF original with its evidence boxes, to check pdf.js, fonts and overlays under the production CSP.
import { useEffect, useState } from "react";
import { request } from "./api/http";
import { openOriginal } from "./source/originals";
import { PdfView, type PageBox } from "./source/PdfView";

interface Seg { artifact: string; text: string; locator: { page?: number; bbox?: number[] }; segment: string }

export function App() {
  const id = window.location.pathname.match(/^\/cases\/([0-9a-f-]{36})$/)?.[1];
  const [bytes, setBytes] = useState<ArrayBuffer | null>(null);
  const [boxes, setBoxes] = useState<PageBox[]>([]);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    if (!id) return;
    request<{ segments: Record<string, Seg> }>("GET", `/api/cases/${id}/evidence`).then(async ({ data }) => {
      const segs = Object.values(data.segments);
      const first = segs[0];
      if (!first) return;
      setBoxes(segs.filter((s) => s.locator.page === 1 && s.locator.bbox)
        .map((s) => ({ id: s.segment, bbox: s.locator.bbox!, label: s.text, tone: "evidence" as const })));
      setBytes(await openOriginal(id, first.artifact));
    }).catch((e: Error) => setError(e.message));
  }, [id]);
  return (
    <main>
      {error && <p role="alert">{error}</p>}
      {bytes && <PdfView bytes={bytes} page={1} boxes={boxes} onError={setError} />}
    </main>
  );
}
