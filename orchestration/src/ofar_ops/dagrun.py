"""A DAG run triggered and followed from the host (make pipeline; decision 69): Airflow's CLI in
the scheduler's pod, which runs the tasks (LocalExecutor). Prints a line when a task ends, then a
table of every task's duration; on a failure, the failed tasks' logs. Fails unless the run
succeeded."""

from __future__ import annotations

import datetime as dt
import json
import time

from .cluster import Cluster, OpsError

NS = "airflow"
# The scheduler is a StatefulSet (its logs on a volume): its one pod.
SCHEDULER = "airflow-scheduler-0"
FINAL = {"success", "failed"}
# The DAG a campaign triggers, a run per seed under <its run id>__s<seed> (decision 70): their
# tasks are summed up too, and the failed ones' logs shown.
CHILDREN = {"campaign": "validation_run", "operational_campaign": "operational", "limits_campaign": "limits"}


def airflow(cluster: Cluster, *args: str) -> str:
    return cluster.exec_pod(NS, SCHEDULER, ["airflow", *args], echo=False)


def as_json(text: str):
    """The JSON of an `airflow ... -o json` answer: from the first line that opens it (the CLI
    prints its warnings on standard output too, as log lines starting with a timestamp)."""
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line[:1] in "[{")
    return json.loads("\n".join(lines[start:]))


def wait_parsed(cluster: Cluster, dag_id: str, timeout: float = 180) -> None:
    """The DAG in the metadata database (the dag processor parsed it), or its import error."""
    deadline = time.monotonic() + timeout
    while True:
        if any(d["dag_id"] == dag_id for d in as_json(airflow(cluster, "dags", "list", "-o", "json"))):
            return
        errors = as_json(airflow(cluster, "dags", "list-import-errors", "-o", "json"))
        if errors:
            raise OpsError(f"import errors: {json.dumps(errors, indent=1)}")
        if time.monotonic() > deadline:
            raise OpsError(f"DAG {dag_id} not parsed after {timeout:.0f} s")
        time.sleep(5)


def seconds(start: str | None, end: str | None) -> float | None:
    if not start or not end:
        return None
    return (dt.datetime.fromisoformat(end) - dt.datetime.fromisoformat(start)).total_seconds()


def map_index(task: dict) -> str | None:
    """A mapped task instance's index; None for a task that is not mapped (the CLI gives "", -1
    or nothing)."""
    index = task.get("map_index")
    return None if index in (None, "", -1, "-1") else str(index)


def key(task: dict) -> str:
    """A task's name in the summaries: a mapped one's instances apart (runs[0], runs[1], ...)."""
    index = map_index(task)
    return task["task_id"] + (f"[{index}]" if index is not None else "")


def task_log(cluster: Cluster, dag_id: str, run_id: str, task: dict, lines: int = 120) -> str:
    """The end of a task's log in the scheduler's pod (JSON lines: their events, and a failure's
    exception)."""
    path = f"/opt/airflow/logs/dag_id={dag_id}/run_id={run_id}/task_id={task['task_id']}"
    if map_index(task) is not None:
        path += f"/map_index={map_index(task)}"
    raw = cluster.exec_pod(NS, SCHEDULER, ["sh", "-c", f"cat $(ls -d '{path}'/attempt=*.log | sort -V | tail -1) | tail -{lines}"], echo=False)
    events = []
    for line in raw.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            events.append(line)
            continue
        events.append(f"{record.get('level', '')[:1].upper()} {record.get('event', '')}")
        # A failure's exception comes as structured details, not in the event's text.
        for error in record.get("error_detail") or []:
            events.append(f"  {error.get('exc_type', '')}: {error.get('exc_value', '')}")
    return "\n".join(events)


def states(cluster: Cluster, dag_id: str, run_id: str) -> list[dict]:
    return as_json(airflow(cluster, "tasks", "states-for-dag-run", dag_id, run_id, "-o", "json"))


def table(cluster: Cluster, tasks: list[dict], indent: str = "") -> None:
    cluster.say(f"\n{indent}{'task':<45} {'state':<16} seconds")
    for t in sorted(tasks, key=lambda t: t.get("start_date") or "~"):
        took = seconds(t.get("start_date"), t.get("end_date"))
        cluster.say(f"{indent}{key(t):<45} {t['state'] or '-':<16} {'' if took is None else f'{took:.0f}'}")


def failed_logs(cluster: Cluster, dag_id: str, run_id: str, tasks: list[dict]) -> None:
    for t in tasks:
        if t["state"] == "failed":
            cluster.say(f"\n=== log of {dag_id} {run_id} {key(t)}\n{task_log(cluster, dag_id, run_id, t)}")


def children(cluster: Cluster, dag_id: str, run_id: str) -> list[tuple[str, list[dict]]]:
    """The runs a campaign's run triggered (their DAG's runs under <run_id>__...), oldest first."""
    child = CHILDREN.get(dag_id)
    if not child:
        return []
    runs = [r for r in as_json(airflow(cluster, "dags", "list-runs", child, "-o", "json"))
            if r["run_id"].startswith(run_id + "__")]
    return [(r["run_id"], states(cluster, child, r["run_id"])) for r in sorted(runs, key=lambda r: r["run_id"])]


def run(cluster: Cluster, dag_id: str, conf: dict | None = None, timeout: float = 3600) -> None:
    wait_parsed(cluster, dag_id)
    run_id = f"make__{dt.datetime.now(dt.UTC):%Y%m%dT%H%M%SZ}"
    airflow(cluster, "dags", "trigger", dag_id, "--run-id", run_id, "--conf", json.dumps(conf or {}))
    cluster.say(f"{dag_id} run {run_id} triggered")
    deadline, reported, state = time.monotonic() + timeout, set(), None
    while True:
        tasks = states(cluster, dag_id, run_id)
        for t in tasks:
            if t["state"] in FINAL | {"upstream_failed", "skipped"} and key(t) not in reported:
                reported.add(key(t))
                took = seconds(t.get("start_date"), t.get("end_date"))
                cluster.say(f"  {key(t)}: {t['state']}" + (f" ({took:.0f} s)" if took is not None else ""))
        runs = as_json(airflow(cluster, "dags", "list-runs", dag_id, "-o", "json"))
        state = next((r["state"] for r in runs if r["run_id"] == run_id), None)
        if state in FINAL:
            break
        if time.monotonic() > deadline:
            raise OpsError(f"{dag_id} run {run_id} not finished after {timeout:.0f} s")
        time.sleep(10)
    table(cluster, tasks)
    triggered = children(cluster, dag_id, run_id)
    for child_run, child_tasks in triggered:
        cluster.say(f"\n{CHILDREN[dag_id]} {child_run}")
        table(cluster, child_tasks, indent="  ")
    if state != "success":
        failed_logs(cluster, dag_id, run_id, tasks)
        for child_run, child_tasks in triggered:
            failed_logs(cluster, CHILDREN[dag_id], child_run, child_tasks)
        raise OpsError(f"{dag_id} run {run_id}: {state}")
    cluster.say(f"{dag_id} run {run_id}: success")
