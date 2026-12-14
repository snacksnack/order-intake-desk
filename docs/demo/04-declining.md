# Demo 4: What the desk declines: unsupported terms and a scanned PDF

Video: [04-declining.mp4](04-declining.mp4). Recorded 2026-12-14 against the deployed desk (https://order-intake-desk.fly.dev) and sandbox ERP. Synthetic data: Harbor Office Supply and its customers are fictional.

## Captions

- **0:01** Another Whitlock & Marsh PO (synthetic). It reads cleanly, but it adds $12.50 freight and asks for a date that has passed.
- **0:10** Only the merchandise subtotal can be sent. Freight is a term the ERP contract cannot carry, so the desk blocks it instead of dropping it silently.
- **0:16** Approve stays disabled, and the panel says why. A reviewer can reject the case or get a revised PO.
- **0:21** A scanned copy of the same PO, uploaded just now: HTTP 422 NO_TEXT_LAYER. "This PDF has no text layer (it looks scanned). Export a text PDF from the source system or paste the order text."
- **0:28** Refused before storage: no case, no model call, no spend. Scans need OCR, which this desk does not do.

## Facts read during the recording

- Scanned upload: HTTP 422 {"error": {"code": "NO_TEXT_LAYER", "message": "This PDF has no text layer (it looks scanned). Export a text PDF from the source system or paste the order text."}}
