"""The validation pipeline of open-finance-api-readiness as Airflow DAGs (decision 69).

ci_pipeline         what CI runs after the platform is up: a validation run with its checks and
                    business rules, its detection report gated; the operational history and job;
                    the limits run and job. One DAG run, so one table of durations.
validation_run      a validation run with its checks and the business rules (make validate
                    validator-smoke telemetry-smoke business-rules)
detection_report    the detection report over runs, gated (make report-smoke RUNS=...)
operational         a history and the operational job over it, gated (make history operational-smoke)
limits              a limits run, its check and the limits job, gated (make limits limits-smoke limits-report)

On demand only (no schedule). The tasks call ofar_ops, the code make runs too, and the
SparkApplications of the repository; the Spark jobs go one at a time (the `spark` pool), the
other steps beside them. Two of these DAGs must not run at once: they share the proxies and the
transmitters (max_active_runs only holds within a DAG).
"""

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
    # The limits load restarts the first transmitter: after the walk and its checks.
    validation >> p.report_task(run_id)
    validation >> p.limits_group()
    # Independent of the walk: its Spark jobs wait for the pool only.
    p.operational_group()

with DAG("validation_run", description="A validation run, its checks and the business rules", **COMMON):
    p.walk_group(checks=True)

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
    },
    **COMMON,
):
    p.operational_group("{{ params.seed }}", "{{ params.minutes }}", "{{ params.per_minute }}")

with DAG(
    "limits",
    description="A limits run, its check and the limits job, gated",
    params={"seed": Param(42, type="integer", minimum=1)},
    **COMMON,
):
    p.limits_group("{{ params.seed }}")
