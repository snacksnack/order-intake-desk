// The viewer on pdf.js's one shared worker port (RC1-770): a document is never opened while the previous one is still
// closing (pdf.js refuses that, and the throw took the whole screen down), a pdf.js failure is shown as such, and a
// parent's re-render does not repaint the page.
import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { deferred } from "../test/fixtures";
import { PdfView } from "./PdfView";

const pdfjs = vi.hoisted(() => ({ getDocument: vi.fn(), GlobalWorkerOptions: {} as Record<string, unknown>,
                                  AnnotationMode: { DISABLE: 0 } }));
vi.mock("pdfjs-dist", () => pdfjs);

function fakePage() {
  const render = vi.fn(() => ({ promise: Promise.resolve(), cancel: vi.fn() }));
  return { render, getViewport: () => ({ width: 612, height: 792 }), view: [0, 0, 612, 792] };
}

function fakeTask(page = fakePage(), destroy = () => Promise.resolve()) {
  const doc = { numPages: 1, getPage: vi.fn(async () => page) };
  return { promise: Promise.resolve(doc), destroy: vi.fn(destroy), page };
}

const flush = () => act(async () => { for (let i = 0; i < 5; i++) await Promise.resolve(); });

beforeEach(() => {
  pdfjs.getDocument.mockReset();
  vi.stubGlobal("Worker", class { constructor(public url: unknown) {} });
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe("PdfView", () => {
  it("opens the next document only after the previous one has closed", async () => {
    const closing = deferred<void>();
    const first = fakeTask(fakePage(), () => closing.promise);
    const second = fakeTask();
    pdfjs.getDocument.mockReturnValueOnce(first).mockReturnValueOnce(second);
    const { rerender } = render(<PdfView bytes={new ArrayBuffer(8)} page={1} boxes={[]} />);
    await flush();
    expect(pdfjs.getDocument).toHaveBeenCalledTimes(1);
    rerender(<PdfView bytes={new ArrayBuffer(8)} page={1} boxes={[]} />);   // new bytes: close, then open
    await flush();
    expect(first.destroy).toHaveBeenCalledTimes(1);
    expect(pdfjs.getDocument).toHaveBeenCalledTimes(1);                     // still closing: not yet
    closing.resolve();
    await flush();
    expect(pdfjs.getDocument).toHaveBeenCalledTimes(2);
    expect(document.querySelector(".pdf-page")).toHaveAttribute("data-painted", "true");
  });

  it("shows a pdf.js refusal as an error instead of throwing", async () => {
    pdfjs.getDocument.mockImplementationOnce(() => { throw new Error("PDFWorker.create - the worker is being destroyed."); });
    const onError = vi.fn();
    render(<PdfView bytes={new ArrayBuffer(8)} page={1} boxes={[]} onError={onError} />);
    await flush();
    expect(onError).toHaveBeenCalledWith("This PDF could not be displayed.");
    expect(screen.getByRole("img", { name: "Page 1 of the original" })).toBeInTheDocument();
  });

  it("does not repaint when only the parent re-renders", async () => {
    const task = fakeTask();
    pdfjs.getDocument.mockReturnValueOnce(task);
    const bytes = new ArrayBuffer(8);
    const { rerender } = render(<PdfView bytes={bytes} page={1} boxes={[]} onError={() => {}} />);
    await flush();
    expect(task.page.render).toHaveBeenCalledTimes(1);
    rerender(<PdfView bytes={bytes} page={1} boxes={[]} onError={() => {}} />);   // a new callback, same page
    await flush();
    expect(task.page.render).toHaveBeenCalledTimes(1);
    expect(document.querySelector(".pdf-page")).toHaveAttribute("data-painted", "true");
  });
});
