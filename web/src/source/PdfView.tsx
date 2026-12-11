// One PDF page painted to a canvas, with boxes from the parse on top. The boxes are the only interactive part:
// highlighted evidence, and (when picking transcription evidence) every segment of this page as a button.
import { useEffect, useRef, useState } from "react";
import type { PDFDocumentLoadingTask, PDFDocumentProxy } from "pdfjs-dist";
import { AnnotationMode } from "pdfjs-dist";
import { closePdf, cssBox, loadPdf } from "./pdf";

export interface PageBox {
  id: string;           // segment id
  bbox: number[];
  label: string;        // accessible name: the segment text
  tone: "evidence" | "pickable" | "picked";
}

interface Props {
  bytes: ArrayBuffer;
  page: number;
  boxes: PageBox[];
  scale?: number;
  onPick?: (segmentId: string) => void;
  onPages?: (pages: number) => void;
  onError?: (message: string) => void;
}

export function PdfView({ bytes, page, boxes, scale = 1.5, onPick, onPages, onError }: Props) {
  const canvas = useRef<HTMLCanvasElement>(null);
  const [doc, setDoc] = useState<PDFDocumentProxy | null>(null);
  const [view, setView] = useState<number[] | null>(null);
  const [painted, setPainted] = useState(false);
  // The parent passes new callbacks on every render; reading them through a ref keeps a re-render from repainting
  // the page (RC1-770: every store refresh cancelled and restarted the paint).
  const onErrorRef = useRef(onError);
  useEffect(() => {
    onErrorRef.current = onError;
  });

  useEffect(() => {
    let live = true;
    let task: PDFDocumentLoadingTask | null = null;
    setDoc(null);
    (async () => {
      try {
        task = await loadPdf(bytes);
        if (!live) {
          closePdf(task);
          return;
        }
        const d = await task.promise;
        if (!live) return;
        setDoc(d);
        onPages?.(d.numPages);
      } catch {
        if (live) onErrorRef.current?.("This PDF could not be displayed.");
      }
    })();
    return () => {
      live = false;
      if (task) closePdf(task);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [bytes]);

  useEffect(() => {
    if (!doc || !canvas.current) return;
    let live = true;
    let cancel: (() => void) | null = null;
    setPainted(false);
    doc.getPage(page).then((p) => {
      if (!live || !canvas.current) return;
      const viewport = p.getViewport({ scale });
      const ratio = window.devicePixelRatio || 1;
      const c = canvas.current;
      c.width = Math.floor(viewport.width * ratio);
      c.height = Math.floor(viewport.height * ratio);
      c.style.width = `${viewport.width}px`;
      c.style.height = `${viewport.height}px`;
      const task = p.render({ canvas: c, viewport, annotationMode: AnnotationMode.DISABLE,
                              transform: ratio === 1 ? undefined : [ratio, 0, 0, ratio, 0, 0] });
      cancel = () => task.cancel();
      task.promise.then(() => {
        if (!live) return;
        setView([...p.view]);
        setPainted(true);
      }, (e: Error) => {
        if (live && e?.name !== "RenderingCancelledException") onErrorRef.current?.("This page could not be displayed.");
      });
    }, () => live && onErrorRef.current?.("This page could not be displayed."));
    return () => {
      live = false;
      cancel?.();
    };
  }, [doc, page, scale]);

  return (
    <div className="pdf-page" data-painted={painted ? "true" : "false"} data-page={page}>
      <canvas ref={canvas} aria-label={`Page ${page} of the original`} role="img" />
      {view && boxes.map((b) => {
        const box = cssBox(b.bbox, view, scale);
        const style = { left: `${box.left}px`, top: `${box.top}px`, width: `${box.width}px`, height: `${box.height}px` };
        return b.tone === "pickable" && onPick ? (
          <button key={b.id} type="button" className={`pdf-box ${b.tone}`} style={style} data-segment={b.id}
                  aria-label={`Use segment: ${b.label}`} title={b.label} onClick={() => onPick(b.id)} />
        ) : (
          <div key={b.id} className={`pdf-box ${b.tone}`} style={style} data-segment={b.id} aria-hidden="true" />
        );
      })}
    </div>
  );
}
