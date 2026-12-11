# 26. The review screen: source, draft and blockers side by side

Status: Accepted (RC1-760, 2026-12-10, after implementation review of PR #35).

## Context
PRD 6.2 to 6.4 and AT-18. Every server piece behind a reviewer's decision existed (ADRs 0016 to 0025): the case view,
evidence for a named revision, corrections as revisions with a stale-revision diff, revalidation, the approval preview
and approval with `client_request_id` replay, presigned originals with locators. There was no screen, and no browser
code in the repository.

Reid approved the direction on 2026-12-10 with five decisions:
1. Add `GET /api/reference/{version}`: `case.read`, the caller's scope, an explicit allow-list of display and
   selection fields (no prices), at the revision's pinned version.
2. "Not stated" versus "Missing" are presentation labels only. The server's field status and validation result are
   shown as they are; the browser never infers "not applicable" or hides a blocker.
3. Sign-in lands on `/` with a validated `next`: supported local routes only, stored with the sign-in transaction;
   external, protocol-relative and encoded-bypass values are refused.
4. Full XLSX and .eml viewers move to RC1-755. This story keeps a safe segment-and-quote fallback for their evidence.
5. Python Playwright for browser tests, in their own CI job, which fails if no browser test runs.

And these requirements: the three resources stay revision-consistent, with late answers dropped and approval disabled
during refresh or on any mismatch, tested with reordered answers; not every 409 is a rebase; transcription evidence
may come from any verified segment of the case's own original; the browser test runs through approval, including a
lost-answer retry, a viewer, a stale correction, an unresolved reference and a hash mismatch; a precise CSP claim,
verified on the production build before the rest of the screen; a bounded source cache cleared on sign-out or auth
loss; deterministic contract fixtures checked in CI; the browser job tests the exact artifact the web job built.

## Decision

### Stack and serving
- `web/`: Vite 8, React 19, TypeScript 7, pdfjs-dist 6.5, Vitest with jsdom and Testing Library. Node 24.
- The API serves the build from its own origin (`harbor/api/web.py`), so the session cookie, SameSite and the Origin
  check on writes are unchanged and the screen needs no CORS. Routes exist only when a built `index.html` is present
  (`HARBOR_WEB_DIR`, default `web/dist`): `/`, `/cases/{uuid}` (no-cache), `/assets/{name}` (immutable), and
  `/assets/pdfjs-<version>/{name}` for pdf.js's standard fonts. Nothing else.
- The image builds the screen in a `node:24-slim` stage and copies only `dist/`. `scripts/check_image.py` requires
  `web/dist/index.html` and the bundled worker, and refuses `web/src/`, `node_modules/`, fixtures and `*.map`.

### Content Security Policy, stated precisely
HTML and assets get:

```
default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob:; font-src 'self';
connect-src 'self' <bucket origin>; worker-src 'self'; frame-ancestors 'none'; base-uri 'none';
form-action 'self'; object-src 'none'; require-trusted-types-for 'script'; trusted-types harbor-pdf-worker
```

Every other response gets `default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'`, with
`Referrer-Policy: no-referrer`, `X-Frame-Options: DENY` and `Cross-Origin-Opener-Policy: same-origin`. The bucket
origin is computed by presigning a dummy key locally (`ObjectStore.link_origin()`); no network call.

What it does: scripts, styles, fonts and images come from this origin only; fetches go to this origin and the bucket
only; nothing may frame the screen. Trusted Types makes the designated injection sinks (HTML sinks, script URLs such as
`new Worker(url)`) refuse plain strings. The only policy allowed is `harbor-pdf-worker`, which accepts exactly the
bundled worker URL; there is no default policy. What it does not do: make every rendering operation safe. Document
text is therefore rendered only as React text nodes, and `web/src/test/sinks.test.ts` refuses the HTML sinks
(`dangerouslySetInnerHTML`, `innerHTML`, `outerHTML`, `insertAdjacentHTML`, `document.write`, `srcdoc`, `DOMParser`,
`createContextualFragment`, `eval`, `new Function`) in application source.

pdf.js runs in a module worker we create through the policy and hand over as `GlobalWorkerOptions.workerPort`. The
PDF path was verified first, on the production build under this policy: worker started, page painted, fonts loaded
from this origin, overlays aligned, no violations (`tests/browser/test_pdf_under_csp.py`).

### API additions (additive; no case state changes)
- `GET /api/reference/{version}` (`case.read`, caller's scope, `^v\d{1,4}$`, folder must exist): products as sku,
  description, status, base_unit, units, price_unit, replaced_by; customers as id, name, account_number and addresses
  (id, label, lines, city, state, postal_code, ship_to_ref). No prices, inventory or terms.
- `GET /api/cases/{id}/sources` (`case.read`): the originals a correction may cite (`harbor.corrections.
  citable_sources`), each with `own` and `transcription_allowed` (= own) and its verified segments. Inherited
  amendment sources are listed for instructions and never allowed for transcription; the server already enforces this
  (`TRANSCRIPTION_NEEDS_OWN_SOURCE`).
- `GET /api/cases/{id}`: `revision.draft` added, so the draft shown is the revision's own.
- Sign-in: `/auth/login?next=` stores a `next` matching `^/(cases/<lowercase uuid>)?$` (64 chars max) in the session
  with the transaction; the callback redirects 303 to it or to `/`. The IdP never sees it.

### Revision consistency
`CaseStore` loads the case, then the evidence for that revision by number, the approval preview, the sources and the
reference data (once per version). Every load carries a generation; navigation, a write or a newer load bumps it and
aborts in-flight requests, and answers from an older generation are dropped. `inconsistency()` refuses evidence for
another revision or report and a preview for another revision or report; a mismatch keeps the screen refreshing and
reads again. Approval is enabled only with `case.approve`, consistent resources, no refresh, no pending validation and
the server's `ready`. Pending validation polls at 1, 1.5, 2.5 then 4 s.

### Corrections and 409s
The tray survives every refusal. `STALE_REVISION` shows the server's diff; "Apply to revision N" is enabled only after
the reviewer ticks that they reviewed it and only if N is still current, and price acceptances are rebuilt from the
newer report first (dropped if they no longer apply, flagged if rebound). `CASE_FROZEN`, `CASE_REJECTED`,
`CASE_IS_REPEAT`, `CASE_LINK_CLOSED`, `REOPEN_REQUIRES_PROOF`, `NO_DRAFT`, `CARRY_FORWARD_REQUIRED`,
`REOPEN_BLOCKED_BY_CONFLICT`, `SUBMISSION_CONFLICT` and `EXTERNAL_AMENDMENT_REQUIRED` explain and offer no resubmit.
`VALIDATION_PENDING` says to wait. Item refusals are shown on their item; `ACCEPTANCE_MISMATCH` offers the server's
figures. Transcription evidence is chosen from any segment of the case's own original (PDF boxes in pick mode, a
segment list otherwise), not only from the field's existing citations.

### Approval
The panel renders `GET /approval`: the exact payload, its revision, report, facts age and the server's refusals.
Approve needs a confirm step and posts revision, report_id, payload_sha256 and a `client_request_id` fixed to those
three. A lost answer offers "Retry the same approval" with the same id, which the server replays. Refusals
(`REPORT_SUPERSEDED`, `PAYLOAD_CHANGED`, `NOT_READY`, ...) say why; `PAYLOAD_CHANGED` shows the current payload.

### Sources
- PDF: the page with a box on each resolved reference; references without geometry say so and fall back to the quote.
- Pasted text: the original, marked by code-point offsets, only where the offsets reproduce the segment's text.
- XLSX and .eml (until RC1-755) and any fallback: the page or cell and the segment text with the quote marked.
- An unresolved reference is labeled "Not source-confirmed: REASON" and never highlighted.
- One presigned link per click; bytes fetched with credentials omitted and no referrer, verified against their
  SHA-256 before display. A 429 disables "Open original" for Retry-After; expired links and hash mismatches say so.
- Bytes are held in an LRU cache bounded at 32 MiB for the whole session (an original over the budget is not kept),
  cleared on sign-out and on any 401.

### Contract fixtures
`scripts/gen_web_fixtures.py` runs one scripted case through the real API in process (fresh database and bucket,
stubbed extraction, recorded ERP facts) and writes 27 answers to `web/test-fixtures/`, normalizing UUIDs (keys too),
hashes, timestamps, ages and presigned URLs. `--check` runs in the CI `test` job with the services. The fixtures are
typed against `web/src/api/types.ts` and their facts asserted in `contract.test.ts`.

### CI
- `web`: npm ci, `npm audit --omit=dev --audit-level=high`, typecheck, Vitest, build, upload `web-dist`.
- `browser` (needs `web`): downloads that artifact, compose, Playwright Chromium, `HARBOR_BROWSER=1` and
  `HARBOR_WEB_DIR` pointing at it. Browser tests are collected only with `HARBOR_BROWSER=1`, and the session fails if
  none passed or any skipped.

## Measured, no model spend
- PDF overlays on the reportlab fixture at scale 1.5, headless Chromium, DPR 1: 24 segment boxes, ink outside a box at
  most 0.25 px, left and right edge gap at most 1.50 px. Pinned at 1.0 px and 2.0 px.
- Python suite 904 passed (873 before). Vitest 35. Browser 6: CSP and PDF; correct, then Revalidating with Approve
  disabled, then blocker cleared, revalidate, approve, lost-answer retry with the same request id (one approval, one
  intent); viewer; stale correction; unresolved reference; hash mismatch.
- Build: app bundle 719 kB (218 kB gzip), pdf.js worker 1.27 MB, CSS 4.4 kB. No source maps.

## Consequences
- The inbox, clarifications and the full accessibility pass stay in RC1-756. Controls have labels and text status
  badges, but no audit has been done.
- Full XLSX and .eml viewers are RC1-755.
- Limits: pdf.js JPX and wasm image decoders are not enabled (`wasm-unsafe-eval` is not granted), so PDFs that use
  JPEG 2000 images may render without them; `npm run dev` serves no standard fonts and no CSP, so the production build
  is the one tested.
- The screen adds a Node toolchain to CI and to the image build stage; the runtime image still holds only Python and
  static files.
- No deploy (RC1-757).

## Addendum: added and removed lines (RC1-769)

Status: Accepted (RC1-769, 2026-12-11, after implementation review of PR #42). It implements ADR 0027's contract on
this screen and changes no API.

Reid approved the plan on 2026-12-11 with four adjustments: instruction-added lines are priced derived with nothing to
accept; a correction stranded by a removal is tested against the server's 422 LINE_REMOVED; removed lines are left
out of every count and of the focus order; and evidence lookup by stable ID leaves unedited cases unchanged.

### Decision
- **Rows by stable line ID** (`lineRows` in `case/model.ts`): the extracted draft lines in order (ID = `line_id`,
  else position), then the lines `revision.line_edits` added, in order. Nothing is inferred: a line is removed when
  the revision holds a removal for it.
- **An added line** is labeled `Added: <basis>@r<N>` and shows the add's values with the usual field controls. A line
  added by instruction has no document text: a correction on it defaults to instruction and transcription is disabled
  (the server would refuse it), and its price shows as derived, with no acceptance offered.
- **A removed line** stays in place, struck through, labeled `Removed: not in order`, with revision, basis, actor,
  reason, finding (transcription removals only) and the removal's evidence as text. Its interpreted columns show no
  values. It has no controls and no focus stop. The subtotal, payload and blocker count are the server's, so it is
  counted nowhere.
- **Evidence by ID**: a field's references are found at the draft line holding that ID, or at the add that created
  it (`line_edits[k].fields.<field>`), never at a position. For unedited cases, ID and position are the same, so
  nothing changes.
- **The stale-revision diff** shows a whole-line entry (path `lines.N`, field `line`) as `Line N added/removed
  (<basis>@r<N>)`, with a readable summary of the line on each side instead of JSON.
- **A correction stranded by a removal** stays in the tray. Once the revision that removed its line is on screen, it
  names the removal and blocks Save and Apply until the reviewer removes it. The server refuses the same item as 422
  LINE_REMOVED whether or not line editing is on. Candidate comparison, source picking and a selection on a removed
  line close on refresh.
- **No add or remove actions** on this screen. They stay with RC1-756, with the inbox and the accessibility pass.

### Gate
`HARBOR_LINE_EDITS` stays unset in every deployment. This story removes the reason it had to: the screen no longer
hides added lines or shows removed ones as active. Turning it on is a separate decision. No deploy (RC1-757).

### Measured, no model spend
- Vitest 51 (41 before). The two RC1-763 fixtures are rendered through the screen and the tray, and three answers
  were added to `scripts/gen_web_fixtures.py`: the line-edit case's evidence and approval preview, and the 422
  LINE_REMOVED. File names sort before the older fixtures, so the normalizer renumbers placeholder hashes in nine
  existing files; no other content changes.
- Browser 9 (8 before): `tests/browser/test_line_edits.py` covers a stale correction, then a removal, the stranded
  correction, the order pane and the payload. Against main's build it fails on the first new assertion. On main the
  diff shows JSON, line 3 is missing and line 2 shows as active with its correction controls.
