// The calls the screen makes. Writes carry the revision (and report) the reviewer looked at; the server decides.
import { request } from "./http";
import type {
  ApprovalPreview, ApproveResult, CaseResponse, EvidenceResponse, Me, ReferenceDisplay, SourcesResponse,
} from "./types";

const c = (id: string) => `/api/cases/${encodeURIComponent(id)}`;

export const api = {
  me: (signal?: AbortSignal) => request<Me>("GET", "/api/me", undefined, { signal }),
  case: (id: string, signal?: AbortSignal) => request<CaseResponse>("GET", c(id), undefined, { signal }),
  evidence: (id: string, revision: number, signal?: AbortSignal) =>
    request<EvidenceResponse>("GET", `${c(id)}/evidence?revision=${revision}`, undefined, { signal }),
  sources: (id: string, signal?: AbortSignal) => request<SourcesResponse>("GET", `${c(id)}/sources`, undefined, { signal }),
  approval: (id: string, signal?: AbortSignal) =>
    request<ApprovalPreview>("GET", `${c(id)}/approval`, undefined, { signal }),
  reference: (version: string, signal?: AbortSignal) =>
    request<ReferenceDisplay>("GET", `/api/reference/${encodeURIComponent(version)}`, undefined, { signal }),
  revise: (id: string, revision: number, corrections: unknown[]) =>
    request<{ revision: { number: number } }>("POST", `${c(id)}/revisions`, { revision, corrections }),
  revalidate: (id: string, revision: number) =>
    request<{ validation_job: { job_id: number; queued: boolean; revision: number } }>(
      "POST", `${c(id)}/revalidate`, { revision }),
  approve: (id: string, body: { revision: number; report_id: number; payload_sha256: string; client_request_id: string }) =>
    request<ApproveResult>("POST", `${c(id)}/approve`, body),
  signOut: () => request<null>("POST", "/auth/logout"),
};
