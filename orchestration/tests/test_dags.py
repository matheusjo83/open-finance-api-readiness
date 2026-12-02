"""The DAGs load without errors and have the shape CI relies on (decision 69)."""

from pathlib import Path

import pytest
from airflow.dag_processing.dagbag import DagBag

DAGS = Path(__file__).parents[1] / "dags"


@pytest.fixture(scope="module")
def bag() -> DagBag:
    return DagBag(dag_folder=str(DAGS))


def test_no_import_errors(bag):
    assert bag.import_errors == {}
    assert set(bag.dag_ids) == {"ci_pipeline", "validation_run", "detection_report", "operational", "limits"}


def upstream(dag, task_id):
    return {t.task_id for t in dag.get_task(task_id).upstream_list}


def test_ci_pipeline_order(bag):
    dag = bag.dags["ci_pipeline"]
    assert upstream(dag, "validation.validator_smoke") == {"validation.validate"}
    assert upstream(dag, "validation.telemetry_smoke") == {"validation.validator_smoke"}
    assert upstream(dag, "validation.business_rules") == {"validation.telemetry_smoke"}
    # The report and the limits load after the whole walk (the load restarts the transmitter).
    assert upstream(dag, "detection_report") == {"validation.business_rules"}
    assert upstream(dag, "limits.load") == {"validation.business_rules"}
    assert upstream(dag, "limits.limits") == {"limits.limits_smoke"}
    # The operational history starts with the walk; only the Spark pool orders it.
    assert upstream(dag, "operational.history") == set()
    assert upstream(dag, "operational.operational") == {"operational.history"}


def test_spark_jobs_one_at_a_time_and_gates_not_retried(bag):
    dag = bag.dags["ci_pipeline"]
    spark = [t for t in dag.tasks if t.task_type == "SparkJob"]
    assert {t.task_id for t in spark} == {
        "validation.business_rules", "detection_report", "operational.history",
        "operational.operational", "limits.limits",
    }
    assert {t.pool for t in spark} == {"spark"}
    gated = {t.task_id for t in spark if "--gate" in t.template_spec["spec"]["arguments"]}
    assert gated == {"detection_report", "operational.operational", "limits.limits"}
    assert all(dag.get_task(t).retries == 0 for t in gated)
    assert dag.get_task("validation.validator_smoke").retries == 0


def test_spark_arguments_as_make_gave_them(bag):
    args = lambda dag, task: bag.dags[dag].get_task(task).template_spec["spec"]["arguments"]
    run = "{{ ti.xcom_pull(task_ids='validation.validate') }}"
    assert args("ci_pipeline", "validation.business_rules") == ["--run-id", run]
    assert args("ci_pipeline", "detection_report") == ["--gate", "--runs", run]
    assert args("ci_pipeline", "operational.history") == ["--seed", "1", "--minutes", "30", "--per-minute", "3"]
    assert args("ci_pipeline", "operational.operational") == [
        "--check", "--report", "history-s1", "--gate", "--run-id", "history-s1-90d-30x3",
    ]
    limits = "{{ ti.xcom_pull(task_ids='limits.load') }}"
    assert args("ci_pipeline", "limits.limits") == ["--report", limits, "--gate", "--run-id", limits]
    assert args("detection_report", "detection_report")[:3] == ["--gate", "--runs", "{{ params.runs }}"]
    # The SparkApplications keep the names make and `make reports` use.
    names = {t.template_spec["metadata"]["name"] for t in bag.dags["ci_pipeline"].tasks if t.task_type == "SparkJob"}
    assert names == {"business-rules", "detection-report", "history", "operational", "limits"}
