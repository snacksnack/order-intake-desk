# Demo 3: The ERP commits the order and loses the reply: confirmed by lookup, created once

Video: [03-lost.mp4](03-lost.mp4). Recorded 2026-12-14 against the deployed desk (https://order-intake-desk.fly.dev) and sandbox ERP. Synthetic data: Harbor Office Supply and its customers are fictional.

## Captions

- **0:02** Revision 4 of the emailed order, ready to approve. For this run the sandbox ERP is armed with a fault: it will create the order, then drop its reply.
- **0:10** Approved. The worker sends the order with its idempotency key. (The screen does not follow a submission live, so it is reloaded at each change.)
- **0:18** Status: outcome_unknown. The ERP's reply was lost, so Harbor does not know whether the order exists, and it does not show the order as done.
- **0:26** Before sending anything again, Harbor looked the order up by its external reference, found SO-10004, and confirmed it: submitted.
- **0:32** Harbor keeps the hash of the exact command it sends: the approved payload plus traceability (case, revision, approval).
- **0:38** The sandbox ERP's own record (an admin view of the destination): 1 order(s) for this external reference and 1 create request(s). The accepted hash matches Harbor's command hash.

## Facts read during the recording

- Fault armed on the sandbox for HOS-0D86FDB3E268EA3A4B8D45672AC544EE: drop_response_after_commit, hold 5 s
- Case status as the screen was reloaded: submitting at 0:15, outcome_unknown at 0:17, submitted at 0:24
- Timeline 17:20:46.881 case.status_changed {"to": "extracting", "from": "received"} {}
- Timeline 17:20:58.368 case.status_changed {"to": "draft_ready", "from": "extracting"} {}
- Timeline 17:24:28.201 submission.intent_created {} {}
- Timeline 17:24:29.156 submission.dispatch_authorized {} {"attempt_id": 4}
- Timeline 17:24:29.168 case.status_changed {"to": "submitting", "from": "approved"} {"attempt_id": 4}
- Timeline 17:24:34.486 submission.dispatch_outcome {"applied": true, "verified": false, "replayed": false} {"attempt_id": 4}
- Timeline 17:24:34.503 case.status_changed {"to": "outcome_unknown", "from": "submitting"} {"attempt_id": 4}
- Timeline 17:24:40.748 reconcile.lookup_authorized {} {"lookup_id": 2}
- Timeline 17:24:40.816 reconcile.lookup_outcome {"applied": true, "verified": true} {"order_id": "SO-10004", "lookup_id": 2}
- Timeline 17:24:40.836 case.status_changed {"to": "submitted", "from": "outcome_unknown"} {"order_id": "SO-10004", "confirmed_by": "lookup:2"}
- Harbor approval: revision 4, payload SHA-256 1d1528952457dfb40dd916fd89026e796497355ec7581ee78d5e533be4410297, command SHA-256 0432212662e9ef896fae911924db891cccf69fb3bde2455ad05faa79baabee9b, idempotency key harbor-intent-9f09177a-e980-4643-b5e3-8cd6bc7c82d3
- Sandbox page: Orders with this external reference: 1
- Sandbox page: Create requests received: 1
- Sandbox page: Accepted payload SHA-256 0432212662e9ef896fae911924db891cccf69fb3bde2455ad05faa79baabee9b
- Command SHA-256 equals the sandbox's accepted payload SHA-256: True
