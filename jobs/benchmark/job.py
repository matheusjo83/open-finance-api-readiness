"""Benchmark job (decision 71): what each point of a scale benchmark cost.

Inputs:
- the Spark jobs' event logs (<source>/benchmark/eventlogs/), those tagged with the benchmark
  (spark.ofar.benchmark), one application per job;
- the durations of every Airflow task of the benchmark's runs, and each point's run id
  (--collected, JSON: the benchmark DAG's collect task);
- the object store and the Iceberg tables, for what each point's run left behind.

Outputs, partitioned by benchmark, and a Markdown report (<source>/reports/NAME/benchmark.md,
printed):
- lake.ofb.benchmark_apps: per Spark application, its duration, whether it ended, its peaks of
  memory (heap, and the resident memory of the JVM and of its Python workers) on the driver and
  on the executors, its task metrics (input, output, shuffle, spill) and executors lost;
- lake.ofb.benchmark_tasks: per Airflow task, its state and seconds;
- lake.ofb.benchmark_storage: per point and place (a prefix of the object store, an Iceberg
  table), bytes and files.

Usage: job.py --name NAME --collected JSON [--source s3a://lakehouse] [--no-tables]
"""

from __future__ import annotations

import argparse
import json
import sys

from pyspark.sql import DataFrame, SparkSession
from pyspark.sql import functions as F
from pyspark.sql import types as T

MIB = 1024 * 1024

METRICS = T.MapType(T.StringType(), T.LongType())
EVENT = T.StructType([
    T.StructField("Event", T.StringType()),
    T.StructField("App Name", T.StringType()),
    T.StructField("App ID", T.StringType()),
    T.StructField("Timestamp", T.LongType()),
    T.StructField("Spark Properties", T.MapType(T.StringType(), T.StringType())),
    T.StructField("Executor ID", T.StringType()),
    T.StructField("Executor Metrics", METRICS),
    T.StructField("Task Executor Metrics", METRICS),
    T.StructField("Removed Reason", T.StringType()),
    T.StructField("Task End Reason", T.StructType([T.StructField("Reason", T.StringType())])),
    T.StructField("Task Info", T.StructType([
        T.StructField("Executor ID", T.StringType()),
        T.StructField("Launch Time", T.LongType()),
        T.StructField("Finish Time", T.LongType()),
    ])),
    T.StructField("Task Metrics", T.StructType([
        T.StructField("Executor Run Time", T.LongType()),
        T.StructField("Memory Bytes Spilled", T.LongType()),
        T.StructField("Disk Bytes Spilled", T.LongType()),
        T.StructField("Input Metrics", T.StructType([
            T.StructField("Bytes Read", T.LongType()), T.StructField("Records Read", T.LongType())])),
        T.StructField("Output Metrics", T.StructType([
            T.StructField("Bytes Written", T.LongType()), T.StructField("Records Written", T.LongType())])),
        T.StructField("Shuffle Write Metrics", T.StructType([T.StructField("Shuffle Bytes Written", T.LongType())])),
    ])),
])
# The events this job reads: everything else in a log (SQL plans, task starts) is skipped
# before it is parsed.
KEPT = ["SparkListenerApplicationStart", "SparkListenerApplicationEnd", "SparkListenerEnvironmentUpdate",
        "SparkListenerStageExecutorMetrics", "SparkListenerTaskEnd", "SparkListenerExecutorRemoved"]
# The tasks that only trigger a run and wait for it (a campaign's): their time is their run's.
WAITING = {"runs", "last_run"}
PEAKS = {"heap": "JVMHeapMemory", "jvm_rss": "ProcessTreeJVMRSSMemory", "python_rss": "ProcessTreePythonRSSMemory"}


def events(spark: SparkSession, logs: str) -> DataFrame:
    """The kept events of every event log under logs, with the application (its file) they come
    from. A log whose application did not end (killed, out of memory) is read too."""
    lines = spark.read.text(logs).withColumn("file", F.input_file_name())
    kept = F.col("value").rlike('"Event":\\s*"(' + "|".join(KEPT) + ')"')
    return (lines.where(kept)
            .select("file", F.from_json("value", EVENT).alias("e")).select("file", "e.*"))


def apps(ev: DataFrame, benchmark: str) -> DataFrame:
    """One row per application tagged with the benchmark."""
    env = (ev.where(F.col("Event") == "SparkListenerEnvironmentUpdate")
           .select("file",
                   F.col("Spark Properties")["spark.ofar.benchmark"].alias("benchmark"),
                   F.col("Spark Properties")["spark.ofar.point"].alias("point"))
           .where(F.col("benchmark") == benchmark)
           # Spark logs its environment again when it changes during the run: one per application.
           .dropDuplicates(["file"]))
    start = (ev.where(F.col("Event") == "SparkListenerApplicationStart")
             .select("file", F.col("App Name").alias("job"), F.col("App ID").alias("app_id"),
                     F.col("Timestamp").alias("start_ms")))
    end = (ev.where(F.col("Event") == "SparkListenerApplicationEnd")
           .select("file", F.col("Timestamp").alias("end_ms")))
    tasks = ev.where(F.col("Event") == "SparkListenerTaskEnd")
    m = "Task Metrics"
    task_sums = tasks.groupBy("file").agg(
        F.count(F.lit(1)).alias("tasks"),
        F.sum((F.col("Task End Reason.Reason") != "Success").cast("long")).alias("failed_tasks"),
        F.max("Task Info.Finish Time").alias("last_task_ms"),
        F.sum(F.col(m)["Executor Run Time"]).alias("executor_run_ms"),
        F.sum(F.col(m)["Input Metrics"]["Bytes Read"]).alias("input_bytes"),
        F.sum(F.col(m)["Input Metrics"]["Records Read"]).alias("input_records"),
        F.sum(F.col(m)["Output Metrics"]["Bytes Written"]).alias("output_bytes"),
        F.sum(F.col(m)["Output Metrics"]["Records Written"]).alias("output_records"),
        F.sum(F.col(m)["Shuffle Write Metrics"]["Shuffle Bytes Written"]).alias("shuffle_bytes"),
        F.sum(F.col(m)["Memory Bytes Spilled"]).alias("memory_spilled_bytes"),
        F.sum(F.col(m)["Disk Bytes Spilled"]).alias("disk_spilled_bytes"),
    )
    # Peaks: per stage and executor (the driver among them), and per task on its executor.
    stage_peaks = (ev.where(F.col("Event") == "SparkListenerStageExecutorMetrics")
                   .select("file", F.col("Executor ID").alias("executor"), F.col("Executor Metrics").alias("m")))
    task_peaks = tasks.select("file", F.col("Task Info.Executor ID").alias("executor"),
                              F.col("Task Executor Metrics").alias("m"))
    peaks = stage_peaks.unionByName(task_peaks).where(F.col("m").isNotNull())
    side = F.when(F.col("executor") == "driver", F.lit("driver")).otherwise(F.lit("executor"))
    per_side = peaks.groupBy("file").agg(*[
        F.max(F.when(side == s, F.col("m")[metric])).alias(f"{s}_{name}")
        for s in ("driver", "executor") for name, metric in PEAKS.items()
    ])
    lost = (ev.where(F.col("Event") == "SparkListenerExecutorRemoved")
            .groupBy("file").agg(F.count(F.lit(1)).alias("executors_removed"),
                                 # The reason's first line: Kubernetes appends the pod's state on more.
                                 F.concat_ws(" | ", F.collect_set(F.trim(F.split("Removed Reason", "\\n")[0])))
                                 .alias("removed_reasons")))
    out = (env.join(start, "file", "left").join(end, "file", "left").join(task_sums, "file", "left")
           .join(per_side, "file", "left").join(lost, "file", "left"))
    last = F.coalesce("end_ms", "last_task_ms", "start_ms")
    return (out.withColumn("ended", F.col("end_ms").isNotNull())
            .withColumn("seconds", ((last - F.col("start_ms")) / 1000).cast("double"))
            .fillna(0, subset=["tasks", "failed_tasks", "executors_removed"])
            .drop("file", "end_ms", "last_task_ms"))


def storage(spark: SparkSession, source: str, points: list[dict], tables: bool) -> DataFrame:
    """What each point's run left: every prefix <source>/<...>/run=<id> of the object store (one
    or two levels down), and its partition of every Iceberg table of lake.ofb partitioned by run."""
    jvm = spark.sparkContext._jvm
    conf = spark.sparkContext._jsc.hadoopConfiguration()
    rows = []
    for p in points:
        for pattern in (f"{source}/*/run={p['run_id']}", f"{source}/*/*/run={p['run_id']}"):
            path = jvm.org.apache.hadoop.fs.Path(pattern)
            fs = path.getFileSystem(conf)
            # The source as the file system writes it back (file:/x for file:///x).
            base = fs.makeQualified(jvm.org.apache.hadoop.fs.Path(source)).toString().rstrip("/") + "/"
            for status in fs.globStatus(path) or []:
                summary = fs.getContentSummary(status.getPath())
                place = status.getPath().toString().replace(base, "", 1).rsplit("/run=", 1)[0]
                rows.append((p["point"], p["run_id"], "object store", place,
                             int(summary.getLength()), int(summary.getFileCount())))
    if tables:
        for t in spark.sql("SHOW TABLES IN lake.ofb").collect():
            name = f"lake.ofb.{t['tableName']}"
            if t["tableName"].startswith("benchmark_"):
                continue
            try:
                files = spark.table(f"{name}.files").select("partition.run_id", "file_size_in_bytes")
            except Exception:  # not partitioned by run
                continue
            ids = [p["run_id"] for p in points]
            for r in (files.where(F.col("run_id").isin(ids)).groupBy("run_id")
                      .agg(F.sum("file_size_in_bytes").alias("b"), F.count(F.lit(1)).alias("n")).collect()):
                point = next(p["point"] for p in points if p["run_id"] == r["run_id"])
                rows.append((point, r["run_id"], "iceberg", name, int(r["b"]), int(r["n"])))
    schema = "point string, run_id string, kind string, place string, bytes long, files long"
    order = {p["point"]: i for i, p in enumerate(points)}
    rows.sort(key=lambda r: (order[r[0]], r[2] != "object store", r[3]))
    return spark.createDataFrame(rows, schema)


def _mib(v, digits: int = 0) -> str:
    return "—" if v is None else f"{v / MIB:,.{digits}f}"


def markdown(name: str, points: list[dict], app_rows: list, task_rows: list, store_rows: list) -> str:
    lines = [f"# Scale benchmark: {name}", "",
             "Memory in MiB: the peak over the run of the heap and of the resident memory of the JVM "
             "and of its Python workers, on the driver and on the busiest executor (decision 71).", ""]
    lines += ["## Points", "", "| Point | Run | State | Airflow seconds | Object store MiB | Iceberg MiB |",
              "|---|---|---|---|---|---|"]
    for p in points:
        # The work of the point: every task but those that only wait for a run they triggered.
        secs = sum(t["seconds"] or 0 for t in task_rows if t["point"] == p["point"] and t["task_id"] not in WAITING)
        obj = sum(r["bytes"] for r in store_rows if r["point"] == p["point"] and r["kind"] == "object store")
        ice = sum(r["bytes"] for r in store_rows if r["point"] == p["point"] and r["kind"] == "iceberg")
        lines.append(f"| `{p['point']}` | `{p['run_id']}` | {p['state']} | {secs:,.0f} | {_mib(obj, 1)} | {_mib(ice, 1)} |")
    lines += ["", "## Spark jobs", "",
              "| Point | Job | Ended | Seconds | Tasks (failed) | Input MiB | Output MiB | Shuffle MiB | Spilled MiB "
              "| Driver heap / JVM RSS / Python RSS | Executor heap / JVM RSS / Python RSS | Executors lost |",
              "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    order = {p["point"]: i for i, p in enumerate(points)}
    for a in sorted(app_rows, key=lambda a: (order.get(a["point"], len(order)), a["start_ms"] or 0)):
        spilled = (a["memory_spilled_bytes"] or 0) + (a["disk_spilled_bytes"] or 0)
        lines.append(
            f"| `{a['point']}` | {a['job']} | {'yes' if a['ended'] else '**no**'} | {a['seconds'] or 0:,.0f} "
            f"| {a['tasks']} ({a['failed_tasks']}) | {_mib(a['input_bytes'])} | {_mib(a['output_bytes'])} "
            f"| {_mib(a['shuffle_bytes'])} | {_mib(spilled)} "
            f"| {_mib(a['driver_heap'])} / {_mib(a['driver_jvm_rss'])} / {_mib(a['driver_python_rss'])} "
            f"| {_mib(a['executor_heap'])} / {_mib(a['executor_jvm_rss'])} / {_mib(a['executor_python_rss'])} "
            f"| {a['executors_removed']}{(': ' + a['removed_reasons']) if a['removed_reasons'] else ''} |")
    lines += ["", "## Airflow tasks", "", "| Point | DAG | Task | State | Seconds |", "|---|---|---|---|---|"]
    for t in task_rows:
        task_id = t["task_id"] + (f"[{t['map_index']}]" if t["map_index"] not in (None, -1) else "")
        seconds = "" if t["seconds"] is None else f"{t['seconds']:,.0f}"
        lines.append(f"| `{t['point']}` | {t['dag_id']} | {task_id} | {t['state']} | {seconds} |")
    lines += ["", "## Storage", "", "| Point | Kind | Place | MiB | Files |", "|---|---|---|---|---|"]
    for r in store_rows:
        lines.append(f"| `{r['point']}` | {r['kind']} | `{r['place']}` | {_mib(r['bytes'], 1)} | {r['files']:,} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None, spark: SparkSession | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", required=True)
    parser.add_argument("--collected", required=True, help="JSON: points (point, run_id, state) and tasks")
    parser.add_argument("--source", default="s3a://lakehouse")
    parser.add_argument("--no-tables", action="store_true", help="no Iceberg tables read or written (tests)")
    args = parser.parse_args(argv)
    collected = json.loads(args.collected)
    points, task_rows = collected["points"], collected["tasks"]

    own = spark is None
    if own:
        from lakehouse import session
        spark = session("benchmark")
        spark.sparkContext.setLogLevel("WARN")

    app_df = apps(events(spark, f"{args.source}/benchmark/eventlogs/"), args.name).cache()
    store_df = storage(spark, args.source, points, tables=not args.no_tables).cache()
    task_df = spark.createDataFrame(
        [(t["point"], t["dag_id"], t["run_id"], t["task_id"], int(t["map_index"] if t["map_index"] is not None else -1),
          t["state"], None if t["seconds"] is None else float(t["seconds"])) for t in task_rows],
        "point string, dag_id string, run_id string, task_id string, map_index int, state string, seconds double")

    if not args.no_tables:
        from lakehouse import CATALOG, replace_partitions
        namespace = f"{CATALOG}.ofb"
        spark.sql(f"CREATE NAMESPACE IF NOT EXISTS {namespace}")
        for table, df in (("benchmark_apps", app_df), ("benchmark_tasks", task_df), ("benchmark_storage", store_df)):
            replace_partitions(spark, f"{namespace}.{table}", df.withColumn("benchmark", F.lit(args.name)), column="benchmark")

    report = markdown(args.name, points, [r.asDict() for r in app_df.collect()],
                      [r.asDict() for r in task_df.collect()], [r.asDict() for r in store_df.collect()])
    if own:
        jvm = spark.sparkContext._jvm
        path = jvm.org.apache.hadoop.fs.Path(f"{args.source}/reports/{args.name}/benchmark.md")
        out = path.getFileSystem(spark.sparkContext._jsc.hadoopConfiguration()).create(path, True)
        out.write(bytearray(report.encode()))
        out.close()
    print(report, flush=True)
    print("BENCHMARK " + json.dumps({"name": args.name, "points": len(points), "apps": app_df.count(),
                                     "not_ended": app_df.where(~F.col("ended")).count()}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
