"""Every text-like column is classified on purpose (RC1-775, ADR 0032 section 4). A new column fails here until it is
listed in columns.py as AUTHORIZED, REVIEWER_TEXT or OPERATIONAL; a listed column that no longer exists fails too."""

from tests.integration.telemetry.columns import AUTHORIZED, OPERATIONAL, REVIEWER_TEXT
from tests.integration.telemetry.surfaces import text_columns


def test_every_text_column_is_classified_exactly_once(settings):
    schema = set(text_columns(settings.database_url))
    classes = [set(AUTHORIZED), set(REVIEWER_TEXT), set(OPERATIONAL)]
    listed = set().union(*classes)
    assert not schema - listed, f"classify in tests/integration/telemetry/columns.py: {sorted(schema - listed)}"
    assert not listed - schema, f"these classified columns no longer exist: {sorted(listed - schema)}"
    assert sum(len(c) for c in classes) == len(listed), "a column is in more than one class"


def test_every_authorized_column_says_why():
    assert all(reason.strip() for reason in AUTHORIZED.values())
