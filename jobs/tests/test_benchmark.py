"""The benchmark job (decision 71) over event logs written here: an application that ended, one
that was killed (no end event, an executor lost), one of another benchmark; and a local object
store with a point's run in it."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

# Every job's module is job.py: loaded under a name of its own, as the other jobs' tests do.
_spec = importlib.util.spec_from_file_location(
    "benchmark_job", Path(__file__).resolve().parents[1] / "benchmark" / "job.py")
benchmark = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(benchmark)

MIB = 1024 * 1024


def env(bench: str, point: str) -> dict:
    return {"Event": "SparkListenerEnvironmentUpdate",
            "Spark Properties": {"spark.ofar.benchmark": bench, "spark.ofar.point": point, "spark.app.name": "x"},
            "JVM Information": {}, "System Properties": {}, "Classpath Entries": {}}


def metrics(heap: int, rss: int, python: int = 0) -> dict:
    return {"JVMHeapMemory": heap * MIB, "ProcessTreeJVMRSSMemory": rss * MIB,
            "ProcessTreePythonRSSMemory": python * MIB, "OnHeapExecutionMemory": 0}


def task_end(executor: str, finish: int, reason: str = "Success", spilled: int = 0, peak: dict | None = None) -> dict:
    return {"Event": "SparkListenerTaskEnd", "Stage ID": 0,
            "Task End Reason": {"Reason": reason},
            "Task Info": {"Executor ID": executor, "Launch Time": finish - 500, "Finish Time": finish},
            "Task Executor Metrics": peak or {},
            "Task Metrics": {"Executor Run Time": 400, "Memory Bytes Spilled": spilled, "Disk Bytes Spilled": 0,
                             "Input Metrics": {"Bytes Read": 10 * MIB, "Records Read": 1000},
                             "Output Metrics": {"Bytes Written": 2 * MIB, "Records Written": 100},
                             "Shuffle Write Metrics": {"Shuffle Bytes Written": MIB}}}


def write_log(path: Path, events: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Lines the job skips without parsing: a task start and an SQL plan.
    noise = [{"Event": "SparkListenerTaskStart", "Stage ID": 0},
             {"Event": "org.apache.spark.sql.execution.ui.SparkListenerSQLExecutionStart", "description": "x"}]
    path.write_text("\n".join(json.dumps(e) for e in noise + events) + "\n")


def test_benchmark_job(spark, tmp_path, capsys):
    source = tmp_path / "lake"
    logs = source / "benchmark" / "eventlogs"
    write_log(logs / "spark-ended", [
        {"Event": "SparkListenerApplicationStart", "App Name": "history", "App ID": "spark-ended", "Timestamp": 1_000},
        env("b1", "history-30x3"),
        env("b1", "history-30x3"),  # logged again when the environment changes: still one application
        {"Event": "SparkListenerStageExecutorMetrics", "Executor ID": "driver", "Executor Metrics": metrics(300, 700)},
        {"Event": "SparkListenerStageExecutorMetrics", "Executor ID": "1", "Executor Metrics": metrics(500, 900, 120)},
        task_end("1", 40_000, peak=metrics(650, 950, 100)),
        task_end("1", 50_000, spilled=3 * MIB),
        {"Event": "SparkListenerApplicationEnd", "Timestamp": 61_000},
    ])
    write_log(logs / "spark-killed.inprogress", [
        {"Event": "SparkListenerApplicationStart", "App Name": "operational", "App ID": "spark-killed", "Timestamp": 100_000},
        env("b1", "history-30x3"),
        task_end("1", 130_000, reason="ExecutorLostFailure"),
        task_end("2", 160_000),
        {"Event": "SparkListenerExecutorRemoved", "Executor ID": "1",
         "Removed Reason": "The executor with id 1 exited with exit code 137(SIGKILL, possible container OOM).\n"
                           "\t exit code: 137\n\t termination reason: OOMKilled"},
    ])
    write_log(logs / "spark-other", [
        {"Event": "SparkListenerApplicationStart", "App Name": "history", "App ID": "spark-other", "Timestamp": 1},
        env("another", "history-30x3"),
        {"Event": "SparkListenerApplicationEnd", "Timestamp": 2},
    ])
    run = source / "pcm" / "client" / "run=history-s1-90d-30x3"
    run.mkdir(parents=True)
    (run / "part-0.jsonl").write_bytes(b"x" * 1000)
    (run / "part-1.jsonl").write_bytes(b"x" * 500)
    labels = source / "pcm-labels" / "run=history-s1-90d-30x3"
    labels.mkdir(parents=True)
    (labels / "labels.jsonl").write_bytes(b"x" * 100)

    collected = {
        "points": [{"point": "history-30x3", "run_id": "history-s1-90d-30x3", "state": "failed"}],
        "tasks": [
            {"point": "history-30x3", "dag_id": "operational", "run_id": "r", "task_id": "operational.history",
             "map_index": -1, "state": "success", "seconds": 61.0},
            {"point": "history-30x3", "dag_id": "operational", "run_id": "r", "task_id": "operational.operational",
             "map_index": -1, "state": "failed", "seconds": 60.0},
        ],
    }
    assert benchmark.main(["--name", "b1", "--collected", json.dumps(collected), "--source", f"file://{source}",
                           "--no-tables"], spark=spark) == 0
    out = capsys.readouterr().out

    rows = [r.asDict() for r in benchmark.apps(benchmark.events(spark, f"file://{logs}/"), "b1").collect()]
    apps = {a["job"]: a for a in rows}
    assert len(rows) == 2 and set(apps) == {"history", "operational"}  # not the other benchmark's
    ended, killed = apps["history"], apps["operational"]
    assert ended["ended"] and ended["seconds"] == 60.0 and ended["point"] == "history-30x3"
    # Peaks: the driver's from its stage metrics; the executor's, the highest of stage and task.
    assert ended["driver_heap"] == 300 * MIB and ended["driver_jvm_rss"] == 700 * MIB
    assert ended["executor_heap"] == 650 * MIB and ended["executor_jvm_rss"] == 950 * MIB
    assert ended["executor_python_rss"] == 120 * MIB
    assert ended["tasks"] == 2 and ended["failed_tasks"] == 0 and ended["memory_spilled_bytes"] == 3 * MIB
    assert ended["input_bytes"] == 20 * MIB and ended["output_records"] == 200
    # Killed: no end, its duration up to its last task, the lost executor's reason kept.
    assert not killed["ended"] and killed["seconds"] == 60.0
    assert killed["failed_tasks"] == 1 and killed["executors_removed"] == 1
    assert killed["removed_reasons"] == "The executor with id 1 exited with exit code 137(SIGKILL, possible container OOM)."

    store = {(r["kind"], r["place"]): (r["bytes"], r["files"]) for r in
             benchmark.storage(spark, f"file://{source}", collected["points"], tables=False).collect()}
    assert store == {("object store", "pcm/client"): (1500, 2), ("object store", "pcm-labels"): (100, 1)}
    assert [r["place"] for r in benchmark.storage(spark, f"file://{source}", collected["points"], tables=False)
            .collect()] == ["pcm-labels", "pcm/client"]

    assert "# Scale benchmark: b1" in out and "| `history-30x3` | operational | **no** |" in out
    # The point's seconds: its tasks', 121; storage 1,600 bytes.
    assert "| `history-30x3` | `history-s1-90d-30x3` | failed | 121 | 0.0 | 0.0 |" in out
    assert 'BENCHMARK {"name": "b1", "points": 1, "apps": 2, "not_ended": 1}' in out
