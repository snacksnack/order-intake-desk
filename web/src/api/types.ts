// API contracts the screen reads (RC1-760). Checked against real, normalized server answers in
// web/test-fixtures (scripts/gen_web_fixtures.py): contract.test.ts assigns each fixture to its type, so `tsc` fails
// on drift. Vocabularies the server owns (statuses, codes) are plain strings: the screen labels the values it knows
// and shows any other value as written, never guessing what it means.

export type Json = null | boolean | number | string | Json[] | { [key: string]: Json };

export interface EvidenceQuote {
  segment: string;
  quote: string;
  artifact?: string;
  source?: { case_id: string; position: number; parser_version: string };
}
export interface EvidenceNote {
  note: string;
}
export type EvidenceItem = EvidenceQuote | EvidenceNote;

export interface Candidate {
  value: string;
  evidence: EvidenceQuote[];
}

/** One extracted field. `status` is the server's: present, missing, ambiguous, contradictory, unreadable, unverified. */
export interface DraftField {
  status: string;
  value: string | null;
  evidence: EvidenceQuote[];
  candidates: Candidate[];
  note: string | null;
}

export interface DraftLine {
  line_ref: DraftField;
  item_code: DraftField;
  description: DraftField;
  quantity: DraftField;
  unit: DraftField;
  unit_price: DraftField;
  amount: DraftField;
  line_id?: number;
}

export interface Draft {
  header: Record<string, DraftField>;
  lines: DraftLine[];
  charges: { label: DraftField; amount: DraftField }[];
  instructions_in_document: { text: string; evidence: EvidenceQuote[] }[];
}

export interface Prior {
  source: string;
  status: string;
  value: string | null;
}

export interface Correction {
  basis: string;          // transcription | instruction
  field: string;
  line: number | null;
  value: string | null;   // null only for requested_date: a reviewer recorded that no date was requested (ADR 0036)
  reason: string;
  revision: number;
  actor: string;
  evidence: EvidenceItem[];
  prior: Prior;
}

export interface ResolutionCandidate {
  id: string;
  reasons: unknown[];
}

export interface Reason {
  rule: string;
  detail: string;
  evidence: EvidenceItem[];   // a reviewer's selection may rest on a note (RC1-746)
}

export interface LineResolution {
  line: number;
  status: string;          // resolved | selected | ambiguous | unresolved
  sku: string | null;
  candidates: ResolutionCandidate[];
  reasons: Reason[];
  order_unit: string | null;
  order_qty: string | null;
  base_unit: string | null;
  base_qty: number | null;
}

export interface Resolution {
  customer: {
    status: string;
    customer_id: string | null;
    candidates: ResolutionCandidate[];
    ship_to_address_id: string | null;
    reasons: Reason[];
  };
  lines: LineResolution[];
  exceptions: unknown[];
  reference_version: string;
  reference_versions: Record<string, string>;
  resolver_version: string;
}

/** A field of a line added by a reviewer (RC1-763): its evidence is the add's own (a note for an instruction). */
export interface AddedField extends Omit<DraftField, "evidence"> {
  evidence: EvidenceItem[];
  source?: string;        // transcription | instruction
  revision?: number;
  actor?: string;
  reason?: string;
}

/** What the server examined when a line was removed as not in the document. Diagnostic only, never proof. */
export interface RemovalDiagnostics {
  line_evidence: string;  // none | verified | unverified | partly_verified
  examined: { field: string; segment: string; quote: string; verified: boolean;
              parse: { case_id: string; position: number; parser_version: string } | null }[];
  shares_segments_with: number[];
}

/**
 * A whole-line edit (RC1-763, ADR 0027). `add` gives a new stable line ID; `remove` retires one, never reused.
 * Transcription changes what the document says (source view); instruction changes only the order.
 */
export interface LineEdit {
  op: string;             // add | remove
  basis: string;          // transcription | instruction
  line: number;
  revision: number;
  actor: string;
  reason: string;
  evidence: EvidenceItem[];
  fields?: Record<string, AddedField>;
  finding?: { kind: string; duplicate_of?: number };
  diagnostics?: RemovalDiagnostics;
}

export interface Revision {
  number: number;
  kind: string;
  payload_sha256: string;
  draft: Draft;
  resolution: Resolution;
  selections: Record<string, unknown>[];
  corrections: Correction[];
  acceptances: Record<string, unknown>[];
  line_edits: LineEdit[];
  rule_versions: Record<string, string>;
  created_by: string;
  reason: string | null;
  at: string;
}

export interface ReportException {
  key: string;
  code: string;
  rule: string;
  severity: string;
  outcome: string;
  line: number | null;
  field: string | null;
  sku: string | null;
  index: number | null;
  lines: number[];
  message: string;
  detail: Record<string, unknown>;
  evidence: unknown[];
}

export interface Blocker extends Partial<ReportException> {
  code: string;
  message: string;
  source: string;          // validation | identity
}

export interface Check {
  rule: string;
  outcome: string;
  severity: string;
  code: string | null;
  message: string;
  line: number | null;
  field: string | null;
  sku: string | null;
  lines: number[];
  observed: unknown;
  expected: unknown;
  evidence: unknown[];
  detail: Record<string, unknown>;
  blocked_by: string | null;
  index: number | null;
}

export interface OrderLine {
  line: number;
  sku: string | null;
  order_unit: string | null;
  order_qty: string | null;
  base_unit: string | null;
  base_qty: number | null;
  quoted_price: string | null;
  unit_price: string | null;
  price_unit: string | null;
  price_source: string | null;   // quoted | derived | authoritative | accepted_authoritative
  line_amount: string | null;
}

export interface Validation {
  report_id: number;
  revision: number;
  ruleset_version: string;
  validated_at: string;
  complete: boolean;
  approvable: boolean;
  facts: { source: string; observed_at: string | null; detail?: Record<string, unknown>; versions?: Record<string, string> };
  exceptions: ReportException[];
  warnings: { rule: string; line: number | null; field: string | null; message: string }[];
  order: {
    customer_id: string | null;
    ship_to_address_id: string | null;
    po_number: string | null;
    requested_date: string | null;
    currency: string | null;
    subtotal: string | null;
    lines: OrderLine[];
  };
  checks: Check[];
}

export interface Refusal {
  code: string;
  message: string;
  detail?: Record<string, unknown>;
}

export interface Readiness {
  ready: boolean;
  revision: number | null;
  report_id: number | null;
  revalidating: boolean;
  refusals: Refusal[];
  checked_at?: string;
}

export interface HistoryEvent {
  event: string;           // opened | reopened | resolved | superseded
  at: string;
  cause: string;
  trigger: string;
  revision: number;
  report_id: number;
  actor: string | null;
  reason: string | null;
  caused_by_revision: number | null;
  detail: Record<string, unknown>;
  why: Record<string, unknown>;
}

export interface ExceptionHistory {
  key: string;
  code: string;
  rule: string;
  line: number | null;
  field: string | null;
  sku: string | null;
  status: string;
  open_since_revision: number | null;
  events: HistoryEvent[];
}

export interface Artifact {
  position: number;
  filename: string | null;
  sha256: string;
  size_bytes: number;
  media_type: string;
  pages: number | null;
  delivery: unknown;
}

export interface CaseView {
  case_id: string;
  channel: string;
  status: string;
  submitted_by: string;
  received_at: string;
  artifacts: Artifact[];
  jobs: { kind: string; state: string; attempts: number; hold_reason: string | null; resumes: number }[];
  extraction: { status: string; hold_reason: string | null; at: string } | null;
  revision: Revision | null;
  validation: Validation | null;
  deliveries: unknown[];
  identity: unknown;
  blockers: Blocker[];
  exception_history: ExceptionHistory[];
  rejection: unknown;
  approval: Readiness;
  revalidating: boolean;
  spend: { spent_usd: string; calls_sent: number };
}

export interface CaseResponse {
  case: CaseView;
}

export interface Locator {
  page?: number;
  line?: number;
  chunk?: number;
  x0?: number;
  bbox?: number[];
  sheet?: string;
  cell?: string;
  part?: string;
  header?: string;
  start?: number;
  end?: number;
}

export interface EvidenceSegment {
  artifact: string;
  case_id: string;
  position: number;
  parser_version: string;
  kind: string;            // pdf | text | eml | xlsx
  segment: string;
  text: string;
  locator: Locator;
}

export interface EvidenceReference {
  section: string;         // revision | validation | decisions | inherited
  path: string;
  artifact: string | null;
  segment: string;
  quote: string | null;
  provenance: string;
  status: string;          // resolved | unresolved
  reason: string | null;
  location: string | null;
  origin_revision?: number | null;
  report_id?: number;
}

export interface EvidenceArtifact {
  sha256: string;
  via: string;             // own | inherited
  case_id: string;
  position: number;
  filename: string | null;
  media_type: string;
  size_bytes: number;
  pages: number | null;
}

export interface EvidenceResponse {
  case_id: string;
  revision: number | null;
  current_revision: number | null;
  artifacts: EvidenceArtifact[];
  segments: Record<string, EvidenceSegment>;
  references: EvidenceReference[];
  summary: { references: number; resolved: number; unresolved: number; unresolved_by_reason: Record<string, number> };
}

export interface SourceSegment {
  id: string;
  text: string;
  locator: Locator;
}

export interface Source {
  sha256: string;
  own: boolean;
  transcription_allowed: boolean;
  case_id: string;
  position: number;
  parser_version: string;
  kind: string;
  segments: SourceSegment[];
}

export interface SourcesResponse {
  case_id: string;
  sources: Source[];
}

export interface ReferenceProduct {
  sku: string;
  description: string;
  status: string;
  base_unit: string;
  units: { unit: string; base_units: number }[];
  price_unit: string;
  replaced_by: string | null;
}

export interface ReferenceAddress {
  id: string;
  label: string;
  lines: string[];
  city: string;
  state: string;
  postal_code: string;
  ship_to_ref: string | null;
}

export interface ReferenceCustomer {
  id: string;
  name: string;
  account_number: string;
  addresses: ReferenceAddress[];
}

export interface ReferenceDisplay {
  version: string;
  products: ReferenceProduct[];
  customers: ReferenceCustomer[];
}

export interface PayloadLine {
  line_ref: string;
  sku: string;
  quantity: string;
  unit: string;
  base_quantity: number;
  unit_price: string;
  price_unit: string;
  amount: string;
}

export interface BusinessPayload {
  schema_version: string;
  customer_id: string;
  dataset: string;
  external_ref: string;
  po_reference: { original: string; normalized: string };
  ship_to: { address_id: string; lines: string[]; city: string; state: string; postal_code: string };
  requested_date: string | null;
  currency: string;
  lines: PayloadLine[];
  subtotal: string;
}

export interface ApprovalRecord {
  id: string;
  case_id: string;
  revision: number;
  report_id: number;
  payload_sha256: string;
  command_sha256: string;
  approved_by: string;
  approved_at: string;
  facts_observed_at: string | null;
  facts_age_seconds: number | null;
}

export interface Intent {
  id: string;
  status: string;
  external_ref: string;
  external_ref_version: string;
  idempotency_key: string;
  business_sha256: string;
  command_sha256: string;
  dataset: string;
}

export interface ApproveResult {
  outcome: string;
  replayed: boolean;
  case_status: string;
  approval: ApprovalRecord;
  intent: Intent;
  job: { id: number; state: string } | null;
}

export interface ApprovalPreview {
  case_status: string;
  readiness: Readiness;
  payload: BusinessPayload | null;
  payload_sha256: string | null;
  unbuildable: string[] | null;
  revision: { number: number; payload_sha256: string } | null;
  report: {
    id: number;
    report_sha256: string;
    ruleset_version: string;
    complete: boolean;
    approvable: boolean;
    validated_at: string;
    facts_source: string | null;
    facts_observed_at: string | null;
    facts_expire_at: string | null;
    freshness_limit_seconds: number;
  } | null;
  evidence: unknown;
  warnings: { rule: string; line: number | null; field: string | null; message: string }[];
  approval: ApproveResult | null;
}

export interface Me {
  actor: string;
  name: string | null;
  email: string | null;
  via: string;
  scope: string;
  roles: string[];
  capabilities: string[];
}

export interface MintedLinkResponse {
  url: string;
  signed_at: string;
  expires_at: string;
  lifetime_seconds: number;
  sha256: string;
  media_type: string;
  size_bytes: number;
  via: string;
  source_case_id: string;
  position: number;
  access_id: number;
}

/** 201 from POST /api/cases/{id}/revisions. `added_lines` names the IDs this revision gave its added lines. */
export interface RevisionCreated {
  revision: { number: number; kind: string; payload_sha256: string; resolution: Resolution;
              validation_job: number | null; added_lines: { position: number; line: number }[] };
}

export interface ApiError {
  error: { code: string; message: string; item?: number; detail?: Record<string, unknown> };
}

/** A diff entry. A line added to or removed from the order is one entry: path `lines.N`, field `line`. */
export interface StaleRevisionError {
  code: string;
  message: string;
  current_revision: { number: number; payload_sha256?: string; kind?: string; created_by?: string; created_at?: string; reason?: string | null };
  since?: { number: number; created_by: string; created_at: string; kind: string; reason: string | null }[];
  diff?: { path: string; field: string; line: number | null; before: unknown; after: unknown; changed_by: { actor: string; reason: string | null; revision: number } | null }[];
}

/** One row of the review inbox (RC1-818, ADR 0047). */
export interface InboxRow {
  case_id: string;
  status: string;
  channel: string;
  received_at: string;
  last_activity_at: string;
  revision: number | null;
  customer: { id: string; name: string | null } | null;
  po: string | null;
  blockers: number;
  dataset: { epoch: number; status: string };
}

export interface InboxPage {
  cases: InboxRow[];
  current_epoch: number;
  next_cursor: string | null;
}
