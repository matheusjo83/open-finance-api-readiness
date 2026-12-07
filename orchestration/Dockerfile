# Airflow for the pipeline (decision 69): the slim image of Airflow 3.4.0 (no providers but the
# core's), its linux/amd64 manifest pinned by digest, with the two providers the DAGs need (the
# Kubernetes one: SparkApplications and the cluster's API; Postgres: the metadata database's
# driver) at the versions of Airflow's own constraints for 3.4.0 and Python 3.12, fetched by make
# and pinned by SHA-256 (AIRFLOW_CONSTRAINTS in the Makefile). Then ofar_ops, the DAGs, and the
# files of the repository the tasks read, under /opt/ofar (OFAR_ROOT).
# Build context: the repository root (make airflow-image), filtered by Dockerfile.dockerignore.
FROM apache/airflow:slim-3.4.0-python3.12@sha256:f22518ba835f4b73d6b75ff32c6b4eda10a5ef0abac18f2d7c11ceced8b651b2

COPY .cache/airflow/constraints.txt /tmp/constraints.txt
RUN pip install --no-cache-dir --constraint /tmp/constraints.txt \
      "apache-airflow==3.4.0" \
      "apache-airflow-providers-cncf-kubernetes==10.25.0" \
      "apache-airflow-providers-postgres==7.1.1"

ENV OFAR_ROOT=/opt/ofar PYTHONPATH=/opt/ofar/lib
COPY orchestration/src/ofar_ops/ /opt/ofar/lib/ofar_ops/
COPY orchestration/dags/ /opt/airflow/dags/
COPY infra/institutions.json infra/campaigns.json /opt/ofar/infra/
COPY infra/k8s/validator.yaml infra/k8s/limits-k6.yaml infra/k8s/revocation.yaml /opt/ofar/infra/k8s/
COPY infra/k6/limits.js /opt/ofar/infra/k6/limits.js
COPY scripts/validator_smoke.py scripts/telemetry_smoke.py scripts/limits_smoke.py /opt/ofar/scripts/
COPY jobs/business/sparkapp.yaml /opt/ofar/jobs/business/sparkapp.yaml
COPY jobs/report/sparkapp.yaml /opt/ofar/jobs/report/sparkapp.yaml
COPY jobs/history/sparkapp.yaml /opt/ofar/jobs/history/sparkapp.yaml
COPY jobs/operational/sparkapp.yaml /opt/ofar/jobs/operational/sparkapp.yaml
COPY jobs/limits/sparkapp.yaml /opt/ofar/jobs/limits/sparkapp.yaml
COPY jobs/benchmark/sparkapp.yaml /opt/ofar/jobs/benchmark/sparkapp.yaml
