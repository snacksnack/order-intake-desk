// A viewer reads everything and is offered nothing that writes.
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Fetchers } from "../state/caseStore";
import { fx } from "../test/fixtures";
import { CaseScreen } from "./CaseScreen";

vi.mock("../source/PdfView", () => ({ PdfView: () => null }));

const fetchers: Fetchers = {
  case: async () => ({ data: { case: fx.caseBlocked() } }) as never,
  evidence: async () => ({ data: fx.evidenceR1() }) as never,
  approval: async () => ({ data: fx.approvalBlocked() }) as never,
  sources: async () => ({ data: fx.sources() }) as never,
  reference: async () => ({ data: fx.reference() }) as never,
};

afterEach(cleanup);

describe("CaseScreen", () => {
  it("gives a viewer the panes and no write controls", async () => {
    const me = { ...fx.me(), roles: ["viewer"], capabilities: ["case.read"] };
    render(<CaseScreen caseId="c1" me={me} fetchers={fetchers} />);
    expect(await screen.findByText("INVALID_QUANTITY")).toBeInTheDocument();
    for (const name of [/^Approve$/, /^Revalidate$/, /^Correct /, /Save as a new revision/, /Correct Quantity/]) {
      expect(screen.queryByRole("button", { name })).toBeNull();
    }
    expect(screen.getByRole("button", { name: "Item code on line 1: show source" })).toBeInTheDocument();
  });

  it("gives a reviewer the correction controls and a disabled Approve while blocked", async () => {
    render(<CaseScreen caseId="c1" me={fx.me()} fetchers={fetchers} />);
    expect(await screen.findByRole("button", { name: "Correct Quantity on line 2" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Approve" })).toBeDisabled();
    expect(screen.getByText("Missing")).toBeInTheDocument();
  });

  // RC1-769: revision 2 of the line-edit fixture removed line 2 and added line 3, both by instruction.
  it("shows an added line with its basis and a removed line struck through, out of the order", async () => {
    const edited: Fetchers = {
      case: async () => ({ data: { case: fx.caseLineEdits() } }) as never,
      evidence: async () => ({ data: fx.evidenceLineEdits() }) as never,
      approval: async () => ({ data: fx.approvalLineEdits() }) as never,
      sources: async () => ({ data: fx.sources() }) as never,
      reference: async () => ({ data: fx.reference() }) as never,
    };
    const { container } = render(<CaseScreen caseId="c1" me={fx.me()} fetchers={edited} />);
    const added = await screen.findByText("Added: instruction@r2");
    const rows = () => Array.from(container.querySelectorAll(".lines-table tbody tr"));
    expect(rows().map((r) => [r.getAttribute("data-line"), r.getAttribute("data-state")]))
      .toEqual([["1", "extracted"], ["2", "removed"], ["3", "added"]]);

    // The added line: its values, a derived price with nothing to accept, and the usual correction controls.
    const line3 = added.closest("tr")!;
    expect(within(line3 as HTMLElement).getByText("PAP-1002", { selector: ".value-text" })).toBeInTheDocument();
    expect(within(line3 as HTMLElement).getByText("Derived (no quote)")).toBeInTheDocument();
    expect(within(line3 as HTMLElement).getByText(/no quoted price to accept/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Correct Quantity on line 3" })).toBeInTheDocument();

    // The removed line: struck through, attributed, and nothing in it is a control or a focus stop.
    const line2 = container.querySelector("tr[data-line='2']") as HTMLElement;
    expect(within(line2).getByText("Removed: not in order")).toBeInTheDocument();
    expect(within(line2).getByText("PEN-2001").tagName).toBe("DEL");
    expect(within(line2).getByText("Line 2 was removed in revision 2 (instruction, by dev:local).")).toBeInTheDocument();
    expect(within(line2).getByText("Reason: The buyer cancelled the pens.")).toBeInTheDocument();
    expect(within(line2).getByText("Note: Buyer, by phone")).toBeInTheDocument();
    expect(within(line2).queryByText(/^Finding/)).toBeNull();            // an instruction removal has none
    expect(line2.querySelectorAll("button, a, input, select, [tabindex]")).toHaveLength(0);
    expect(screen.queryByRole("button", { name: /on line 2/ })).toBeNull();

    // Counted nowhere: the approval payload and the subtotal are the server's, lines 1 and 3 only.
    const payload = container.querySelector(".approval-pane .payload table") as HTMLElement;
    expect(within(payload).getAllByRole("row").slice(1, -1).map((r) => r.querySelector("td")?.textContent))
      .toEqual(["L1", "L3"]);
    expect(within(payload).queryByText(/PEN-2001/)).toBeNull();
    expect(screen.getAllByText("172.80 USD")).toHaveLength(2);           // order pane and payload
    expect(screen.getByRole("tab", { name: "Blockers (0)" })).toBeInTheDocument();

    // A correction on the instruction-added line is an instruction: the document never stated that line.
    fireEvent.click(screen.getByRole("button", { name: "Correct Quantity on line 3" }));
    expect(screen.getByLabelText("Instruction: the customer asked for this")).toBeChecked();
    expect(screen.getByLabelText("Transcription: the document says this")).toBeDisabled();
  });
});
