"""The validation pipeline of open-finance-api-readiness as Airflow DAGs (decision 69).

ci_pipeline         what CI runs after the platform is up: a validation run with its checks and
                    business rules, its detection report gated; the revocation scenario; the
                    operational history and job; the limits run and job. One DAG run, so one
                    table of durations.
validation_run      a validation run with its checks and the business rules (make validate
                    validator-smoke telemetry-smoke business-rules)
detection_report    the detection report over runs, gated (make report-smoke RUNS=...)
operational         a history and the operational job over it, gated (make history operational-smoke)
limits              a limits run, its check and the limits job, gated (make limits limits-smoke limits-report)
revocation          the revocation scenario (decision 73): how long each Accounts endpoint takes to
                    refuse a revoked consent, failed unless pass (make revocation)

campaign            a detection campaign (decision 70): a validation_run per seed with a preset's
                    rates, one detection report over all, CI's settings put back (make campaign,
                    focused-campaign, payments-campaign, status-campaign, institutions-campaign)
operational_campaign  an operational run per seed, one detection report over all, gated
limits_campaign     a limits run per seed, one detection report over all, gated

benchmark           the scale benchmark (decision 71): history and walk points one at a time,
                    the Spark jobs' event logs on, then time, memory and storage per point
                    (make benchmark)

On demand only (no schedule). The tasks call ofar_ops, the code make runs too, and the
SparkApplications of the repository; the Spark jobs go one at a time (the `spark` pool), the
other steps beside them. Two of these DAGs must not run at once: they share the proxies and the
transmitters (max_active_runs only holds within a DAG).
"""

import json
from datetime import datetime

from airflow.sdk import DAG, Param

from ofar_ops import pipeline as p

COMMON = dict(
    start_date=datetime(2026, 12, 1),
    schedule=None,
    catchup=False,
    max_active_runs=1,
    tags=["ofar"],
)

with DAG("ci_pipeline", description="CI's validation pipeline, from the walk to the limits job", **COMMON):
    validation, run_id = p.walk_group(checks=True)
    # The limits load restarts the first transmitter: after the walk and its checks, and after
    # the revocation scenario (it needs the transmitter's consents to stay).
    validation >> p.report_task(run_id)
    validation >> p.revocation_task() >> p.limits_group()
    # Independent of the walk: its Spark jobs wait for the pool only.
    p.operational_group()

# What a benchmark's run passes to the runs it triggers (decision 71): the Spark jobs' event logs
# on and tagged; a walk's deadline. Off and empty otherwise: as before.
BENCHMARK = {
    "event_log": Param(False, type="boolean", description="the Spark jobs' event logs (the benchmark)"),
    "benchmark": Param("", type="string", description="the benchmark this run belongs to"),
    "point": Param("", type="string", description="the benchmark's point this run measures"),
}
WALK_DEADLINE = {"walk_deadline": Param(900, type="integer", minimum=60, description="seconds the walk may take")}

with DAG(
    "validation_run",
    description="A validation run, its checks and the business rules",
    params={
        "seed": Param(None, type=["null", "integer"], description="the proxy's defect seed (none: as it is)"),
        "run_id": Param("", type="string", description="the run id, with a seed"),
        "rates": Param(None, type=["null", "object"], description="the proxy's defect rates (none: its defaults)"),
        **BENCHMARK, **WALK_DEADLINE,
    },
    **COMMON,
):
    p.walk_group(checks=True, configure=True)

with DAG(
    "detection_report",
    description="The detection report over validation runs, gated",
    params={
        "runs": Param(type="string", minLength=1, description="the runs, comma-separated"),
        "name": Param("", type="string", description="the report's name (default: the first run)"),
    },
    **COMMON,
):
    p.report_task("{{ params.runs }}", name="{{ params.name or params.runs.split(',')[0] }}")

with DAG(
    "operational",
    description="A 90-day history and the operational job over it, gated",
    params={
        "seed": Param(1, type="integer", minimum=1),
        "minutes": Param(30, type="integer", minimum=1),
        "per_minute": Param(3, type="integer", minimum=1),
        "report": Param("", type="string", description="the report's name (default: history-s<seed>)"),
        "report_runs": Param("", type="string", description="the report's runs (default: this one)"),
        **BENCHMARK,
    },
    **COMMON,
):
    p.operational_group(
        "{{ params.seed }}", "{{ params.minutes }}", "{{ params.per_minute }}",
        report="{{ params.report or 'history-s' ~ params.seed }}", report_runs="{{ params.report_runs }}",
    )

with DAG(
    "limits",
    description="A limits run, its check and the limits job, gated",
    params={
        "seed": Param(42, type="integer", minimum=1),
        "run_id": Param("", type="string", description="the run id (default: from the seed and the time)"),
        "report": Param("", type="string", description="the report's name (default: the run id)"),
        "report_runs": Param("", type="string", description="the report's runs (default: this one)"),
    },
    **COMMON,
):
    p.limits_group(
        "{{ params.seed }}", "{{ params.run_id }}",
        report="{{ params.report or ti.xcom_pull(task_ids='limits.load') }}", report_runs="{{ params.report_runs }}",
    )

with DAG(
    "revocation",
    description="The revocation scenario: how long each endpoint takes to refuse a revoked consent",
    params={
        "lag": Param("", type="string", description="the proxy's revocation-lag: seconds or JSON (empty: off)"),
        "settings": Param({}, type="object", description="REVOCATION_DEADLINE, _INTERVAL, _TIMEOUT, _WINDOW, _MAX_GAP"),
    },
    **COMMON,
):
    p.revocation_task()

# Campaigns (decision 70): hours long, so no timeout of their own; make follows them.
PRESETS = list(json.loads((p.ROOT / "infra/campaigns.json").read_text())["presets"])
SEEDS = Param(3, type="integer", minimum=1, description="defect seeds 1..seeds, a run each")
NAME = Param(type="string", minLength=1, pattern="^[a-z0-9][a-z0-9-]*$", description="the report's name")

with DAG(
    "campaign",
    description="A detection campaign: a validation run per seed, one report over all",
    params={
        "seeds": SEEDS,
        "customers": Param(50, type="integer", minimum=1),
        "companies": Param(15, type="integer", minimum=0),
        "preset": Param("reference", enum=PRESETS, description="the rates (infra/campaigns.json)"),
        "rates": Param(None, type=["null", "object"], description="rates instead of the preset's"),
        "name": NAME,
        **BENCHMARK, **WALK_DEADLINE,
    },
    **COMMON,
):
    p.campaign_tasks()

with DAG(
    "operational_campaign",
    description="An operational campaign: a history per seed at the CI volume, one report over all, gated",
    params={"seeds": SEEDS, "name": NAME},
    **COMMON,
):
    p.seeded_campaign_tasks(
        "operational", lambda params, seed, dag_run: (f"history-s{seed}-90d-30x3", {"seed": seed}),
    )

with DAG(
    "limits_campaign",
    description="A limits campaign: a limits run per seed, one report over all, gated",
    params={"seeds": SEEDS, "name": NAME},
    **COMMON,
):
    # A run id of its own per run (the time in it): a campaign run again under the same name does
    # not write over the parts of an earlier one.
    def limits_conf(params, seed, dag_run):
        run_id = f"limits-s{seed}-{params['name']}-{dag_run.run_after:%H%M%S}"
        return run_id, {"seed": seed, "run_id": run_id}

    p.seeded_campaign_tasks("limits", limits_conf)

with DAG(
    "benchmark",
    description="The scale benchmark: time, memory and storage per volume",
    params={
        "name": NAME,
        "history": Param(["30x3"], type="array", items={"type": "string", "pattern": "^[0-9]+x[0-9]+$"},
                         description="history points, minutes x requests per minute"),
        "walk": Param([5], type="array", items={"type": "integer", "minimum": 1},
                      description="walk points, customers (companies: a third)"),
        "walk_deadline": Param(10800, type="integer", minimum=60, description="seconds a walk may take"),
    },
    **COMMON,
):
    p.benchmark_tasks()
