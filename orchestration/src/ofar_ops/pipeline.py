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
            return steps.validate(cluster(), ROOT)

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


# Campaigns (decision 70)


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
        })

    @task(retries=1)
    def size() -> None:
        params = get_current_context()["params"]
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
