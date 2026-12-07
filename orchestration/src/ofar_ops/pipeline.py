"""The pipeline's pieces as Airflow tasks (decision 69): imported by the DAGs in the Airflow image
and by their tests, never by make (it needs Airflow). The steps themselves are ofar_ops.steps;
the Spark jobs, their SparkApplications of the repository with the arguments make's targets gave.

Each group takes its values as Python values or Jinja strings (the DAGs' params), so that one
definition serves the single-purpose DAGs and ci_pipeline. The campaigns (decision 70) trigger
the single-purpose DAGs, a run per seed, one after the other: the proxies are shared."""

from __future__ import annotations

import copy
import os
from pathlib import Path

import yaml
from airflow.exceptions import AirflowException
from airflow.providers.cncf.kubernetes.operators.spark_kubernetes import SparkKubernetesOperator
from airflow.providers.standard.operators.trigger_dagrun import TriggerDagRunOperator
from airflow.sdk import TaskGroup, get_current_context, task
from airflow.task.trigger_rule import TriggerRule
from kubernetes import client
from kubernetes.client.rest import ApiException

from . import steps
from .cluster import Cluster, load_config

ROOT = Path(os.environ.get("OFAR_ROOT", "/opt/ofar"))
# Where the Spark jobs write their event logs when a DAG run asks for them (the benchmark,
# decision 71): their peaks of memory per executor and the driver, their task metrics.
EVENT_LOGS = "s3a://lakehouse/benchmark/eventlogs"
# Rendered with the DAG run's params: off (as before) unless event_log is set. The job is tagged
# with the benchmark and the point it belongs to (spark.ofar.*, in its Spark properties).
INSTRUMENTATION = {
    "spark.eventLog.enabled": "{{ 'true' if params.get('event_log') else 'false' }}",
    "spark.eventLog.dir": EVENT_LOGS,
    "spark.eventLog.logStageExecutorMetrics": "true",
    "spark.executor.processTreeMetrics.enabled": "{{ 'true' if params.get('event_log') else 'false' }}",
    "spark.executor.metrics.pollingInterval": "{{ '1s' if params.get('event_log') else '0' }}",
    "spark.ofar.benchmark": "{{ params.get('benchmark') or '' }}",
    "spark.ofar.point": "{{ params.get('point') or '' }}",
}
# The Spark jobs run one at a time (kind, the CI runner): the other steps run beside them.
SPARK_POOL = "spark"


def cluster() -> Cluster:
    load_config()
    return Cluster()


class SparkJob(SparkKubernetesOperator):
    """A SparkApplication of the repository (jobs/<job>/sparkapp.yaml) with its arguments, under
    its own fixed name and kept when it ends, as make ran it: `make reports` and `make diagnose`
    read its driver's log afterwards. The previous one of that name is deleted first."""

    def __init__(self, *, job: str, arguments: list[str], **kwargs) -> None:
        spec = yaml.safe_load((ROOT / f"jobs/{job}/sparkapp.yaml").read_text())
        spec["spec"]["arguments"] = arguments
        spec["spec"].setdefault("sparkConf", {}).update(INSTRUMENTATION)
        self.app_name = spec["metadata"]["name"]
        kwargs.setdefault("task_id", self.app_name.replace("-", "_"))
        super().__init__(
            template_spec=copy.deepcopy(spec),
            namespace=spec["metadata"]["namespace"],
            name=self.app_name,
            random_name_suffix=False,
            delete_on_termination=False,
            reattach_on_restart=False,
            get_logs=True,
            pool=SPARK_POOL,
            **kwargs,
        )

    def execute(self, context):
        load_config()
        api, ns = client.CustomObjectsApi(), self.namespace
        try:
            api.delete_namespaced_custom_object("sparkoperator.k8s.io", "v1beta2", ns, "sparkapplications", self.app_name)
        except ApiException as e:
            if e.status != 404:
                raise
        # The operator deletes the driver pod with the application; a new one of the same name
        # cannot be created before the old one is gone.
        Cluster().wait_gone(ns, f"{self.app_name}-driver")
        return super().execute(context)


def walk_group(checks: bool = True, configure: bool = False) -> tuple[TaskGroup, str]:
    """One validation run: the institutions aligned and the validator's Job (validate), the
    contract and telemetry checks (when checks), the business-rules job over the run. With
    configure, the proxies are set first from the DAG run's params (seed, run_id, rates: a run of
    a campaign; with no seed, they stay as they are). Returns the group and the run id as a Jinja
    expression."""
    with TaskGroup("validation") as group:

        @task(task_id="configure", retries=1)
        def configure_run() -> None:
            params = get_current_context()["params"]
            if params.get("seed") is not None:
                steps.configure_run(cluster(), ROOT, int(params["seed"]), params["run_id"], params.get("rates"))

        @task(retries=1)
        def validate() -> str:
            # A walk's deadline from the DAG run's params (a large walk, the benchmark).
            deadline = get_current_context()["params"].get("walk_deadline") or 900
            return steps.validate(cluster(), ROOT, int(deadline))

        run_id = "{{ ti.xcom_pull(task_ids='validation.validate') }}"
        walk = validate()
        if configure:
            configure_run() >> walk
        last = walk
        if checks:
            for name in ("validator", "telemetry"):

                @task(task_id=f"{name}_smoke", retries=0)
                def check(name=name) -> None:
                    steps.smoke(cluster(), ROOT, name)

                last = last >> check()
        last >> SparkJob(job="business", arguments=["--run-id", run_id], retries=1)
    return group, run_id


def report_task(runs: str, name: str | None = None, gate: bool = True) -> SparkJob:
    """The detection report over runs (comma-separated), gated: a failed gate is a finding, so no
    retry (make report-smoke)."""
    args = (["--gate"] if gate else []) + ["--runs", runs] + (["--name", name] if name else [])
    return SparkJob(job="report", arguments=args, retries=0 if gate else 1)


def operational_group(seed="1", minutes="30", per_minute="3", report=None, report_runs=None) -> TaskGroup:
    """A seeded 90-day history and the operational job over it, checked against its labels, its
    detection report gated (make history operational-smoke): named report (default
    history-s<seed>), over report_runs (default this run; a campaign's last run reports over all)."""
    with TaskGroup("operational") as group:
        history = SparkJob(
            job="history", retries=1,
            arguments=["--seed", seed, "--minutes", minutes, "--per-minute", per_minute],
        )
        run_id = f"history-s{seed}-90d-{minutes}x{per_minute}"
        over = ["--report-runs", report_runs] if report_runs is not None else []
        history >> SparkJob(
            job="operational", retries=0,
            arguments=["--check", "--report", report or f"history-s{seed}", *over, "--gate", "--run-id", run_id],
        )
    return group


def limits_group(seed="42", run_id=None, report=None, report_runs=None) -> TaskGroup:
    """One limits run (its run id given or made from the seed and the time), its check, and the
    limits job over it with its report gated (make limits limits-smoke limits-report): named
    report (default the run id), over report_runs (default this run)."""
    with TaskGroup("limits") as group:

        # Not `run_id`: Airflow reserves the context's names for a task's arguments.
        @task(retries=1)
        def load(seed, limits_run_id) -> str:
            return steps.limits_run(cluster(), ROOT, int(seed), limits_run_id or None)

        @task(retries=0)
        def limits_smoke() -> None:
            steps.smoke(cluster(), ROOT, "limits", deployment="proxy-limits")

        run = "{{ ti.xcom_pull(task_ids='limits.load') }}"
        over = ["--report-runs", report_runs] if report_runs is not None else []
        load(seed, run_id) >> limits_smoke() >> SparkJob(
            job="limits", retries=0, arguments=["--report", report or run, *over, "--gate", "--run-id", run],
        )
    return group


def revocation_task():
    """The revocation scenario (decision 73, make revocation): fails unless its verdict is pass;
    not retried (a second run would be a second measurement, not the same one). The DAG run's
    params `lag` and `settings`, when its DAG has them (the revocation DAG); CI's defaults
    otherwise."""

    @task(task_id="revocation", retries=0)
    def revocation() -> str:
        params = get_current_context()["params"]
        settings = {k: str(v) for k, v in (params.get("settings") or {}).items()}
        return steps.revocation(cluster(), ROOT, params.get("lag") or "", settings)

    return revocation()


# Campaigns (decision 70)

# What a benchmark's run passes down to the runs it triggers (decision 71): the DAGs that take
# them declare them (ofar_pipeline.BENCHMARK).
BENCHMARK_PARAMS = ("event_log", "benchmark", "point", "walk_deadline")


def trigger_runs(task_id: str, dag_id: str, runs, **kwargs) -> TriggerDagRunOperator:
    """A DAG run of dag_id per element of runs (an XCom list of {"conf", "trigger_run_id"}), one
    at a time, each waited for: a failed one fails its mapped task, the others still run."""
    return TriggerDagRunOperator.partial(
        task_id=task_id, trigger_dag_id=dag_id, wait_for_completion=True, poke_interval=15,
        max_active_tis_per_dag=1, retries=0, **kwargs,
    ).expand_kwargs(runs)


def seed_runs(prefix: str, seeds: int, conf) -> list[dict]:
    """The triggered runs of a campaign, seed 1..seeds: conf(seed) each, under the DAG run ids
    <this DAG run>__s<seed>."""
    return [{"conf": conf(seed), "trigger_run_id": f"{prefix}__s{seed}"} for seed in range(1, seeds + 1)]


@task
def all_but_last(runs: list[dict]) -> list[dict]:
    return runs[:-1]


@task
def only_last(runs: list[dict]) -> list[dict]:
    """The last seed's run goes after the others: it may report over all of them."""
    return runs[-1:]


def trigger_in_order(dag_id: str, runs) -> tuple[TriggerDagRunOperator, TriggerDagRunOperator]:
    first = trigger_runs("runs", dag_id, all_but_last(runs))
    # With one seed, the first ones are none (skipped): the last still runs.
    last = trigger_runs("last_run", dag_id, only_last(runs), trigger_rule=TriggerRule.NONE_FAILED)
    first >> last
    return first, last


@task(trigger_rule=TriggerRule.ONE_FAILED, retries=0)
def outcome() -> None:
    """Fails the campaign's DAG run when one of its tasks failed: the restore step, which runs
    anyway, would otherwise end it as a success."""
    raise AirflowException("a step of the campaign failed: see the failed task")


def campaign_tasks(rates_root: Path = ROOT) -> None:
    """The detection campaign (make campaign and its kinds; scripts/campaign.sh did it): the first
    transmitter sized, a validation_run per seed with the preset's rates (or the given ones), one
    detection report over all the runs, then CI's settings put back, even on failure."""

    @task
    def plan() -> list[dict]:
        context = get_current_context()
        params = context["params"]
        rates = params["rates"] if params.get("rates") is not None else steps.preset_rates(rates_root, params["preset"])
        return seed_runs(context["dag_run"].run_id, int(params["seeds"]), lambda seed: {
            "seed": seed, "run_id": f"{params['name']}-seed{seed}", "rates": rates,
            **{k: params[k] for k in BENCHMARK_PARAMS},
        })

    @task(retries=1)
    def size() -> None:
        params = get_current_context()["params"]
        steps.fresh_authorisation_server(cluster())
        steps.size_transmitter(cluster(), int(params["customers"]), int(params["companies"]))

    @task(trigger_rule=TriggerRule.ALL_DONE, retries=1)
    def restore() -> None:
        steps.restore_defaults(cluster())

    runs = plan()
    sized = size()
    first, last = trigger_in_order("validation_run", runs)
    report = report_task(
        "{{ ti.xcom_pull(task_ids='plan') | map(attribute='conf') | map(attribute='run_id') | join(',') }}",
        name="{{ params.name }}", gate=False,
    )
    done = restore()
    sized >> first
    last >> report >> done
    [runs, sized, first, last, report, done] >> outcome()


def seeded_campaign_tasks(dag_id: str, conf) -> None:
    """An operational or limits campaign: the single-run DAG per seed, each gated on its own
    report (<name>-seed<k>), the last one's report over all the runs, named <name>. Gating each
    run fails no campaign that would pass: precision and recall 1 over all the runs hold over each.
    conf(params, seed, dag_run) gives the run id of a seed's run and its DAG run's conf."""

    @task(task_id="plan")
    def plan_seeds() -> list[dict]:
        context = get_current_context()
        params, seeds = context["params"], int(context["params"]["seeds"])
        made = {seed: conf(params, seed, context["dag_run"]) for seed in range(1, seeds + 1)}
        confs = {seed: c for seed, (_, c) in made.items()}
        everyone = ",".join(run_id for run_id, _ in made.values())

        def with_report(seed):
            c = dict(confs[seed], report=f"{params['name']}-seed{seed}")
            if seed == seeds:
                c.update(report=params["name"], report_runs=everyone)
            return c

        return seed_runs(context["dag_run"].run_id, seeds, with_report)

    runs = plan_seeds()
    first, last = trigger_in_order(dag_id, runs)
    [runs, first, last] >> outcome()


# The scale benchmark (decision 71)

# Airflow's API in the cluster: the benchmark reads the durations of the runs it triggered. No
# login (SimpleAuthManager, every user an admin: local only).
API = os.environ.get("OFAR_AIRFLOW_API", "http://airflow-api-server.airflow.svc:8080/api/v2")


def benchmark_points(name: str, history: list[str], walk: list[int], prefix: str, deadline: int) -> list[dict]:
    """The runs of a benchmark, one per point, in the order given: a history point "MxP" (minutes
    of the day, requests per minute) is an `operational` run (the history and the operational
    job, gated) of seed 1; a walk point N is a one-seed `campaign` of N customers and N/3
    companies (the walk, its checks, the business rules, the report), its walk allowed deadline
    seconds. Each is tagged with the benchmark and the point for the jobs' event logs."""
    runs = []
    for spec in history:
        minutes, per_minute = (int(x) for x in spec.lower().split("x"))
        point = f"history-{minutes}x{per_minute}"
        runs.append({
            "trigger_dag_id": "operational", "trigger_run_id": f"{prefix}__{point}",
            "conf": {"seed": 1, "minutes": minutes, "per_minute": per_minute,
                     "event_log": True, "benchmark": name, "point": point},
            "point": point, "run_id": f"history-s1-90d-{minutes}x{per_minute}",
        })
    for customers in walk:
        point = f"walk-{customers}"
        campaign = f"{name}-walk{customers}"
        runs.append({
            "trigger_dag_id": "campaign", "trigger_run_id": f"{prefix}__{point}",
            "conf": {"seeds": 1, "customers": customers, "companies": max(1, customers // 3),
                     "preset": "reference", "name": campaign, "event_log": True, "benchmark": name,
                     "point": point, "walk_deadline": deadline},
            "point": point, "run_id": f"{campaign}-seed1",
        })
    return runs


def api_get(path: str) -> dict:
    import json
    import urllib.request

    with urllib.request.urlopen(API + path, timeout=30) as r:
        return json.load(r)


def task_durations(dag_id: str, run_id: str) -> list[dict]:
    """The task instances of a DAG run, with their state and seconds (None: never ran)."""
    try:
        instances = api_get(f"/dags/{dag_id}/dagRuns/{run_id}/taskInstances?limit=500")["task_instances"]
    except Exception:  # the run was never created (its trigger failed)
        return []
    return [{"dag_id": dag_id, "run_id": run_id, "task_id": t["task_id"], "map_index": t.get("map_index", -1),
             "state": t["state"], "seconds": t.get("duration")} for t in instances]


def benchmark_tasks() -> None:
    """The benchmark: the event log directory made sure of, a run per point one at a time (a
    point that fails, out of memory or time, is a result: the others still run), then the
    durations of every task of those runs (and of the walk a campaign triggered) collected from
    Airflow's API, and the benchmark job over them and the jobs' event logs."""

    @task
    def plan() -> list[dict]:
        context = get_current_context()
        params = context["params"]
        return benchmark_points(params["name"], params["history"], params["walk"],
                                context["dag_run"].run_id, int(params["walk_deadline"]))

    @task(retries=1)
    def event_log_dir() -> None:
        steps.ensure_event_log_dir(cluster())

    @task
    def triggers(runs: list[dict]) -> list[dict]:
        return [{k: r[k] for k in ("trigger_dag_id", "trigger_run_id", "conf")} for r in runs]

    @task(trigger_rule=TriggerRule.ALL_DONE)
    def collect(runs: list[dict]) -> str:
        import json

        points, tasks = [], []
        for r in runs:
            own = task_durations(r["trigger_dag_id"], r["trigger_run_id"])
            if r["trigger_dag_id"] == "campaign":
                own += task_durations("validation_run", r["trigger_run_id"] + "__s1")
            state = next((t["state"] for t in own if t["task_id"] in ("operational.operational", "detection_report")), None)
            points.append({"point": r["point"], "run_id": r["run_id"], "state": state or "not run"})
            tasks += [dict(t, point=r["point"]) for t in own]
        return json.dumps({"points": points, "tasks": tasks}, separators=(",", ":"))

    runs = plan()
    ready = event_log_dir()
    started = TriggerDagRunOperator.partial(
        task_id="points", wait_for_completion=True, poke_interval=15, max_active_tis_per_dag=1, retries=0,
    ).expand_kwargs(triggers(runs))
    ready >> started
    collected = collect(runs)
    started >> collected
    collected >> SparkJob(
        job="benchmark", retries=1, trigger_rule=TriggerRule.ALL_DONE,
        arguments=["--name", "{{ params.name }}", "--collected", "{{ ti.xcom_pull(task_ids='collect') }}"],
    )
