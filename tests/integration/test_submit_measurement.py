"""Measurement (RC1-748): every approvable frozen dev command, sent by the worker's own dispatch function to the
sandbox, counted at the destination. No model spend: the 36 frozen Haiku 5.5 extractions are replayed through the
production build (tests/test_submission.py), and only the dataset is set to the sandbox's.

Two passes, both read from the destination's tables:

- **Isolated:** a fresh destination dataset (fresh stock, no orders) for each run, so no run's stock or order can
  decide another's. Every run must create one order whose receipt verifies against the stored command and hash, and
  whose received bytes hash to the command hash.
- **Shared:** all runs into one fresh dataset, each under its own key, as if every frozen extraction had been
  approved. Runs of one case are the same logical order (same external reference), so the destination must hold
  exactly one order per logical order and answer every later key with EXTERNAL_REFERENCE_EXISTS.
"""

# ruff: noqa: F811  (pytest fixtures imported from other test modules are parameters here by design)

import dataclasses
from collections import Counter

from fastapi.testclient import TestClient

from harbor.erp import ErpAdapter, canonical_bytes
from harbor.hashing import sha256_bytes, sha256_json
from harbor.submission import build_business, command
from harbor.submit_worker import dispatch
from sandbox_erp.app import create_app
from sandbox_erp.db import connect
from tests.integration.test_sandbox_erp import API, admin, http, sandbox  # noqa: F401
from tests.test_submission import APPROVABLE, _runs, inputs_for

# Measured 2026-12-09 (both passes): see ADR 0020.
LOGICAL_ORDERS = 5


def _commands(dataset: str) -> list[tuple[str, dict]]:
    out = []
    for n, run in enumerate(_runs()):
        inputs, report = inputs_for(run)
        if not report.approvable:
            continue
        facts = {**inputs.report["facts"], "detail": {"dataset": dataset}}
        inputs = dataclasses.replace(inputs, report={**inputs.report, "facts": facts})
        business = build_business(inputs)
        out.append((run["case"], command(business.payload, case_id=inputs.case_id, revision=1,
                                          approval_id=f"APR-measure-{n}")))
    return out


def _received(sandbox, dataset: str) -> list[dict]:
    with connect(sandbox.database_url) as conn:
        return conn.execute("SELECT idempotency_key, body_sha256 FROM received_requests WHERE dataset = %s "
                            "ORDER BY id", (dataset,)).fetchall()


def _orders(sandbox, dataset: str) -> tuple[list[dict], dict[str, int]]:
    with connect(sandbox.database_url) as conn:
        orders = conn.execute("SELECT id, external_ref, payload_sha256 FROM orders WHERE dataset = %s",
                              (dataset,)).fetchall()
        reserved = {r["sku"]: r["n"] for r in conn.execute(
            "SELECT sku, sum(base_quantity)::int AS n FROM reservations WHERE dataset = %s GROUP BY sku",
            (dataset,)).fetchall()}
    return orders, reserved


def _need(cmds) -> dict[str, int]:
    need = Counter()
    for _, cmd in cmds:
        for line in cmd["lines"]:
            need[line["sku"]] += line["base_quantity"]
    return dict(need)


def test_measured_every_approvable_frozen_command_creates_one_verified_order_in_isolation(sandbox, http):
    erp = ErpAdapter("http://sandbox", API, client=TestClient(create_app(sandbox)))
    created, cases = 0, Counter()
    for i in range(sum(APPROVABLE.values())):
        dataset = admin(http, "/admin/reset")["dataset"]
        case, cmd = _commands(dataset)[i]
        sha = sha256_json(cmd)
        body, key = canonical_bytes(cmd), f"measure-{dataset}-{i}"
        assert sha256_bytes(body) == sha
        outcome, problems = dispatch(erp, cmd, sha, dataset, body, key)
        assert outcome.kind == "CREATED" and problems == [], (case, outcome.kind, outcome.body, problems)
        orders, reserved = _orders(sandbox, dataset)
        assert [(o["external_ref"], o["payload_sha256"].strip()) for o in orders] == [(cmd["external_ref"], sha)]
        assert reserved == _need([(case, cmd)])
        assert [(r["idempotency_key"], r["body_sha256"].strip()) for r in _received(sandbox, dataset)] == [(key, sha)]
        created += 1
        cases[case] += 1
    assert created == 18 and dict(cases) == APPROVABLE


def test_measured_one_order_per_logical_order_when_every_run_is_sent(sandbox, http):
    erp = ErpAdapter("http://sandbox", API, client=TestClient(create_app(sandbox)))
    dataset = admin(http, "/admin/reset")["dataset"]
    cmds = _commands(dataset)
    kinds, first = Counter(), {}
    for i, (_, cmd) in enumerate(cmds):
        sha = sha256_json(cmd)
        outcome, problems = dispatch(erp, cmd, sha, dataset, canonical_bytes(cmd), f"shared-{dataset}-{i}")
        kinds[(outcome.kind, outcome.detail)] += 1
        if outcome.kind == "CREATED":
            assert problems == [] and cmd["external_ref"] not in first
            first[cmd["external_ref"]] = cmds[i]
        else:
            assert (outcome.kind, outcome.detail) == ("CONFLICT", "EXTERNAL_REFERENCE_EXISTS")
            assert cmd["external_ref"] in first
    logical = {cmd["external_ref"] for _, cmd in cmds}
    orders, reserved = _orders(sandbox, dataset)
    assert len(logical) == LOGICAL_ORDERS == len(orders) == len({o["external_ref"] for o in orders})
    assert kinds == {("CREATED", None): LOGICAL_ORDERS, ("CONFLICT", "EXTERNAL_REFERENCE_EXISTS"): 18 - LOGICAL_ORDERS}
    assert reserved == _need(first.values())          # stock moved only for the orders that exist
    assert len(_received(sandbox, dataset)) == 18
