# Order Intake & Exception Desk

Turns a messy customer purchase order into a confirmed order in a sandbox ERP: every extracted field is traceable
to the source, ambiguity becomes a reviewable exception, a human approves the exact payload, and submission
survives lost responses without duplicate orders. Epic RC1-738.

**Everything here is synthetic.** Harbor Office Supply, its customers, people, addresses, catalog, prices and
stock are fictional, and no real orders are accepted.

## The demo business

Harbor Office Supply is a fictional B2B office-supplies distributor with one warehouse, USD pricing and three
customers, each with its own input format and typical failure:

| Customer | Format | Typical failure |
|---|---|---|
| Whitlock & Marsh LLP (law firm) | text PDF purchase orders on Harbor SKUs | stale quoted prices, unsupported charges |
| Calder Valley Unified School District | `.xlsx` order template, its own item codes | leading-zero POs, one ship-to per school, discontinued codes |
| Bright Harbor Dental Group | informal email | ambiguous products and pack sizes, missing PO, forwards and resends |

## Layout

```
harbor/              domain core: reference loader, money and document arithmetic, units, cost guard
harbor/parsing/      PDF, pasted text, .eml and .xlsx into locatable segments
harbor/extraction/   extraction contract, prompt, evidence verifier, guarded model call
reference/v1/        versioned reference data and MANIFEST.json (catalog, customers, prices, packaging, stock)
fixtures/            customer-facing documents rendered from the canonical cases, plus the order template
eval/canonical/      hand-written expected orders and exceptions (application code cannot read eval/)
eval/manifests/      frozen dev and held-out manifests, SHA-256 for every case and artifact
eval/extraction/     extraction gold for the dev cases (what each document says)
eval/results/spike/  Gate 0 spike records, scores and the spend ledger
config/              model price tables, model budget and caps (proposed), release targets (proposed)
docs/gate-0.md       Gate 0 contract freeze: profile, rules, targets, model and cost budget, split
docs/adr/            architecture decisions
docs/spike/          Gate 0 extraction spike report
docs/schemas/        extraction contract schema and real example outputs
scripts/             reference generator, fixture renderer, extraction gold, spike runner
```

## Commands

```sh
uv sync --all-groups
uv run pytest                                # rules, reference integrity, fixtures, eval boundary
uv run python scripts/gen_reference.py       # regenerate catalog, prices, inventory and MANIFEST.json
uv run python scripts/render_fixtures.py     # re-render fixtures and freeze manifests (--check in CI)
uv run python scripts/gen_extraction_gold.py # regenerate PDF and .xlsx extraction gold (--check in CI)
uv run python scripts/spike.py run --model claude-haiku-5-5 --effort medium --repeat 1   # paid calls, ledger-capped
uv run python scripts/spike.py report        # score runs, apply ADR 0009's rule, write docs/spike results
```
