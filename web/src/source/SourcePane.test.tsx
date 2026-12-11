// Document text is rendered as text, and an unresolved reference is labeled, never shown as confirmed.
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { deferred, fx } from "../test/fixtures";
import { SourcePane, TextView } from "./SourcePane";

vi.mock("./PdfView", () => ({ PdfView: () => null }));

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

const HOSTILE = '<img src=x onerror="window.hacked=1"><script>window.hacked=2</script>';

describe("SourcePane", () => {
  it("renders hostile segment text as text", () => {
    const evidence = fx.evidenceR1();
    const ref = evidence.references.find((r) => r.status === "resolved")!;
    evidence.segments[ref.location!]!.text = HOSTILE;
    ref.quote = "<img";
    const { container } = render(<SourcePane caseId="c1" evidence={evidence} sources={fx.sources()} refs={[ref]}
                                             selectionLabel="x" pick={null} openRequest={0} />);
    expect(container.querySelector("img, script")).toBeNull();
    expect(container.textContent).toContain('onerror="window.hacked=1"');
    expect((window as unknown as { hacked?: number }).hacked).toBeUndefined();
  });

  it("labels an unresolved reference with its reason and does not call it source-confirmed", () => {
    const evidence = fx.evidenceR1();
    const ref = { ...evidence.references[0]!, status: "unresolved", reason: "QUOTE_NOT_IN_SEGMENT" };
    render(<SourcePane caseId="c1" evidence={evidence} sources={fx.sources()} refs={[ref as never]}
                       selectionLabel="x" pick={null} openRequest={0} />);
    expect(screen.getByText("Not source-confirmed: QUOTE_NOT_IN_SEGMENT")).toBeInTheDocument();
    expect(screen.queryByText("Source-confirmed")).toBeNull();
  });

  it("marks pasted text by code-point offsets, refusing offsets that do not reproduce the segment", () => {
    const text = "PO 😀 ABC-1\nQty 3";
    const bytes = new TextEncoder().encode(text).buffer as ArrayBuffer;
    const seg = (start: number, end: number, t: string) =>
      ({ artifact: "a", segment: "s", text: t, locator: { start, end } }) as never;
    const { container, rerender } = render(<TextView bytes={bytes} marks={[seg(5, 10, "ABC-1")]} />);
    expect(container.querySelector("mark")?.textContent).toBe("ABC-1");
    rerender(<TextView bytes={bytes} marks={[seg(6, 11, "ABC-1")]} />);   // UTF-16 offsets would be off by one
    expect(container.querySelector("mark")).toBeNull();
    expect(screen.getByText(/Some offsets did not match/)).toBeInTheDocument();
  });

  it("joins a download in flight instead of minting a second link for the same original (RC1-770)", () => {
    const pending = deferred<Response>();
    const fetch = vi.fn(() => pending.promise);
    vi.stubGlobal("fetch", fetch);
    const evidence = fx.evidenceR1();
    const props = { caseId: "c1", evidence, sources: fx.sources(), refs: evidence.references, selectionLabel: "x",
                    pick: null };
    const { rerender } = render(<SourcePane {...props} openRequest={1} />);
    expect(fetch).toHaveBeenCalledTimes(1);                       // the link for the first click
    rerender(<SourcePane {...props} openRequest={2} />);          // a second click while it downloads
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "Opening..." })).toBeDisabled();
  });
});
