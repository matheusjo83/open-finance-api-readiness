"""The pipeline's pieces as Airflow tasks (decision 69): imported by the DAGs in the Airflow image
and by their tests, never by make (it needs Airflow). The steps themselves are ofar_ops.steps;
the Spark jobs, their SparkApplications of the repository with the arguments make's targets gave.

Each group takes its values as Python values or Jinja strings (the DAGs' params), so that one
definition serves the single-purpose DAGs and ci_pipeline."""

from __future__ import annotations

import copy
import os
from pathlib import Path

import yaml
from airflow.providers.cncf.kubernetes.operators.spark_kubernetes import SparkKubernetesOperator
from airflow.sdk import TaskGroup, task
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


def walk_group(checks: bool = True) -> tuple[TaskGroup, str]:
    """One validation run: the institutions aligned and the validator's Job (validate), the
    contract and telemetry checks (when checks), the business-rules job over the run. Returns
    the group and the run id as a Jinja expression."""
    with TaskGroup("validation") as group:

        @task(retries=1)
        def validate() -> str:
            return steps.validate(cluster(), ROOT)

        run_id = "{{ ti.xcom_pull(task_ids='validation.validate') }}"
        last = validate()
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


def operational_group(seed="1", minutes="30", per_minute="3") -> TaskGroup:
    """A seeded 90-day history and the operational job over it, checked against its labels, its
    detection report gated (make history operational-smoke)."""
    with TaskGroup("operational") as group:
        history = SparkJob(
            job="history", retries=1,
            arguments=["--seed", seed, "--minutes", minutes, "--per-minute", per_minute],
        )
        run_id = f"history-s{seed}-90d-{minutes}x{per_minute}"
        history >> SparkJob(
            job="operational", retries=0,
            arguments=["--check", "--report", f"history-s{seed}", "--gate", "--run-id", run_id],
        )
    return group


def limits_group(seed="42") -> TaskGroup:
    """One limits run, its check, and the limits job over it with its report gated (make limits
    limits-smoke limits-report)."""
    with TaskGroup("limits") as group:

        @task(retries=1)
        def load(seed) -> str:
            return steps.limits_run(cluster(), ROOT, int(seed))

        @task(retries=0)
        def limits_smoke() -> None:
            steps.smoke(cluster(), ROOT, "limits", deployment="proxy-limits")

        run_id = "{{ ti.xcom_pull(task_ids='limits.load') }}"
        load(seed) >> limits_smoke() >> SparkJob(
            job="limits", retries=0, arguments=["--report", run_id, "--gate", "--run-id", run_id],
        )
    return group
