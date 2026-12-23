# Demo 6: Review and approval through the forwarded origin, order created once

Video: [06-k8s-review.mp4](06-k8s-review.mp4). Recorded 2026-12-22 by scripts/demo/record_k8s.py against a kind cluster (context kind-oid, namespaces demo-k8s and demo-k8s-b); every command shown was run during the recording. Synthetic data only; no paid model or Datadog credential exists in these namespaces.

## Captions

- **0:00** A purchase order arrived through the intake API and was extracted by the test runner's stub: the cluster carries no model credential, so extraction work reaching a Pod would fail visibly.
- **0:07** The review desk, through a kubectl port-forward on the exact configured origin - the Origin check, cookies and CSP all depend on it being exact.
- **0:17** The original renders from private object storage through a presigned link, signed for the one public store address the browser can reach. A different host - even the same listener - is a 403.
- **0:24** Validation ran in the cluster against the live sandbox ERP - facts_source says erp, and the facts expire after five minutes.
- **0:30** The confirm step names the revision, the report and the SHA-256 of the exact payload.
- **0:36** Approved: the approval, the submission intent and its idempotency key commit in one transaction. A worker Pod picks it up from here.
- **0:43** Submitted. The sandbox ERP's own record, read from its admin view:
- **0:47** One order, one create request, for this external reference. Created once - shown at the destination, never assumed from a reply.

## Facts read during the recording

- Approval preview: revision 1, report 1, facts_source erp, payload sha256 ca398f0077bfd948fc34fb38b5c662a93c043bfe47dea128ccabe26bece71799
- Sandbox order view for HOS-A9F2D6F05A9A0A50DA6756B3CEA0FCBA: Sandbox ERP: orders for HOS-A9F2D6F05A9A0A50DA6756B3CEA0FCBA | Orders with this external reference: 1 | Order SO-10001 | Key	Outcome	Order	Status	At | harbor-intent-b0efaead-a5a1-49b4-a878-28793e84c605	created	SO-10001	201	2026-12-23T00:46:03+00:00
