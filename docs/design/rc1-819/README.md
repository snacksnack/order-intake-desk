# RC1-819 design brief: the review desk in the hihelloreid.com style

For Claude Design. Upload this file and the screenshots in this folder, then paste the prompt at the end.

Everything in the app is synthetic: Harbor Office Supply, its customers and their orders are fictional. In the
screenshots, the signed-in user is hidden (grey bar, top right, and "[user id hidden]").

## What the app is

The review desk turns a customer's purchase order (a PDF or a pasted email) into an order in an ERP. A model reads
the document, code checks it, and a person reviews and approves the exact order before it is sent. The screens are
for that person: an order-desk reviewer at a fictional office-supplies distributor. They work at a desktop, at
1280 to 1440 px wide, and read every number carefully. Dense is fine; ambiguous is not.

It is also a portfolio piece, shown in recorded demos linked from hihelloreid.com/work. A visitor going from the
site to a demo should feel they are in the same place.

## The look to match

Screenshots: `site-home.png`, `site-work.png` (and `-full` versions). Source of truth: `reid_basic`
(`src/testbed/testbed.css`, `src/components/ProjectIndex.css`, `src/pages/ProjectPage.css`, `src/index.css`).

**Colors**

| Token | Hex | Use on the site |
|---|---|---|
| paper | `#fafaf7` | page background |
| white | `#ffffff` | buttons, inputs, raised surfaces |
| ink | `#16150f` | headings, names, strong text, hover borders |
| muted | `#55534c` | body text |
| faint | `#6b6b66` | kickers, secondary labels |
| hair | `#e4e3dd` | every rule and border |
| track | `#f0efe9` | current nav item, bar tracks |
| hover | `#fbfbf8` | row hover |
| blue | `#2f6bff` | the one accent: status dot, links, primary button outline, focus ring |
| blue tint | `#f2f6ff` | primary button hover |
| red | `#c0392b` | the critical path in charts |
| success | `#0f7b3f` on `#e7f4ec` | positive state |
| info | `#0f62fe` on `#eaf0ff` | neutral information |
| caution | `#9a6700` on `#fdf3e2` | "worth knowing, not disqualifying" |

**Type.** Space Mono (Google Fonts, 400 and 700) for everything; line height 1.55. Body text is about 0.84 to
0.9 rem in muted. Names and headings are 700 in ink. Small labels ("kickers", section labels, the status bar,
buttons) are uppercase, 0.6 to 0.72 rem, letter-spacing 0.06 to 0.1 em.

**Structure.** "Hairlines carry the structure; no cards, no radius, no shadow" (the /work index). Rows separated by
1 px hair rules; section titles uppercase ink with a 1.5 px ink rule under them. A sticky status bar at the top:
uppercase mono, 11 px, a 7 px blue dot, hair rule below.

**Controls.** Buttons: white, 1 px hair border, 4 to 6 px radius, uppercase mono 11 px or 0.8 rem; hover turns the
border ink. Current item: ink border on `#f0efe9`. Primary: blue border and blue text, blue-tint hover. Focus:
2 px blue outline. Links: blue, underline on hover.

## The screens

| Screenshot | Screen and state |
|---|---|
| `app-inbox.png` | Review inbox: search, state filter, sort, retired-dataset toggle, a table of cases |
| `app-case-ready.png` | Case screen, a clean order, no blockers, ERP facts too old (approve disabled until revalidated) |
| `app-case-evidence-open.png` | Case screen with a field selected: the source pane shows the PDF page with the quoted text highlighted |
| `app-case-price-mismatch.png` | One blocker (PRICE_MISMATCH) with its action |
| `app-case-missing-po.png` | Three blockers, warnings, and the reasons approval is refused |
| `app-case-unsupported-terms.png` | An order the desk will not take (UNSUPPORTED_TERMS) |
| `app-case-forwarded-email.png` | A pasted email: no PDF, the source is text segments; customer unresolved |
| `app-confirm.png` | The confirm step: "this exact order will be sent", the payload hash, Confirm or Cancel |
| `app-case-submitted-clean.png` | Approved and confirmed by the ERP: approval record, hashes, idempotency key |
| `app-case-submitted-after-corrections.png` | Submitted after three corrections: corrected values marked, blocker history |

Not in the screenshots, but part of the screen and needing a design:
- **Candidate picker:** choosing a customer, address or product from listed candidates, with a reason and evidence.
- **Corrections tray:** prepared corrections before they are saved as a new revision; a "changed since you
  started" conflict; added and removed lines shown as a diff (line edits are switched off in the deployment).
- **Submission states** in the approval area: submitting, outcome unknown (the ERP's answer was lost and the
  desk is checking), submitted, held for a person.
- **Errors and refusals:** a stale approval refused because someone saved a newer revision; a save refused
  because the case changed underneath.

There is no upload screen: orders arrive through the API. Out of scope here.

## What every screen must still show

Restyle, do not remove. Each of these is part of the product's argument:
- **Two columns of truth for every field:** "as written in the document" and "as interpreted", and which one a
  value is. Markers today: Missing, Not stated, Not source-confirmed, Unresolved, Interpreted, Derived, Corrected.
- **Evidence:** any field opens the original at the quoted text.
- **Blockers vs warnings:** a blocker stops approval and says what clears it; a warning does not. They must never
  look alike. Use red for blockers only, caution amber for warnings.
- **The approval is exact:** revision, validation report and payload hash are visible before and after
  confirming. Hashes are long; they may wrap or truncate with a copy affordance, but the full value must be
  reachable on screen.
- **Status** of the case and of the submission, always visible.
- **Freshness:** when the ERP facts were read and whether they are too old to approve.
- **The synthetic label:** the app has none today. Add a quiet one (the site's status-bar style suits it), for
  example "SYNTHETIC DATA: HARBOR OFFICE SUPPLY IS FICTIONAL".

## Problems in the current screens (fix while restyling)

- The lines table is wider than its column and clips the "Product interpreted" column (every case screenshot).
- Statuses are raw codes (`draft_ready`); timestamps are raw ISO (`2026-12-14T17:21:30.141934+00:00`); ages are
  in seconds ("12174 s old").
- The reason approve is disabled is printed twice (as a list item and under the button).
- "Correct" buttons under every value make the order table noisy; consider showing them on row hover or focus.
- The source pane is empty until something is selected, but takes a third of the width.
- The navy header has no relation to the site.
- Badges (blue-outlined boxes) are used for everything, so nothing stands out.

## Constraints

- **Build target:** React + plain CSS (`web/src/styles.css`, one stylesheet). No CSS framework.
- **Keep these names,** or the browser tests and demo recorder break (changing one means changing them too):
  - classes: `case-screen`, `source-pane`, `draft-pane`, `blockers-pane`, `approval-pane`, `approved`, `payload`,
    `lines-table`, `cell-button`, `blocker-head`, `candidates`, `pick-list`, `tray`, `tray-item`, `conflict`,
    `error`, `status-bar`, `badge` (`block`, `warn`, `info`), `primary`, `pdf-page`, `pdf-box` (`evidence`,
    `pickable`, `picked`), `diff-line-added`, `diff-line-removed`, `hash`, `top`, `who`;
  - data attributes: `data-line`, `data-page`, `data-painted`, `data-refreshing`, `data-revision`, `data-segment`,
    `data-state`, `data-status`, `data-tab`, and the test IDs `approved-hash`, `command-hash`, `confirm-hash`;
  - button names: Approve, Confirm approval, Cancel, Revalidate, Correct, Open original, Save as a new revision.
- **Accessibility:** text contrast at least WCAG AA (mono at small sizes needs the ink or muted colors, not faint,
  for anything a reviewer must read); visible focus everywhere; color is never the only signal (blockers keep
  their code and label).
- **Copy:** US English, no em dashes.
- **Legibility over fidelity:** Space Mono at 0.84 rem across a dense table may be hard to scan. If so, say so and
  propose how to keep the site's feel (mono labels, codes, hashes and headings; a tighter body size or a second
  face for table text). Reid decides.

## What to produce

1. A token sheet: colors, type scale, spacing, borders, focus, mapped to the site's values above.
2. Components with all states: buttons (primary, secondary, disabled), field markers, blocker vs warning, status
   chips, cell buttons (default, hover, selected), the evidence highlight, the candidate picker, the tray.
3. Mockups at 1440 px: the inbox; the case screen blocked (`app-case-missing-po.png`), ready
   (`app-case-ready.png`), with evidence open, and submitted (`app-case-submitted-clean.png`); the confirm step;
   the outcome-unknown state.

## Prompt to paste

> Restyle an internal order-review web app so it matches my personal site, hihelloreid.com (screenshots
> `site-home.png`, `site-work.png`). The brief (README.md) lists the site's colors, type and structure: warm paper
> background, ink text, Space Mono, hairline rules instead of cards, one blue accent, uppercase mono labels. The
> app screenshots (`app-*.png`) show every screen and state today. Keep every piece of information they show,
> keep blockers and warnings clearly different, fix the problems the brief lists, and respect its constraints
> (class names, button names, accessibility, no em dashes). Produce a token sheet, the components with their
> states, and mockups of the inbox, the case screen (blocked, ready, evidence open, submitted), the confirm step
> and the outcome-unknown state, at 1440 px wide. If Space Mono hurts legibility in the dense tables, show the
> problem and propose an alternative rather than silently choosing one.
