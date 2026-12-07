"""The DAGs load without errors and have the shape CI relies on (decision 69)."""

import inspect
from pathlib import Path

import pytest
from airflow.dag_processing.dagbag import DagBag

DAGS = Path(__file__).parents[1] / "dags"


@pytest.fixture(scope="module")
def bag() -> DagBag:
    return DagBag(dag_folder=str(DAGS))


def test_no_import_errors(bag):
    assert bag.import_errors == {}
    assert set(bag.dag_ids) == {
        "ci_pipeline", "validation_run", "detection_report", "operational", "limits",
        "campaign", "operational_campaign", "limits_campaign", "benchmark", "revocation",
    }


def upstream(dag, task_id):
    return {t.task_id for t in dag.get_task(task_id).upstream_list}


def test_ci_pipeline_order(bag):
    dag = bag.dags["ci_pipeline"]
    assert upstream(dag, "validation.validator_smoke") == {"validation.validate"}
    assert upstream(dag, "validation.telemetry_smoke") == {"validation.validator_smoke"}
    assert upstream(dag, "validation.business_rules") == {"validation.telemetry_smoke"}
    # The report and the limits load after the whole walk (the load restarts the transmitter).
    assert upstream(dag, "detection_report") == {"validation.business_rules"}
    # The revocation scenario after the walk, before the limits load (which restarts the
    # transmitter its consents live in).
    assert upstream(dag, "revocation") == {"validation.business_rules"}
    assert upstream(dag, "limits.load") == {"revocation"}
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


def test_validation_run_configures_the_proxies_first(bag):
    dag = bag.dags["validation_run"]
    assert upstream(dag, "validation.validate") == {"validation.configure"}
    # CI's walk runs with the proxies as deployed.
    assert "validation.configure" not in bag.dags["ci_pipeline"].task_ids


def test_campaign_order_restore_and_outcome(bag):
    """A run per seed one at a time, the last after the others, the report after them all; the
    defaults put back whatever happened, and the run failing when any step did (decision 70)."""
    dag = bag.dags["campaign"]
    runs, last = dag.get_task("runs"), dag.get_task("last_run")
    assert runs.partial_kwargs["trigger_dag_id"] == last.partial_kwargs["trigger_dag_id"] == "validation_run"
    assert runs.partial_kwargs["wait_for_completion"] and runs.max_active_tis_per_dag == 1
    assert upstream(dag, "runs") == {"all_but_last", "size"}
    assert upstream(dag, "last_run") == {"only_last", "runs"} and last.trigger_rule == "none_failed"
    assert upstream(dag, "detection_report") == {"last_run"}
    assert upstream(dag, "restore") == {"detection_report"} and dag.get_task("restore").trigger_rule == "all_done"
    outcome = dag.get_task("outcome")
    assert outcome.trigger_rule == "one_failed" and upstream(dag, "outcome") == set(dag.task_ids) - {
        "outcome", "all_but_last", "only_last",
    }
    # The campaign's report is not gated (the reference mix has findings), as make campaign was not.
    report = dag.get_task("detection_report").template_spec["spec"]["arguments"]
    assert "--gate" not in report and report[report.index("--name") + 1] == "{{ params.name }}"


@pytest.mark.parametrize("dag_id,child", [("operational_campaign", "operational"), ("limits_campaign", "limits")])
def test_seeded_campaigns_trigger_their_single_run_dag(bag, dag_id, child):
    dag = bag.dags[dag_id]
    assert dag.get_task("runs").partial_kwargs["trigger_dag_id"] == child
    assert upstream(dag, "last_run") == {"only_last", "runs"}
    assert dag.get_task("outcome").trigger_rule == "one_failed"


def test_seed_runs_and_the_last_one_reports_over_all():
    from ofar_ops import pipeline as p

    runs = p.seed_runs("make__x", 3, lambda seed: {"seed": seed})
    assert [r["trigger_run_id"] for r in runs] == ["make__x__s1", "make__x__s2", "make__x__s3"]
    assert p.all_but_last.function(runs) == runs[:2] and p.only_last.function(runs) == runs[2:]
    assert p.all_but_last.function(runs[:1]) == [] and p.only_last.function(runs[:1]) == runs[:1]


def test_single_run_dags_take_a_campaigns_report(bag):
    args = lambda dag, task: bag.dags[dag].get_task(task).template_spec["spec"]["arguments"]
    assert args("operational", "operational.operational") == [
        "--check", "--report", "{{ params.report or 'history-s' ~ params.seed }}",
        "--report-runs", "{{ params.report_runs }}", "--gate",
        "--run-id", "history-s{{ params.seed }}-90d-{{ params.minutes }}x{{ params.per_minute }}",
    ]
    limits = "{{ ti.xcom_pull(task_ids='limits.load') }}"
    assert args("limits", "limits.limits") == [
        "--report", "{{ params.report or ti.xcom_pull(task_ids='limits.load') }}",
        "--report-runs", "{{ params.report_runs }}", "--gate", "--run-id", limits,
    ]


def test_no_task_argument_shadows_the_context(bag):
    """A TaskFlow task fails at run time when an argument has a context's name (run_id, params,
    ti...): the limits load did, with run_id."""
    reserved = {"run_id", "params", "ti", "dag_run", "task", "logical_date", "ds", "conf"}
    for dag in bag.dags.values():
        for t in dag.tasks:
            if t.task_type == "_PythonDecoratedOperator":
                arguments = set(inspect.signature(t.python_callable).parameters)
                assert not reserved & arguments, (dag.dag_id, t.task_id)


def test_spark_jobs_instrumented_only_when_asked(bag):
    """Every Spark job carries the event log settings, rendered from the DAG run's params: off
    unless event_log is set (CI's runs are as before), tagged with the benchmark and the point."""
    from jinja2 import Template

    from ofar_ops.pipeline import EVENT_LOGS

    for dag in bag.dags.values():
        for t in dag.tasks:
            if t.task_type != "SparkJob":
                continue
            conf = t.template_spec["spec"]["sparkConf"]
            assert conf["spark.eventLog.dir"] == EVENT_LOGS
            rendered = lambda params: {k: Template(v).render(params=params) for k, v in conf.items()}
            off = rendered({})
            assert off["spark.eventLog.enabled"] == "false" and off["spark.ofar.point"] == ""
            assert off["spark.executor.processTreeMetrics.enabled"] == "false"
            on = rendered({"event_log": True, "benchmark": "b", "point": "walk-50"})
            assert on["spark.eventLog.enabled"] == "true" and on["spark.ofar.point"] == "walk-50"
            assert on["spark.ofar.benchmark"] == "b" and on["spark.executor.metrics.pollingInterval"] == "1s"
            # The job's own settings are kept.
            assert conf["spark.sql.shuffle.partitions"] == "4"


def test_benchmark_points():
    from ofar_ops.pipeline import benchmark_points

    runs = benchmark_points("b", ["30x3", "1440x20"], [5, 1000], "make__x", 7200)
    assert [r["point"] for r in runs] == ["history-30x3", "history-1440x20", "walk-5", "walk-1000"]
    history, walk = runs[1], runs[3]
    assert history["trigger_dag_id"] == "operational" and history["run_id"] == "history-s1-90d-1440x20"
    assert history["conf"] == {"seed": 1, "minutes": 1440, "per_minute": 20,
                               "event_log": True, "benchmark": "b", "point": "history-1440x20"}
    assert walk["trigger_dag_id"] == "campaign" and walk["trigger_run_id"] == "make__x__walk-1000"
    assert walk["conf"]["customers"] == 1000 and walk["conf"]["companies"] == 333
    assert walk["conf"]["walk_deadline"] == 7200 and walk["run_id"] == "b-walk1000-seed1"
    assert runs[2]["conf"]["companies"] == 1


def test_benchmark_dag(bag):
    """One point at a time, each a run of its own; a failed point is a result: the durations are
    collected and the job runs whatever happened."""
    dag = bag.dags["benchmark"]
    points = dag.get_task("points")
    assert points.max_active_tis_per_dag == 1 and points.partial_kwargs["wait_for_completion"]
    assert upstream(dag, "points") == {"triggers", "event_log_dir"}
    assert upstream(dag, "collect") == {"plan", "points"} and dag.get_task("collect").trigger_rule == "all_done"
    job = dag.get_task("benchmark")
    assert upstream(dag, "benchmark") == {"collect"} and job.trigger_rule == "all_done"
    assert job.template_spec["spec"]["arguments"] == [
        "--name", "{{ params.name }}", "--collected", "{{ ti.xcom_pull(task_ids='collect') }}",
    ]
    # The runs a benchmark triggers take its params.
    for child in ("validation_run", "operational", "campaign"):
        assert {"event_log", "benchmark", "point"} <= set(bag.dags[child].params)
    assert "walk_deadline" in bag.dags["validation_run"].params and "walk_deadline" in bag.dags["campaign"].params


def test_revocation_dag(bag):
    dag = bag.dags["revocation"]
    assert dag.task_ids == ["revocation"] and dag.get_task("revocation").retries == 0
    assert set(dag.params) == {"lag", "settings"}
