// The review inbox (RC1-818): rows say what a reviewer triages by, filters reach the server, and paging appends.
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { InboxRow } from "../api/types";
import { Inbox, age } from "./Inbox";

const inbox = vi.fn();
vi.mock("../api/endpoints", () => ({ api: { inbox: (...a: unknown[]) => inbox(...a) } }));

const row = (over: Partial<InboxRow>): InboxRow => ({
  case_id: "11111111-2222-4333-8444-555555555555", status: "draft_ready", channel: "upload",
  received_at: "2026-12-14T15:00:00Z", last_activity_at: "2026-12-14T15:01:00Z", revision: 1,
  customer: { id: "CUS-1001", name: "Whitlock & Marsh LLP" }, po: "WM-PO-24-0187", blockers: 0,
  dataset: { epoch: 3, status: "open" }, ...over,
});

const page = (cases: InboxRow[], next_cursor: string | null = null) =>
  ({ data: { cases, current_epoch: 3, next_cursor } });

afterEach(() => {
  cleanup();
  inbox.mockReset();
});

describe("Inbox", () => {
  it("shows customer or Unresolved, PO or Missing, blockers, and opens a case", async () => {
    inbox.mockResolvedValue(page([
      row({}),
      row({ case_id: "aaaaaaaa-2222-4333-8444-555555555555", customer: null, po: null, blockers: 3,
            channel: "paste" }),
      row({ case_id: "bbbbbbbb-2222-4333-8444-555555555555", status: "received", revision: null, customer: null,
            po: null }),
      row({ case_id: "cccccccc-2222-4333-8444-555555555555", dataset: { epoch: 2, status: "retired" } }),
    ]));
    const onOpen = vi.fn();
    render(<Inbox onOpen={onOpen} />);
    expect(await screen.findByText("4 cases")).toBeInTheDocument();
    const rows = screen.getAllByRole("row").slice(1);
    expect(within(rows[0]!).getByText("Whitlock & Marsh LLP")).toBeInTheDocument();
    expect(within(rows[1]!).getByText("Unresolved")).toBeInTheDocument();
    expect(within(rows[1]!).getByText("Missing")).toBeInTheDocument();
    expect(within(rows[1]!).getByText("3")).toHaveClass("badge", "block");
    expect(within(rows[2]!).getAllByText("Not extracted yet")).toHaveLength(2);
    expect(within(rows[3]!).getByText("retired dataset")).toBeInTheDocument();
    fireEvent.click(within(rows[1]!).getByRole("link"));
    expect(onOpen).toHaveBeenCalledWith("aaaaaaaa-2222-4333-8444-555555555555");
    expect(within(rows[1]!).getByRole("link")).toHaveAttribute("href", "/cases/aaaaaaaa-2222-4333-8444-555555555555");
  });

  it("sends search, state, sort and the retired filter to the server", async () => {
    inbox.mockResolvedValue(page([]));
    render(<Inbox onOpen={vi.fn()} />);
    expect(await screen.findByText("No cases match.")).toBeInTheDocument();
    expect(inbox).toHaveBeenLastCalledWith({ q: "", state: "", sort: "oldest", include_retired: false },
                                           expect.anything());
    fireEvent.change(screen.getByLabelText("State"), { target: { value: "needs_manual" } });
    fireEvent.change(screen.getByLabelText("Sort"), { target: { value: "newest" } });
    fireEvent.click(screen.getByLabelText("Include retired datasets"));
    fireEvent.change(screen.getByLabelText("Search"), { target: { value: " WM-PO " } });
    await waitFor(() => expect(inbox).toHaveBeenLastCalledWith(
      { q: "WM-PO", state: "needs_manual", sort: "newest", include_retired: true }, expect.anything()));
  });

  it("appends the next page with the cursor the server gave", async () => {
    inbox.mockResolvedValueOnce(page([row({})], "cur-1"))
      .mockResolvedValueOnce(page([row({ case_id: "dddddddd-2222-4333-8444-555555555555" })]));
    render(<Inbox onOpen={vi.fn()} />);
    expect(await screen.findByText("1+ case")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(await screen.findByText("2 cases")).toBeInTheDocument();
    expect(inbox).toHaveBeenLastCalledWith(expect.objectContaining({ cursor: "cur-1" }));
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it("states age in minutes, hours or days", () => {
    const now = Date.parse("2026-12-14T15:00:00Z");
    expect(age("2026-12-14T14:35:00Z", now)).toBe("25 min");
    expect(age("2026-12-14T11:50:00Z", now)).toBe("3 h 10 min");
    expect(age("2026-12-11T13:00:00Z", now)).toBe("3 d 2 h");
  });
});
