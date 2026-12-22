"""RC1-873: the harness proves a synthetic case travels intake -> stub extraction (external runner) ->
validation and submission by the REAL deployed worker Pods -> one order in the deployed sandbox ERP, and that
no extraction work was left for, or taken by, a normal worker (which carries no paid credentials)."""

from tests.kubernetes import harness


def test_synthetic_case_through_real_pods(cluster, api, runner_settings, harbor_dsn, sandbox_dsn):
    started = harness.db_now(harbor_dsn)
    # 1. No workers while the runner prepares extraction: intake queues the extract job immediately.
    cluster.scale_workers(0)
    case = harness.intake_pdf(api)

    # 2. The runner extracts with the canned client, outside the cluster (ADR 0008: stubs never ship in images).
    ran = harness.stub_extract_all(runner_settings, {case["case_id"]: case})
    assert (case["case_id"], "draft") in ran, ran
    jobs_after_prep = harness.extract_jobs(harbor_dsn)   # prepare left nothing claimable; snapshot for step 5

    # 3. Only now do the normal workers start; validation and submission are theirs, extraction never is.
    cluster.scale_workers(1)
    preview = harness.wait_approvable(api, case["case_id"])
    assert preview["report"]["facts_source"] == "erp", preview["report"]  # validated against the DEPLOYED sandbox
    external_ref = preview["payload"]["external_ref"]

    # 4. Approve through the API; a real worker Pod submits to the real sandbox ERP.
    harness.approve(api, case["case_id"], preview)
    truth = harness.wait_order(sandbox_dsn, external_ref)
    assert len(truth["orders"]) == 1, truth
    assert len({r["idempotency_key"] for r in truth["received"]}) == 1, truth
    harness.wait_case(api, case["case_id"], {"submitted"})

    # 5. No unexpected extraction work reached a Pod: the jobs the runner finished are untouched (same attempt
    # and fencing counts), nothing new was queued, and no case fell into technical_hold (what a worker's dummy
    # model key would produce if it ever extracted).
    assert harness.extract_jobs(harbor_dsn) == jobs_after_prep
    assert harness.held_cases(harbor_dsn, since=started) == []
