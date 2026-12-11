// A viewer reads everything and is offered nothing that writes.
import { cleanup, render, screen } from "@testing-library/react";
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
});
