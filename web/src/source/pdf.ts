// pdf.js under the screen's CSP (ADR 0026). The worker is created here, through the one Trusted Types policy the CSP
// allows, which accepts exactly the bundled worker URL; pdf.js receives the port and never builds a worker itself.
// No eval, no XFA, no annotation or text layer: pages are painted to a canvas, and boxes come from the parse.
import * as pdfjs from "pdfjs-dist";
import type { PDFDocumentLoadingTask } from "pdfjs-dist";
import workerAsset from "pdfjs-dist/build/pdf.worker.min.mjs?url";

declare const __PDFJS_FONT_PREFIX__: string;

export const WORKER_POLICY = "harbor-pdf-worker";

interface TrustedTypePolicyLike {
  createScriptURL(input: string): unknown;
}
interface TrustedTypesLike {
  createPolicy(name: string, rules: { createScriptURL: (input: string) => string }): TrustedTypePolicyLike;
}

let port: Worker | null = null;

export function workerUrl(): string {
  return new URL(workerAsset, window.location.origin).href;
}

function workerPort(): Worker {
  if (port) return port;
  const expected = workerUrl();
  const tt = (globalThis as { trustedTypes?: TrustedTypesLike }).trustedTypes;
  let src: unknown = expected;
  if (tt) {
    const policy = tt.createPolicy(WORKER_POLICY, {
      createScriptURL: (input: string) => {
        if (input !== expected) throw new TypeError("Refused: not the bundled PDF worker.");
        return input;
      },
    });
    src = policy.createScriptURL(expected);
  }
  port = new Worker(src as string, { type: "module" });
  pdfjs.GlobalWorkerOptions.workerPort = port;
  return port;
}

// Every document shares the one worker port, and pdf.js refuses a new document on a port while an earlier one is still
// being destroyed (RC1-770). Closing goes through closePdf, and loadPdf opens only once every close has finished.
let closing: Promise<unknown> = Promise.resolve();

export function closePdf(task: PDFDocumentLoadingTask): void {
  closing = Promise.all([closing, task.destroy().catch(() => {})]);
}

export async function loadPdf(bytes: ArrayBuffer): Promise<PDFDocumentLoadingTask> {
  for (let wait = closing; ; wait = closing) {
    await wait;
    if (wait === closing) break;    // nothing started closing meanwhile
  }
  workerPort();
  // pdf.js transfers the buffer to its worker; give it a copy so the cached bytes stay usable. pdf.js 6 has no eval
  // path to switch off (its build contains no eval or new Function; checked when upgrading).
  return pdfjs.getDocument({
    data: new Uint8Array(bytes.slice(0)),
    enableXfa: false,
    standardFontDataUrl: __PDFJS_FONT_PREFIX__,
    useSystemFonts: false,
  });
}

/** A parse bbox (pdfplumber: points from the page's top-left) as a CSS box on a viewport of `scale`. */
export function cssBox(bbox: readonly number[], view: readonly number[], scale: number) {
  const [x0 = 0, top = 0, x1 = 0, bottom = 0] = bbox;
  const left = view[0] ?? 0;
  const ceil = view[1] ?? 0;
  return { left: (x0 - left) * scale, top: (top - ceil) * scale, width: (x1 - x0) * scale,
           height: (bottom - top) * scale };
}
