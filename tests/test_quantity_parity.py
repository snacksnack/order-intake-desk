"""The app and the field scorer read written quantities the same way (ADR 0038 decision 6).

Neither imports the other (ADR 0008, ADR 0037 Q2), so this list is what keeps them in step: widen one and this fails.
"""

import pytest

from harbor.resolution import parse_quantity
from scripts.spike import matches

ACCEPTED = [("3", "3"), ("x3", "3"), ("X3", "3"), ("x 3", "3"), ("3x", "3"), ("3 x", "3"), ("×3", "3"),
            ("x2.5", "2.5"), ("two", "2")]
REJECTED = ["3x5", "x3x", "xx3", "x", "3 ea", "qty 3"]


@pytest.mark.parametrize("written,number", ACCEPTED)
def test_both_read_the_same_number(written, number):
    assert str(parse_quantity(written)) == number
    assert matches("quantity", number, written)


@pytest.mark.parametrize("written", REJECTED)
def test_both_refuse_the_same_text(written):
    assert parse_quantity(written) is None
    assert not matches("quantity", "3", written)
