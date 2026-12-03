# Scale benchmark

Backlog item 24 (decision 71). The benchmark measures what the jobs cost at a real receiver's
volume, as a curve per volume:
- time;
- memory;
- storage.

It also shows where kind on a laptop stops. It runs on the local kind cluster only, not in CI:
the large points take hours.

```bash
make benchmark BENCH_NAME=x BENCH_HISTORY='["30x3","300x3"]' BENCH_WALK='[5,50]'
```

## Points

A point is one run, measured on its own. The `benchmark` DAG runs the points one at a time, in
the order given. A point that fails (out of memory, out of time) is a result: the following
points still run.

| Kind | Parameter | What runs | Volume |
|---|---|---|---|
| History | `MxP`: minutes of the day x requests per minute | an `operational` DAG run of seed 1: the 90-day history, then the operational job over it, gated | about 2,000 x M x P PCM reports (CI: 30x3, 181,000) |
| Walk | `N`: customers (companies: N/3) | a one-seed `campaign` DAG run: the transmitter sized, the walk and its checks, the business rules, the detection report, CI's settings put back | about 70 exchanges per customer (50: 3,400) |

`BENCH_DEADLINE` (seconds, 3 hours by default) replaces the validator Job's 15 minutes for the
walks.

The points of the reference round, approved on 2026-12-02:

| History | Reports | JSON |
|---|---|---|
| 30x3 (CI) | 181,000 | 94 MB |
| 300x3 | 1.8 million | 0.9 GB |
| 480x6 | 5.8 million | 3 GB |
| 900x10 | 18 million | 10 GB |
| 1440x20 (every minute) | 57 million | 30 GB |

The walk points are 5 (CI), 50, 200 and 1,000 customers, and 3,000 if the validator copes.

## What is measured

For every Spark job, from its event log:
- **Run:** its duration and whether it ended. A job killed or out of memory leaves an unfinished
  log.
- **Work:** its tasks (and failed ones), input, output, shuffle and spill.
- **Memory peaks**, on the driver and on the busiest executor:
  - the heap;
  - the resident memory of the JVM;
  - the resident memory of its Python workers.

  The Kubernetes limit is heap plus overhead (1g + 768m, 1g + 1g for the business-rules driver),
  and these peaks are what the kernel compares with it (decision 35).
- **Executors lost**, with Spark's reason. Exit code 137 is a container killed for its memory.

The jobs write event logs only in a benchmark. A DAG run with `event_log` set turns them on:
- every Spark job's `sparkConf` carries the settings, rendered from the run's params;
- they are off by default, so CI's runs are as before;
- each job is tagged with `spark.ofar.benchmark` and `spark.ofar.point`;
- the logs go to `s3a://lakehouse/benchmark/eventlogs/`;
- the memory of the processes is polled every second (`spark.executor.processTreeMetrics`);
- the peaks are logged per stage.

For every Airflow task of the point's runs: its state and seconds, read from Airflow's API. For a
walk, this includes the walk the campaign triggered. A point's time is the sum of its tasks,
leaving out those that only wait for a run they triggered.

For storage, what the point's run left:
- every prefix `<...>/run=<id>` of the object store;
- its partition of every Iceberg table of `lake.ofb`.

The `benchmark` job writes the measures to `lake.ofb.benchmark_apps`, `benchmark_tasks` and
`benchmark_storage`, partitioned by benchmark. It also writes the report to
`s3a://lakehouse/reports/<name>/benchmark.md` and prints it.

## A first round: the small points (2026-12-02)

`bench-small-1` ran the history at 30x3 and 300x3 and the walk at 5 and 50 customers. It
validated the instrumentation. It is not the reference round.

| Point | Seconds | Object store MiB | Iceberg MiB |
|---|---|---|---|
| history 30x3 | 118 | 90 | 0.0 |
| history 300x3 | 233 | 887 | 0.0 |
| walk 5 | 238 | 8.5 | 0.8 |
| walk 50 | 615 | 41 | 3.4 |

Memory peaks in MiB, against a limit of 1,792 (business-rules driver: 2,048):

| Point | Job | Seconds | Spilled | Driver JVM RSS | Executor heap / JVM RSS |
|---|---|---|---|---|---|
| history 30x3 | operational | 61 | 0 | 1,068 | 942 / 1,454 |
| history 300x3 | operational | 141 | 754 | 1,171 | 963 / 1,451 |
| walk 5 | business-rules | 54 | 0 | 1,706 | 768 / 1,556 |
| walk 50 | business-rules | 55 | 0 | 1,512 | 915 / 1,508 |

- **The history:** ten times the reports cost about twice the time. The operational job reads
  8.4 GB and starts to spill to disk (754 MiB) at 300x3.
- **The walk:** the walk itself dominates (493 of 615 seconds at 50 customers), and the
  business rules barely grow (54 to 55 seconds).
- **The executors** already reach 1.45 to 1.56 GiB of resident memory at these volumes, against
  1.75 GiB. The heap is not what is near its limit (decision 35).
