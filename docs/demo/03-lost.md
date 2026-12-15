# Demo 3: The ERP commits the order and loses the reply: confirmed by lookup, created once

Video: [03-lost.mp4](03-lost.mp4). Recorded 2026-12-14 against the deployed desk (https://order-intake-desk.fly.dev) and sandbox ERP. Synthetic data: Harbor Office Supply and its customers are fictional.

## Captions

- **0:02** Revision 4 of the emailed order, ready to approve. For this run the sandbox ERP is armed with a fault: it will create the order, then drop its reply.
- **0:10** Approved. The worker sends the order with its idempotency key. (The screen does not follow a submission live, so it is reloaded at each change.)
- **0:19** Status: Outcome unknown. The ERP's reply was lost, so Harbor does not know whether the order exists, and it does not show the order as done.
- **0:26** Before sending anything again, Harbor looked the order up by its external reference, found SO-10008, and confirmed it: submitted.
- **0:33** Harbor keeps the hash of the exact command it sends: the approved payload plus traceability (case, revision, approval).
- **0:38** The sandbox ERP's own record (an admin view of the destination): 1 order(s) for this external reference and 1 create request(s). The accepted hash matches Harbor's command hash.

## Facts read during the recording

- Fault armed on the sandbox for HOS-0D86FDB3E268EA3A4B8D45672AC544EE: drop_response_after_commit, hold 5 s
- Case status as the screen was reloaded: submitting at 0:16, outcome_unknown at 0:18, submitted at 0:25
- Timeline 03:06:26.790 case.status_changed {"to": "extracting", "from": "received"} {}
- Timeline 03:06:35.543 case.status_changed {"to": "draft_ready", "from": "extracting"} {}
- Timeline 03:09:49.288 submission.intent_created {} {}
- Timeline 03:09:50.449 submission.dispatch_authorized {} {"attempt_id": 8}
- Timeline 03:09:50.465 case.status_changed {"to": "submitting", "from": "approved"} {"attempt_id": 8}
- Timeline 03:09:55.688 submission.dispatch_outcome {"applied": true, "verified": false, "replayed": false} {"attempt_id": 8}
- Timeline 03:09:55.710 case.status_changed {"to": "outcome_unknown", "from": "submitting"} {"attempt_id": 8}
- Timeline 03:10:01.962 reconcile.lookup_authorized {} {"lookup_id": 4}
- Timeline 03:10:02.029 reconcile.lookup_outcome {"applied": true, "verified": true} {"order_id": "SO-10008", "lookup_id": 4}
- Timeline 03:10:02.046 case.status_changed {"to": "submitted", "from": "outcome_unknown"} {"order_id": "SO-10008", "confirmed_by": "lookup:4"}
- Harbor approval: revision 4, payload SHA-256 297e018466940b62964a671c750d27574f196a725baef8db91fbfbaf6ad9582b, command SHA-256 94d2bd0e1e0ae269d4e159f3b9ec18eff4fdbc61bcbb823dc6e84c3ebf08f885, idempotency key harbor-intent-e41ae216-0a21-4cdd-91d3-a4fb75bb160f
- Sandbox page: Orders with this external reference: 1
- Sandbox page: Create requests received: 1
- Sandbox page: Accepted payload SHA-256 94d2bd0e1e0ae269d4e159f3b9ec18eff4fdbc61bcbb823dc6e84c3ebf08f885
- Command SHA-256 equals the sandbox's accepted payload SHA-256: True
