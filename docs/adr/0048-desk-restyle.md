# 48. The review desk in the hihelloreid.com style

Status: Accepted (RC1-819, 2026-12-14). Reid left the styling calls to the implementer, with one bar: it should look
like hihelloreid.com and look professional. The design is the RC1-819 canvas (tokens, components, mockups), built
from the brief in `docs/design/rc1-819/`.

## Context
The desk had a navy header and system-ui type, with blue boxes on everything. Recorded demos link to it from
hihelloreid.com/work, so a visitor should feel they are in the same place. The brief lists the site's tokens, the
problems to fix, and the names the browser tests and demo recorder depend on.

## Decision
1. **The site's tokens, as CSS variables in `web/src/styles.css`:** paper ground, ink for anything a reviewer reads,
   muted for body text, hairlines instead of cards or shadows, one blue accent for the dot, focus, selection,
   primary button and evidence boxes. Three darker text shades are added for text on the site's tinted grounds
   (`accent-ink`, `caution-ink`, `success-ink`), because the site's info and caution pairs are under 4.5:1 at chip
   size.
2. **Two faces.** Space Mono for labels, headings, codes, SKUs, numbers, dates and hashes; Space Grotesk (the site's
   own companion face) for prose: descriptions, product names, addresses and messages. All mono wrapped long
   descriptions to three or four lines in the dense lines table. Both are bundled with the build (`@fontsource`,
   SIL OFL), so the screen's CSP stays `font-src 'self'`.
3. **Red is for blockers only.** A blocker is a red, square-cornered mark with a square glyph and its code; a warning
   is an amber fill with a triangle and says it does not stop approval; a field marker that a blocker cites keeps the
   red mark. Refusals and errors (a stale approval, a save refused, a request that failed) are ink, because they are
   about timing, not the order. Every state has words and most a glyph, so color is never the only signal.
4. **Fixes from the brief:** statuses and intent states in words (the raw value stays in `data-status`); short local
   times with the ISO value in `<time dateTime>`; freshness in minutes; the reason Approve is off listed once (the
   list is the button's description); Correct shown on row hover or focus; the source pane folds to one line until
   something is selected or opened; the lines table fits its column at 1440 px; a quiet synthetic-data label in the
   top bar; hashes in full with a Copy button.
5. **Names kept:** every class, data attribute, test ID and button name in the brief, and the text the demo
   recorder waits for ("Status: ...", "too old to approve", "Checks complete").

## Consequences
- Not built from the mockups, to keep this a restyle: the header as a written/interpreted pair of columns, the
  compact approval rail while evidence is open, and the candidate picker's reasons. The current structure keeps its
  meaning; those are candidates for a later story.
- The demo videos (ADR 0046) are re-recorded on this style.
- In `vite dev` the case screen never loads: StrictMode's double mount disposes the case store, and the second mount
  calls `load()` on the disposed store. The production build is unaffected. Not fixed here.
- Tests: the Vitest suite and the Playwright browser tests run unchanged except one expectation: "Not stated" now has
  the plain tone, not info.
