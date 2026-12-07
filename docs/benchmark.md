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

The walk points are 5 (CI), 50, 200 and 1,000 customers. The 3,000 point was not run: it is
extrapolated from the 1,000 one (below).

## What is measured

For every Spark job, from its event log:
- **Run:** its duration and whether it ended. A job killed or out of memory leaves an unfinished
  log.
- **Work:** its tasks (and failed ones), input, output, shuffle and spill.
- **Memory peaks**, on the driver and on the busiest executor:
  - the heap;
  - the resident memory of the JVM;
  - the resident memory of its Python workers.

  The Kubernetes limit is heap plus overhead (1g + 768m; 1g + 1g for the business-rules driver;
  1g + 1536m for the operational job's executor since decision 72), and these peaks are what the
  kernel compares with it (decision 35).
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

## The reference round (2026-12-02 to 2026-12-07)

`reference-20261202` ran every point at the settings of v4.1.0. Two points broke, and a round of
tuning (decision 72) fixed them; the walk at 1,000 customers then showed four more limits, none of
them Spark's. The logs are kept outside the repository, as the campaigns' are.

### The history

| Point | Reports | JSON MiB | Point seconds | Operational job seconds | Spilled MiB | Executor JVM RSS MiB | Executors lost |
|---|---|---|---|---|---|---|---|
| 30x3 (CI) | 181,000 | 90 | 108 | 54 | 0 | 1,462 | 0 |
| 300x3 | 1.8 million | 887 | 218 | 130 | 754 | 1,451 | 0 |
| 480x6 | 5.8 million | 2,834 | 523 | 348 | 14,154 | 1,623 | 0 |
| 900x10, reference | 18 million | 8,871 | 1,857 | 1,387 | 70,684 | 1,749 | 1 |
| 900x10, tuned | 18 million | 8,871 | 1,551 | 1,042 | 52,447 | 1,738 | 0 |
| 1440x20, reference | 57 million | 28,428 | 6,894 (failed) | 5,403 (failed) | 226,168 | 1,756 | 4 |
| 1440x20, 64 partitions | 57 million | 28,428 | 6,681 (failed) | 5,044 (failed) | 150,378 | 1,752 | 4 |
| 1440x20, tuned | 57 million | 28,428 | 5,430 | 3,310 | 180,490 | 1,970 | 0 |

- **The curve.** The history job is linear in the reports (28 s at CI, 2,097 s at a full day:
  about 37 µs a report). The operational job is too until its data passes the executor's memory:
  from 480x6 it spills (14 GB), and at 900x10 it spills 70 GB and loses an executor.
- **What broke.** At 1440x20 the executor was OOMKilled four times and Spark gave up. Its heap
  never passed 1 GB: the JVM's resident memory reached 1,756 MiB against a limit of 1,792. What
  grew is off the heap: the shuffle's buffers and the Parquet and S3 reads.
- **The tuning, one round inside the node.**
  - 64 shuffle partitions instead of 4. That is enough at 900x10 (a third faster, no executor
    lost), not at 1440x20. At CI's volume 64 cost 100 seconds of small tasks (118 → 220 s on CI's
    runner): the job caches its pairs, and Spark 3.5's adaptive execution does not merge a cached
    plan's partitions; at 480x6 too, 64 were slower than 4 (405 s against 348). So the job counts
    its input first and takes 64 only past 4 GiB of reports (900x10 and up), 4 below
    (`partitions-20261207`: 30x3 in 53 s with 4).
  - An overhead of 1536m instead of 768m on the operational job's executor (a pod of 2.5 GiB).
    At 1440x20 its JVM then peaks at 1,970 MiB, and the job ends in 3,310 seconds with no
    executor lost.
- **Storage.** About 500 bytes of JSON a report: 28 GB for a full day. The jobs write nothing to
  Iceberg at these points: the operational report is a log.

### The walk

| Customers | Exchanges | Point seconds | Walk seconds | Business rules (job s) | Report (job s) | Object store MiB | Iceberg MiB |
|---|---|---|---|---|---|---|---|
| 5 (CI) | about 550 | 219 | 107 | 47 | 22 | 8.5 | 0.8 |
| 50 | 3,400 | 573 | 461 | 50 | 22 | 41 | 3.4 |
| 200 | 14,000 | 1,749 | 1,621 | 57 | 24 | 141 | 11.4 |
| 1,000 | 92,092 | 7,772 | 7,561 | 112 | 32 | 717 | 57 |

- **The walk dominates.** About 7.5 seconds a customer, one request at a time through the
  gateway, the proxy and the transmitter. The business rules and the report barely grow: 112 and
  32 seconds at 1,000 customers. Their peaks stay where they were at 5 (business-rules driver:
  1,551 MiB of 2,048; executor: 1,436 of 1,792).
- **What broke on the way to 1,000**, in this order (decision 72):
  1. The transmitter holds its dataset in memory (about 65 MiB plus 0.23 MiB a customer): at
     256Mi it was OOMKilled. Its limit is now 1Gi.
  2. After 78 minutes the walk's first customer's refresh token was refused (`Token is not
     active`). Keycloak ends a user session after 30 idle minutes by default, and with it its
     refresh tokens. FAPI-BR v2.2.0 8.1 item 11 asks for a refresh token that lives no shorter
     than its consent. The realms now keep sessions for 366 days, a day more than the
     transmitter's longest consent.
  3. Keycloak then keeps every session of the walk in memory: about 1.7 GB at 1,000 customers. It
     was OOMKilled at 1Gi. Its limit is now 2Gi, and a campaign restarts it before its first walk
     (`fresh_authorisation_server`): it imports the realms afresh at every start.
  4. The in-cluster checks after the walk (`validator_smoke`, `telemetry_smoke`) read every
     exchange of the run into lists, in the proxy's pod of 384Mi: 400 MB of JSON. They now read
     the records one at a time and keep only the fields they check.
- **A finding the scale gave.** The validator's check found 1 result of 92,092 that disagreed with
  its label: a rejected payment (insufficient balance) listed with its `rejectionReason` by
  `GET /consents/{consentId}/pix/payments`, whose items declare no such field
  ([spec-findings.md](spec-findings.md)). The transmitter's items now carry the eleven fields the
  schema requires and nothing more. Such a rejection is rare: no smaller walk had one.

### 3,000 customers, extrapolated

Not run (decided on 2026-12-07): it would take about 6.3 hours, more than the 4 hours the walk
was given. From the 1,000 point:

| What | At 1,000 | At 3,000 |
|---|---|---|
| Walk | 7,561 s | about 22,700 s (6.3 h) |
| Transmitter's memory | about 300 MiB | about 740 MiB, inside 1Gi |
| Keycloak's sessions | about 1.7 GB | about 5 GB: past its 2Gi and near what kind has free |
| Object store | 717 MiB | about 2.1 GB |
| Business rules | 112 s | about 250 s |

So kind on this laptop stops at the walk's duration and Keycloak's memory, not at Spark.

## What a real cluster would change (not run)

- **The operational job** read 268 GB and spilled 180 GB on one executor of one core at a full
  day. Spread over executors with the same 2.5 GiB each, the 64 partitions give each about 300 MB
  of shuffle; 8 executors would bring the job from 55 minutes to roughly 10, if the object store keeps up.
  The history job is a single pass and would scale the same way.
- **Keycloak** here runs on H2 inside its pod (`--db=dev-file`). With a real database its
  persistent user sessions live in a table, and the pod's memory holds only a bounded cache of
  them: the 1.7 GB per 1,000 customers stops being the pod's problem.
- **The walk** is one request at a time by design. A receiver walking thousands of customers would
  run several walkers, each with its own run.

