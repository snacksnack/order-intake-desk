from decimal import Decimal

from harbor.spend import SpendLedger


def test_ledger_enforces_total_and_invocation_caps_across_invocations(tmp_path):
    path = tmp_path / "ledger.jsonl"
    first = SpendLedger(path, total_cap=Decimal("1.00"), invocation_cap=Decimal("0.60"))
    assert first.authorize(Decimal("0.50"))
    first.record(Decimal("0.50"))
    assert not first.authorize(Decimal("0.15"))  # would cross the $0.60 invocation cap

    second = SpendLedger(path, total_cap=Decimal("1.00"), invocation_cap=Decimal("0.60"))
    assert second.total == Decimal("0.50")  # prior invocations count toward the total
    assert second.authorize(Decimal("0.40"))
    second.record(Decimal("0.40"))
    assert not second.authorize(Decimal("0.15"))  # would cross the $1.00 total
    kinds = [line.split('"kind": ')[1].split('"')[1] for line in path.read_text().splitlines()]
    assert kinds == ["call", "refused", "call", "refused"]  # refusals are recorded too
