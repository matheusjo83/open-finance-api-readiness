# Orchestration (Airflow)

Backlog item 23 (decisions 69 and 70). The pipeline runs as Airflow DAGs inside the kind cluster.
Make still builds the images and deploys the platform. After that, CI and the campaigns run
through Airflow.

## The installation

- **Airflow:** Apache Airflow 3.4.0 from its official Helm chart (1.22.0, pinned by SHA-256),
  with the LocalExecutor. It runs a scheduler, an API server and a DAG processor. There is no
  triggerer, Celery, Redis, StatsD or PgBouncer.
- **Metadata database:** a second database of the catalog's CloudNativePG Postgres (a `Database`
  and a managed role, `infra/k8s/catalog-db.yaml`).
- **Image:** `ofar/airflow:local` (`orchestration/Dockerfile`). It is the slim 3.4.0 image with:
  - the Kubernetes and Postgres providers, at Airflow's own constraints;
  - the DAGs;
  - `ofar_ops`;
  - the repository files the tasks read: the SparkApplications, the validator and k6 Jobs, the
    smokes, `infra/institutions.json` and `infra/campaigns.json`.
- **Permissions:** what the tasks may do, namespace by namespace, is in `infra/k8s/airflow.yaml`.
- **Footprint:** idle, Airflow takes about 690 MiB in the node.

```bash
make airflow-deploy        # image, chart, database, pool `spark` (about a minute warm)
make airflow-ui            # http://localhost:8081, no login (local only)
make orchestration-test    # the DAGs and ofar_ops, without a cluster
```

## The DAGs

All DAGs live in `orchestration/dags/ofar_pipeline.py`. None has a schedule: every run is on
demand.

| DAG | What it runs | make |
|---|---|---|
| `ci_pipeline` | CI's steps, from the walk to the limits job, as one run (the revocation scenario between them) | `make pipeline` |
| `validation_run` | a walk (optionally with a seed, a run id and rates), its checks, the business rules | |
| `detection_report` | the detection report over runs, gated | |
| `operational` | a 90-day history and the operational job, gated | |
| `limits` | a limits run, its check and the limits job, gated | |
| `revocation` | the revocation scenario (params `lag`, `settings`), failed unless pass ([revocation.md](revocation.md)) | `make revocation` (direct) |
| `campaign` | a `validation_run` per seed, one report over all, CI's settings put back | `make campaign` and its kinds |
| `operational_campaign` | an `operational` run per seed, one report over all, gated | `make operational-campaign` |
| `limits_campaign` | a `limits` run per seed, one report over all, gated | `make limits-campaign` |

How the tasks run:

- **Spark jobs:** they go through the provider's `SparkKubernetesOperator`, under the fixed names
  of their SparkApplications. Each application is kept after it ends, because `make reports` and
  `make diagnose` read the drivers' logs. They run one at a time (pool `spark`, one slot).
- **Other steps:** they go through `ofar_ops` (Python and the Kubernetes client). Make runs the
  same code from the host. The steps are:
  - aligning the institutions before a walk;
  - the validator and k6 Jobs;
  - configuring the proxies;
  - the smokes, executed in the proxy's pod.
- **Retries:** one retry on infrastructure steps, none on smokes and gates (a failed gate is a
  finding).
- **Never two at once:** two of these DAGs must not run at the same time. They share the proxies
  and the transmitters, and `max_active_runs` only holds within one DAG.

`make pipeline` and the campaign targets trigger a run and follow it (`ofar_ops dag-run`). They
print:
- a line as each task ends;
- a table of every task's duration, plus each triggered run's table for a campaign;
- the logs of the failed tasks, including those of the triggered runs.

## Campaigns

A campaign triggers the single-run DAG once per seed:
- **One seed at a time:** the trigger task is mapped, with at most one instance at a time, and
  each instance waits for its run to end.
- **Run ids:** each triggered run is named `<campaign run>__s<seed>`.
- **The last seed goes last:** its run can then report over all the others. In the operational
  and limits campaigns, it writes the campaign's report.

`campaign` (decision 70):

1. Restarts Keycloak, which drops the sessions of earlier walks (they last a consent, decision 72),
   and sizes the first transmitter (`customers`, `companies`).
2. Triggers one `validation_run` per seed, with the run id `<name>-seed<k>` and the preset's rates.
   A `configure` task sets the first proxy's seed, run id and rates. Every other deployed
   institution's proxy gets the seed plus 1000 times its place in `infra/institutions.json`.
3. Writes one detection report over all the runs, named `<name>`. It is not gated, as before: the
   reference mix has findings.
4. Puts CI's settings back with trigger rule `all_done`: seed 218, a generated run id, default
   rates, 5 customers and 3 companies.

A last task, `outcome`, fails the DAG run when any step failed. Without it, the restore step
would end the run as a success.

The kinds of campaign differ only in their rates, which are presets in `infra/campaigns.json`:

| preset | make | rates |
|---|---|---|
| `reference` | `make campaign` | the proxy's defaults |
| `focused` | `make focused-campaign` | contract classes off, business classes boosted (decision 37) |
| `payments` | `make payments-campaign` | data APIs' classes off (decision 57) |
| `status` | `make status-campaign` | response classes off, payment status classes boosted (decision 62) |

`RATES='{...}'` replaces a preset's rates.

`make institutions-campaign` first deploys all three institutions. Make does this step, not the
DAG, because the institutions' manifests come from the PKI on the host. It then runs `campaign`
with the CI's walk (5 customers, 3 companies). Afterwards it puts CI's two institutions back,
even on failure.

The operational and limits campaigns gate each run on its own report (`<name>-seed<k>`). The last
run also writes the report over all the runs (`<name>`). Gating each run fails no campaign that
would otherwise pass: precision and recall 1 over all the runs hold over each one. The limits
runs are named `limits-s<seed>-<name>-<HHMMSS>`, so a campaign run again under the same name does
not overwrite the earlier one.

**Equivalence.** `make institutions-campaign SEEDS=8 REPORT_NAME=institutions-20261202d` ran
through the DAGs against the reference `institutions-20261202c`, which the script ran
([institutions-report.md](institutions-report.md)). It took 34 minutes, against 32. It had the
same 13,864 exchanges and 242 payments. Precision was 100 % and conditional recall 100 % in every
layer and every institution, and `beta` had nothing flagged. The counts per class differ, for
example contract positives 754 against 770. The consents get random ids (decision 63), so two
runs of the script differ the same way.

The bash scripts that did this before (`scripts/campaign.sh`, `institutions-campaign.sh`,
`operational-campaign.sh`, `limits-campaign.sh`) are gone. The make targets kept their names and
their variables.

## CI

The platform job deploys Airflow (`make airflow-deploy`) and runs `make pipeline`. These replace
the eight make steps from the validator to the limits job. The checks job runs the DAG and
`ofar_ops` tests. The jobs' reports are printed in their tasks' logs in Airflow, not in CI's step log. CI's
`reports` artifact therefore carries every driver's log, the history's and the operational
job's included (`make reports`). Measured on PR #62 against main: the platform job went from 808 s to 793 s.
Airflow's deploy (93 s) is paid back by running the history beside the walk in the pipeline
(403 s against 505 s for the old steps).

## Out of scope

- The security job (a cluster of its own, still make).
- Schedules and date backfills: a campaign varies the seed, not a date.
- The KubernetesExecutor.
- Authentication in the UI.
