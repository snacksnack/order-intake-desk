# Demo 1: A clean PDF order, approved and created once

Video: [01-clean.mp4](01-clean.mp4). Recorded 2026-12-14 against the deployed desk (https://order-intake-desk.fly.dev) and sandbox ERP. Synthetic data: Harbor Office Supply and its customers are fictional.

## Captions

- **0:01** Harbor review desk. A purchase order PDF from Whitlock & Marsh LLP (synthetic) arrived through the intake API; the worker extracted it and validated it against the sandbox ERP.
- **0:06** Three panes: the source, the order as written and as interpreted, and the blockers. This one has none.
- **0:14** The original opens from private storage through a link that expires in two minutes.
- **0:20** Every value cites where it came from. Line 1 says 2 cartons; the catalog's packaging turns that into 20 reams.
- **0:24** Approval shows the exact order Harbor will send: customer, PO, ship-to, lines and subtotal.
- **0:29** The confirm step names the revision, the validation report, and the SHA-256 of the payload.
- **0:35** Approved. The approval, the submission intent and its idempotency key commit in one transaction.
- **0:41** The worker sent it. Status: submitted, and the intent is confirmed.
- **0:46** Harbor keeps the hash of the exact command it sends: the approved payload plus traceability (case, revision, approval).
- **0:52** The sandbox ERP's own record (an admin view of the destination): 1 order(s) for this external reference and 1 create request(s). The accepted hash matches Harbor's command hash.

## Facts read during the recording

- LF-01 case d3516d02-8e8c-49ab-b0ef-d4fe4d2c899f, revision 1, report 21
- Payload SHA-256 in the confirm dialog: a8d74efe3e11470bd5e0d774742b4baf4cb576e52467edae7d5892eca3d7fcdf
- Case status as the screen was reloaded: submitted at 0:39
- Timeline 17:19:36.738 case.status_changed {"to": "extracting", "from": "received"} {}
- Timeline 17:19:48.048 case.status_changed {"to": "draft_ready", "from": "extracting"} {}
- Timeline 17:22:10.800 submission.intent_created {} {}
- Timeline 17:22:12.597 submission.dispatch_authorized {} {"attempt_id": 3}
- Timeline 17:22:12.611 case.status_changed {"to": "submitting", "from": "approved"} {"attempt_id": 3}
- Timeline 17:22:12.796 submission.dispatch_outcome {"applied": true, "verified": true, "replayed": false} {"order_id": "SO-10003", "attempt_id": 3}
- Timeline 17:22:12.812 case.status_changed {"to": "submitted", "from": "submitting"} {"order_id": "SO-10003", "confirmed_by": "outcome:3"}
- Harbor approval: revision 1, payload SHA-256 a8d74efe3e11470bd5e0d774742b4baf4cb576e52467edae7d5892eca3d7fcdf, command SHA-256 1760fee5d807df40801fbf90c6ea00769fa56baf4249de3a5a4d43efa51e0dfb, idempotency key harbor-intent-b85ee574-f117-4652-ad64-0c52289ec93d
- Sandbox page: Orders with this external reference: 1
- Sandbox page: Create requests received: 1
- Sandbox page: Accepted payload SHA-256 1760fee5d807df40801fbf90c6ea00769fa56baf4249de3a5a4d43efa51e0dfb
- Command SHA-256 equals the sandbox's accepted payload SHA-256: True
