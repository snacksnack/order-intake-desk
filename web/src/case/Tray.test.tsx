// Not every 409 is a rebase: a stale revision shows the diff and applies only after review; a frozen case explains
// and offers nothing to apply. The tray survives every refusal.
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { CaseView } from "../api/types";
import type { CaseStore } from "../state/caseStore";
import staleFixture from "../../test-fixtures/error_stale_revision.json";
import frozenFixture from "../../test-fixtures/error_case_frozen.json";
import { fx, json } from "../test/fixtures";
import { Tray } from "./Tray";
import type { TrayItem } from "./trayModel";

const ARTIFACT = fx.sources().sources[0]!.sha256;
const ITEM: TrayItem = {
  id: "t1", kind: "set_field", line: 2, field: "quantity", value: "3", basis: "transcription",
  reason: "The document shows 3 boxes.", evidence: [{ artifact: ARTIFACT, segment: "a1.p1.l7.c3", quote: "3" }],
};

function Harness({ view, refreshing = false }: { view: CaseView; refreshing?: boolean }) {
  const [items, setItems] = useState<TrayItem[]>([ITEM]);
  const store = { beginWrite: vi.fn(), load: vi.fn(async () => {}) } as unknown as CaseStore;
  return <Tray caseId="c1" view={view} refreshing={refreshing} reference={fx.reference()} store={store} items={items}
               setItems={setItems} picking={null} onPick={() => {}} onSaved={() => {}} />;
}

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe("Tray", () => {
  it("shows a stale revision's diff and resubmits to the new revision only after review", async () => {
    const fetch = vi.fn()
      .mockResolvedValueOnce(json(409, staleFixture.body))
      .mockResolvedValueOnce(json(201, { revision: { number: 3 } }));
    vi.stubGlobal("fetch", fetch);
    const { rerender } = render(<Harness view={fx.caseBlocked()} />);
    fireEvent.click(screen.getByRole("button", { name: "Save as a new revision (from revision 1)" }));
    await screen.findByText(/someone saved revision 2 first/);
    expect(screen.getByText("What changed since the revision you corrected")).toBeInTheDocument();
    expect(screen.getAllByRole("listitem").filter((li) => li.classList.contains("tray-item"))).toHaveLength(1);
    const apply = screen.getByRole("button", { name: "Apply to revision 2" });
    expect(apply).toBeDisabled();
    expect(fetch).toHaveBeenCalledTimes(1);

    rerender(<Harness view={fx.casePending()} />);        // the store reloaded: revision 2 is on screen
    fireEvent.click(screen.getByLabelText("I reviewed these changes and my corrections still apply."));
    fireEvent.click(screen.getByRole("button", { name: "Apply to revision 2" }));
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
    expect(JSON.parse(fetch.mock.calls[1]![1].body).revision).toBe(2);
  });

  it("does not apply to revision 2 until the screen shows revision 2 (RC1-770)", async () => {
    const fetch = vi.fn()
      .mockResolvedValueOnce(json(409, staleFixture.body))
      .mockResolvedValueOnce(json(201, { revision: { number: 3 } }));
    vi.stubGlobal("fetch", fetch);
    const { rerender } = render(<Harness view={fx.caseBlocked()} refreshing />);
    fireEvent.click(screen.getByRole("button", { name: "Save as a new revision (from revision 1)" }));
    await screen.findByText(/someone saved revision 2 first/);
    fireEvent.click(screen.getByLabelText("I reviewed these changes and my corrections still apply."));
    // Reviewed, but the reload after the refusal has not landed: revision 1 is still on screen.
    expect(screen.getByRole("button", { name: "Apply to revision 2" })).toBeDisabled();
    expect(screen.getByText("Loading revision 2...")).toBeInTheDocument();
    rerender(<Harness view={fx.casePending()} refreshing />);   // revision 2 arrived, its reads still settling
    expect(screen.getByRole("button", { name: "Apply to revision 2" })).toBeDisabled();
    rerender(<Harness view={fx.casePending()} />);
    fireEvent.click(screen.getByRole("button", { name: "Apply to revision 2" }));
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
    expect(JSON.parse(fetch.mock.calls[1]![1].body).revision).toBe(2);
  });

  it("explains a frozen case and offers nothing to apply", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(json(409, frozenFixture.body)));
    render(<Harness view={fx.caseApproved()} />);
    fireEvent.click(screen.getByRole("button", { name: /Save as a new revision/ }));
    await screen.findByText(/approved and is frozen/);
    expect(screen.queryByRole("button", { name: /Apply to revision/ })).toBeNull();
    expect(screen.getByRole("button", { name: /Save as a new revision/ })).toBeDisabled();
    expect(screen.getByLabelText("New value")).toHaveValue("3");          // kept for reference
  });

  it("will not save a transcription whose quote lacks the value", () => {
    vi.stubGlobal("fetch", vi.fn());
    render(<Harness view={fx.caseBlocked()} />);
    fireEvent.change(screen.getByLabelText("New value"), { target: { value: "4" } });
    expect(screen.getByText("The quote must contain the corrected value.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Save as a new revision/ })).toBeDisabled();
  });

  // RC1-769: someone removed the line this correction is for. The diff says so in words, and once revision 2 is on
  // screen the tray holds the correction back until the reviewer removes it (the server would refuse it as
  // LINE_REMOVED, trayModel.test.ts).
  it("shows a removed and an added line as whole lines, and holds back a correction to the removed one", async () => {
    const fetch = vi.fn().mockResolvedValueOnce(json(409, { error: fx.errorStaleLineRemoved() }));
    vi.stubGlobal("fetch", fetch);
    const { rerender } = render(<Harness view={fx.caseBlocked()} />);
    fireEvent.click(screen.getByRole("button", { name: "Save as a new revision (from revision 1)" }));
    await screen.findByText(/someone saved revision 2 first/);
    const removed = screen.getByText("Line 2 removed (instruction@r2)").closest("tr")!;
    expect(removed.querySelector("del")?.textContent).toBe("PEN-2001, no quantity box, amount $28.80");
    expect(removed.textContent).toContain("Removed: not in order");
    const added = screen.getByText("Line 3 added (instruction@r2)").closest("tr")!;
    expect(added.textContent).toContain("PAP-1002, 1 carton");
    expect(screen.queryByText("null")).toBeNull();                     // not seven fields going to null

    rerender(<Harness view={fx.caseLineEdits()} />);                  // revision 2 is on screen
    fireEvent.click(screen.getByLabelText("I reviewed these changes and my corrections still apply."));
    expect(screen.getByText("Line 2 was removed in revision 2 (instruction, by dev:local). Remove this correction."))
      .toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Apply to revision 2" })).toBeDisabled();
    expect(screen.getByRole("button", { name: /Save as a new revision/ })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Remove correction" }));
    expect(screen.queryByText(/Remove this correction/)).toBeNull();
    expect(fetch).toHaveBeenCalledTimes(1);                           // nothing was sent to revision 2
  });
});
