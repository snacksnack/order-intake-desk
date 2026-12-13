"""The review screen knows every exception code the server can raise (RC1-760): web/src/case/permitted.json maps each
to what the screen offers. A new code without an entry fails here, so it is never shown with a guessed remedy."""

import json
import re
from pathlib import Path

from harbor.identity import BLOCKING_LINKS

ROOT = Path(__file__).resolve().parent.parent
PERMITTED = json.loads((ROOT / "web" / "src" / "case" / "permitted.json").read_text())
KINDS = {"select_customer", "select_address", "select_product", "set_field", "accept_authoritative_price",
         "revalidate"}
FIELDS = {"po_number", "requested_date", "stated_subtotal", "quantity", "unit", "amount"}   # harbor.draft_views


def emitted() -> set[str]:
    validation = (ROOT / "harbor" / "validation.py").read_text()
    codes = set(re.findall(r'Check\(\s*[^,]+,\s*\w+,\s*\w+,\s*"([A-Z_]+)"', validation))
    for module in ("units.py", "money.py"):   # codes raised there reach reports through Check(..., err.code)
        codes |= set(re.findall(r'"(UNKNOWN_UNIT|INVALID_QUANTITY|TOTAL_MISMATCH)"',
                                (ROOT / "harbor" / module).read_text()))
    return codes | set(BLOCKING_LINKS.values())


def test_every_code_the_server_can_raise_has_an_entry_and_nothing_else_does():
    codes = {k for k in PERMITTED if not k.startswith("_")}
    assert emitted() == codes


def test_entries_name_real_correction_kinds_and_correctable_fields():
    for code, kinds in PERMITTED.items():
        if code.startswith("_"):
            continue
        for kind in kinds:
            name, field, value, *rest = [*kind.split(":"), "", ""]
            assert name in KINDS, (code, kind)
            assert not field or field in FIELDS, (code, kind)
            # A ":null" value is the "no requested date" decision (ADR 0036, RC1-805); only that field takes a null.
            assert value in ("", "null") and not any(rest), (code, kind)
            assert value != "null" or (name, field) == ("set_field", "requested_date"), (code, kind)
