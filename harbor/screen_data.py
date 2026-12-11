"""Read-only data the review screen needs beside the case view (RC1-760, ADR 0026).

- `reference_display(version)`: what a reviewer needs to read and choose products, customers and addresses from one
  reference version (the version a revision pinned). An explicit allow-list of display and selection fields, built
  field by field: never a serialized reference model, so prices, aliases, sender domains and anything added to the
  models later stay out unless listed here.
- `citable_sources(case)`: every original a correction on this case may quote, with its parsed segments as text and
  locators. The case's own originals can back a transcription; an original an applied amendment granted (RC1-761)
  can back an instruction only, never a transcription. Mirrors what harbor.corrections accepts.
"""

import re

from harbor.corrections import citable_sources
from harbor.db import connect
from harbor.reference import REFERENCE_ROOT
from harbor.revisions import reference

_VERSION = re.compile(r"^v\d{1,4}$")


class ScreenDataRefused(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.status, self.code, self.message = status, code, message


def reference_display(version: str) -> dict:
    if not _VERSION.match(version) or not (REFERENCE_ROOT / version).is_dir():
        raise ScreenDataRefused(404, "NOT_FOUND", "No such reference version.")
    ref = reference(version)
    return {
        "version": ref.version,
        "products": [{
            "sku": p.sku, "description": p.description, "status": p.status, "base_unit": p.base_unit,
            "units": [{"unit": k.unit, "base_units": k.base_units} for k in p.packaging],
            "price_unit": p.price_unit, "replaced_by": p.replaced_by,
        } for p in ref.products],
        "customers": [{
            "id": c.id, "name": c.name, "account_number": c.account_number,
            "addresses": [{"id": a.id, "label": a.label, "lines": list(a.lines), "city": a.city, "state": a.state,
                           "postal_code": a.postal_code, "ship_to_ref": a.ship_to_ref} for a in c.addresses],
        } for c in ref.customers],
    }


def case_sources(database_url: str, case_id: str, scope: str) -> dict:
    with connect(database_url) as conn:
        if conn.execute("SELECT 1 FROM cases WHERE id = %s AND scope = %s", (case_id, scope)).fetchone() is None:
            raise ScreenDataRefused(404, "NOT_FOUND", "No such case.")
        sources = citable_sources(conn, case_id)
    out = []
    for sha, src in sources.items():
        out.append({"sha256": sha, "own": src.own, "transcription_allowed": src.own, "case_id": src.case_id,
                    "position": src.position, "parser_version": src.parser_version, "kind": src.document.kind,
                    "segments": [{"id": s.id, "text": s.text, "locator": s.locator} for s in src.document.segments]})
    out.sort(key=lambda s: (not s["own"], s["case_id"], s["position"]))
    return {"case_id": case_id, "sources": out}
