# 6. Parsers and the evidence check

Status: Accepted (Reid, 2026-12-08, RC1-738 decision log).

## Decision
stdlib `email` for .eml, pdfplumber for PDFs (character boxes as page locators), openpyxl for cell addresses.
Python confirms that each quoted evidence span the model cites exists at its cited locator. A failed check becomes
an exception, not a field.

## Consequences
- Documents go to the model as extracted text with locators, not page images, which also keeps cost down
  (docs/gate-0.md section 5).
