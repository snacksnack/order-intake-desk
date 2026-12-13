"""Authoring checks a held-out generator runs on every case it builds (RC1-813).

heldout-3's generator did not add the products of its generated bad-unit, invalid and discontinued lines to the
products already taken, so 4 cases order one product on two lines and 3 order a product beside a line that could
mean it (eval/heldout/notes-rc1-809-r3-heldout-3.md). heldout-3 is frozen and keeps them. A later generator must:

- add every product a special line uses, and every candidate of an ambiguous line, to its taken set before it
  draws regular lines, and
- call `assert_distinct_products` on each case in `build()`, so a repeat stops the run instead of reaching the set.

tests/test_heldout_repeats.py runs the same check on dev and on every held-out manifest after heldout-3.
"""


def repeated_products(lines: list[dict]) -> list[str]:
    """Where an expected order names one product twice: on two lines, or as one line's product and another
    line's candidate. Lines without a product (sku None) and without candidates are never a repeat."""
    seen: dict[str, int] = {}
    found = []
    for line in lines:
        sku = line.get("sku")
        if sku is None:
            continue
        if sku in seen:
            found.append(f"{sku} on lines {seen[sku]} and {line['line']}")
        else:
            seen[sku] = line["line"]
    for line in lines:
        for sku in line.get("candidates") or []:
            if sku in seen and seen[sku] != line["line"]:
                found.append(f"{sku} on line {seen[sku]} is a candidate of line {line['line']}")
    return found


def assert_distinct_products(case: dict) -> None:
    found = repeated_products(case["expected"]["lines"])
    if found:
        raise AssertionError(f"{case['case_id']} repeats a product: " + "; ".join(found))
