# Demo 1: A clean PDF order, approved and created once

Video: [01-clean.mp4](01-clean.mp4). Recorded 2026-12-14 against the deployed desk (https://order-intake-desk.fly.dev) and sandbox ERP. Synthetic data: Harbor Office Supply and its customers are fictional.

## Captions

- **0:01** Harbor review desk. A purchase order PDF from Whitlock & Marsh LLP (synthetic) arrived through the intake API; the worker extracted it and validated it against the sandbox ERP.
- **0:06** Three panes: the source, the order as written and as interpreted, and the blockers. This one has none.
- **0:14** The original opens from private storage through a link that expires in two minutes.
- **0:20** Every value cites where it came from. Line 1 says 2 cartons; the catalog's packaging turns that into 20 reams.
- **0:24** Approval shows the exact order Harbor will send: customer, PO, ship-to, lines and subtotal.
- **0:30** The confirm step names the revision, the validation report, and the SHA-256 of the payload.
- **0:35** Approved. The approval, the submission intent and its idempotency key commit in one transaction.
- **0:40** The worker sent it. Status: Submitted, and the intent is confirmed.
- **0:46** Harbor keeps the hash of the exact command it sends: the approved payload plus traceability (case, revision, approval).
- **0:52** The sandbox ERP's own record (an admin view of the destination): 1 order(s) for this external reference and 1 create request(s). The accepted hash matches Harbor's command hash.

## Facts read during the recording

- LF-01 case f1e45224-bcf3-4234-99b2-0bb48fa22f8d, revision 1, report 46
- Payload SHA-256 in the confirm dialog: 8300c5912e85ef8beff1ea5c8f825ddd432a1442883b839965cb3f3c59902e6e
- Case status as the screen was reloaded: submitted at 0:39
- Timeline 03:05:17.673 case.status_changed {"to": "extracting", "from": "received"} {}
- Timeline 03:05:28.596 case.status_changed {"to": "draft_ready", "from": "extracting"} {}
- Timeline 03:07:45.282 submission.intent_created {} {}
- Timeline 03:07:45.536 submission.dispatch_authorized {} {"attempt_id": 7}
- Timeline 03:07:45.551 case.status_changed {"to": "submitting", "from": "approved"} {"attempt_id": 7}
- Timeline 03:07:45.806 submission.dispatch_outcome {"applied": true, "verified": true, "replayed": false} {"order_id": "SO-10007", "attempt_id": 7}
- Timeline 03:07:45.824 case.status_changed {"to": "submitted", "from": "submitting"} {"order_id": "SO-10007", "confirmed_by": "outcome:7"}
- Harbor approval: revision 1, payload SHA-256 8300c5912e85ef8beff1ea5c8f825ddd432a1442883b839965cb3f3c59902e6e, command SHA-256 7e65e46a7a41595d6edc9d67761f302e9340d1617e52b7a0f41cfbcf445b26a0, idempotency key harbor-intent-cde70d0f-e19d-4bec-8a17-3b08d031833a
- Sandbox page: Orders with this external reference: 1
- Sandbox page: Create requests received: 1
- Sandbox page: Accepted payload SHA-256 7e65e46a7a41595d6edc9d67761f302e9340d1617e52b7a0f41cfbcf445b26a0
- Command SHA-256 equals the sandbox's accepted payload SHA-256: True
