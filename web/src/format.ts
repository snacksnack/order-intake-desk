// Display text for server vocabularies and times (RC1-819). The raw value stays on the element (data-status,
// <time dateTime>) for tests and for a reader who wants it; the screen shows words and short local times.

const CASE_STATUS: Record<string, string> = {
  received: "Received", extracting: "Extracting", draft_ready: "Ready for review", technical_hold: "Technical hold",
  needs_manual: "Needs manual handling", approved: "Approved", submitting: "Submitting",
  outcome_unknown: "Outcome unknown", submitted: "Submitted", submission_hold: "Held for a person",
  submission_rejected: "Rejected by the ERP", rejected: "Rejected", linked_repeat: "Linked repeat",
  linked_closed: "Linked and closed",
};

const INTENT_STATUS: Record<string, string> = {
  pending: "Pending", dispatching: "Sending", confirmed: "Confirmed", outcome_unknown: "Outcome unknown",
  rejected: "Rejected by the ERP", held: "Held for a person",
};

/** A case status in words; an unknown value is shown as the server sent it. */
export function caseStatus(status: string): string {
  return CASE_STATUS[status] ?? status;
}

export function intentStatus(status: string): string {
  return INTENT_STATUS[status] ?? status;
}

/** "Dec 14, 3:44 PM" in the reader's zone; seconds only when asked. */
export function shortTime(iso: string, seconds = false): string {
  return new Date(iso).toLocaleString("en-US", {
    month: "short", day: "numeric", hour: "numeric", minute: "2-digit", ...(seconds ? { second: "2-digit" } : {}),
  });
}

/** A span of seconds as "40 s", "2 min 39 s", "3 h 25 min" or "2 d 4 h". */
export function duration(totalSeconds: number): string {
  const s = Math.max(0, Math.round(totalSeconds));
  if (s < 60) return `${s} s`;
  const m = Math.floor(s / 60);
  if (m < 10) return `${m} min ${s % 60} s`;
  if (m < 60) return `${m} min`;
  const h = Math.floor(m / 60);
  if (h < 48) return `${h} h ${m % 60} min`;
  return `${Math.floor(h / 24)} d ${h % 24} h`;
}
