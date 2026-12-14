// Approve posts exactly what is shown with a request id fixed to it; a lost answer is retried with the same id.
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { CaseState, CaseStore } from "../state/caseStore";
import superseded from "../../test-fixtures/error_report_superseded.json";
import { fx, json } from "../test/fixtures";
import { ApprovalPanel } from "./ApprovalPanel";

const CAPS = ["case.read", "case.approve"];
const state = (over: Partial<CaseState> = {}): CaseState => ({
  caseId: "c1", view: fx.caseReady(), evidence: fx.evidenceReady(), approval: fx.approvalReady(),
  sources: fx.sources(), reference: fx.reference(), refreshing: false, error: null, notFound: false, ...over,
});
const store = () => ({ beginWrite: vi.fn(), load: vi.fn(async () => {}) }) as unknown as CaseStore;

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe("ApprovalPanel", () => {
  it("retries a lost answer with the same request and shows the replayed approval", async () => {
    const fetch = vi.fn()
      .mockRejectedValueOnce(new TypeError("Failed to fetch"))
      .mockResolvedValueOnce(json(200, fx.approveReplay()));
    vi.stubGlobal("fetch", fetch);
    const ids = vi.fn().mockReturnValueOnce("req-1").mockReturnValueOnce("req-2");
    render(<ApprovalPanel caseId="c1" state={state()} store={store()} capabilities={CAPS} reference={fx.reference()}
                          newRequestId={ids} />);
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    fireEvent.click(screen.getByRole("button", { name: "Confirm approval" }));
    fireEvent.click(await screen.findByRole("button", { name: "Retry the same approval" }));
    await screen.findByText(/this request was already recorded/);
    const bodies = fetch.mock.calls.map((c) => JSON.parse(c[1].body));
    const p = fx.approvalReady();
    expect(bodies).toEqual([
      { revision: p.revision!.number, report_id: p.report!.id, payload_sha256: p.payload_sha256, client_request_id: "req-1" },
      { revision: p.revision!.number, report_id: p.report!.id, payload_sha256: p.payload_sha256, client_request_id: "req-1" },
    ]);
    expect(ids).toHaveBeenCalledTimes(1);
  });

  it("shows the full payload hash before confirming and after approval, with the command hash and idempotency key", async () => {
    const replay = fx.approveReplay();
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(json(200, replay)));
    render(<ApprovalPanel caseId="c1" state={state()} store={store()} capabilities={CAPS} reference={fx.reference()}
                          newRequestId={() => "req-1"} />);
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    const p = fx.approvalReady();
    expect(p.payload_sha256).toHaveLength(64);
    expect(screen.getByTestId("confirm-hash").textContent).toBe(p.payload_sha256);
    fireEvent.click(screen.getByRole("button", { name: "Confirm approval" }));
    expect((await screen.findByTestId("approved-hash")).textContent).toBe(replay.approval.payload_sha256);
    expect(screen.getByTestId("command-hash").textContent).toBe(replay.approval.command_sha256);
    expect(screen.getByText(replay.intent.idempotency_key)).toBeTruthy();
  });

  it("says why when the report was superseded, and writes nothing", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(json(409, superseded.body)));
    render(<ApprovalPanel caseId="c1" state={state()} store={store()} capabilities={CAPS} reference={fx.reference()} />);
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    fireEvent.click(screen.getByRole("button", { name: "Confirm approval" }));
    await screen.findByText("Not approved (REPORT_SUPERSEDED).");
  });

  it("is disabled while refreshing, while validation is pending, and without the capability", () => {
    const { rerender } = render(<ApprovalPanel caseId="c1" state={state({ refreshing: true })} store={store()}
                                               capabilities={CAPS} reference={null} />);
    expect(screen.getByRole("button", { name: "Approve" })).toBeDisabled();
    rerender(<ApprovalPanel caseId="c1" state={state({ view: fx.casePending(), evidence: fx.evidenceR2(),
                                                       approval: fx.approvalPending() })}
                            store={store()} capabilities={CAPS} reference={null} />);
    expect(screen.getByRole("button", { name: "Approve" })).toBeDisabled();
    rerender(<ApprovalPanel caseId="c1" state={state()} store={store()} capabilities={["case.read"]} reference={null} />);
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
  });
});
