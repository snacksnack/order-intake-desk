"""RC1-884: ADR 0033 cost telemetry carried through the Helm deployment - agentless, app-emitted, off by
default. CI carries no Datadog credential: these tests prove the OFF path end to end (outbox rows written,
sends recorded `disabled`, the Pod's flush CLI refuses without a key) and prove by render what turning it on
wires up. The on path's live evidence (env-tagged order_intake.* points in Datadog under a NEW env such as
k8s-demo) is the operator's acceptance step, not a CI concern."""

import subprocess

from harbor.cost_telemetry import Config, send_case
from tests.kubernetes import harness

CHART = str(harness.REPO / "charts" / "order-intake-desk")
EXAMPLE = str(harness.REPO / "charts" / "order-intake-desk" / "examples" / "local-kind.yaml")


def render(*extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(["helm", "template", "probe", CHART, "-f", EXAMPLE, *extra],
                          capture_output=True, text=True)


def test_render_wires_datadog_only_when_enabled():
    off = render()
    assert off.returncode == 0, off.stderr
    assert "DD_" not in off.stdout, "a disabled profile must carry no Datadog configuration at all"

    on = render("--set", "datadog.enabled=true", "--set", "datadog.env=k8s-demo",
                "--set", "datadog.existingSecret=datadog-credentials")
    assert on.returncode == 0, on.stderr
    assert 'DD_SITE: "datadoghq.com"' in on.stdout
    assert 'DD_ENV: "k8s-demo"' in on.stdout
    assert on.stdout.count("DD_API_KEY") == 2, "the key goes to the API and the worker, nowhere else"
    assert on.stdout.count('name: "datadog-credentials"') == 2
    assert 'key: "dd-api-key"' in on.stdout

    # Misconfiguration fails at render, not at runtime: enabled needs an env name and a Secret reference.
    assert render("--set", "datadog.enabled=true",
                  "--set", "datadog.existingSecret=datadog-credentials").returncode != 0
    assert render("--set", "datadog.enabled=true", "--set", "datadog.env=k8s-demo").returncode != 0


def test_without_a_key_sends_are_recorded_disabled(cluster, api, runner_settings, harbor_dsn):
    """The outbox row is written by the extraction outcome against the deployed database; with no writer the
    send is recorded `disabled` - and a `disabled` row never blocks a later flush (runbook)."""
    (case,) = harness.prepare_cases(cluster, api, runner_settings, harbor_dsn, 1)
    with harness.connect(harbor_dsn) as conn:
        conn.autocommit = True
        row = conn.execute("SELECT cost_usd FROM cost_emissions WHERE case_id = %s",
                           (case["case_id"],)).fetchone()
        assert row is not None, "the extraction outcome must write the cost emission outbox row"
        assert send_case(conn, case["case_id"], None, Config.from_env()) == "disabled"
        sends = conn.execute("SELECT result, detail FROM cost_emission_sends WHERE case_id = %s",
                             (case["case_id"],)).fetchall()
        assert [(s["result"], s["detail"]) for s in sends] == [("disabled", None)]


def test_pod_flush_refuses_without_a_key(cluster):
    """The runbook's recovery path for a worker lost between commit and send runs inside the worker Pod. In
    this profile no Datadog secret exists, so the CLI must refuse loudly instead of marking anything."""
    cluster.scale_workers(1)
    out = cluster.kubectl("exec", f"deploy/{cluster.app_fullname()}-worker", "-c", "worker", "--",
                          "/app/.venv/bin/python", "-m", "harbor.cost_telemetry", "flush", check=False)
    assert out.returncode != 0
    assert "DD_API_KEY is not set" in out.stderr + out.stdout
