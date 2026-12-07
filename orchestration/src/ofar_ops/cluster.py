"""The cluster operations the pipeline needs, through the Kubernetes API (decision 69).

The same code runs in Airflow's tasks (in-cluster configuration, the scheduler's service account)
and from make on the host (the kubeconfig of the kind cluster): what kubectl did in the shell
scripts it replaces (set env, rollout restart, rollout status, exec into a deployment's pod, a Job
replaced and waited for).
"""

from __future__ import annotations

import datetime as dt
import json
import sys
import time
from pathlib import Path
from typing import TextIO

import yaml
from kubernetes import client, config
from kubernetes.client.rest import ApiException
from kubernetes.stream import stream


class OpsError(RuntimeError):
    """A cluster operation that did not end as required (a rollout, a Job, a command)."""


def load_config() -> None:
    """In a pod, its service account; elsewhere, the current context of the kubeconfig."""
    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()


class Cluster:
    """The few Kubernetes calls the pipeline makes, with kubectl's semantics where it had them."""

    def __init__(self, out: TextIO | None = None, poll: float = 2.0) -> None:
        self.core = client.CoreV1Api()
        self.apps = client.AppsV1Api()
        self.batch = client.BatchV1Api()
        self.out = out or sys.stdout
        self.poll = poll

    def say(self, text: str) -> None:
        print(text, file=self.out, flush=True)

    # Deployments

    def exists(self, ns: str, deployment: str) -> bool:
        try:
            self.apps.read_namespaced_deployment(deployment, ns)
        except ApiException as e:
            if e.status == 404:
                return False
            raise
        return True

    def env(self, ns: str, deployment: str, name: str) -> str | None:
        """The value of an environment variable of the deployment's first container (None: unset)."""
        container = self.apps.read_namespaced_deployment(deployment, ns).spec.template.spec.containers[0]
        for var in container.env or []:
            if var.name == name:
                return var.value
        return None

    def set_env(self, ns: str, deployment: str, values: dict[str, str | None]) -> bool:
        """kubectl set env on the first container: a value sets, None removes. Only what differs is
        patched (an unchanged deployment does not roll). True when it changed."""
        current = self.apps.read_namespaced_deployment(deployment, ns).spec.template.spec.containers[0]
        present = {var.name: var.value for var in current.env or []}
        changes = []
        for name, value in values.items():
            if value is None:
                if name in present:
                    changes.append({"name": name, "$patch": "delete"})
            elif present.get(name) != value:
                changes.append({"name": name, "value": value})
        if not changes:
            return False
        body = {"spec": {"template": {"spec": {"containers": [{"name": current.name, "env": changes}]}}}}
        self.apps.patch_namespaced_deployment(deployment, ns, body)
        return True

    def restart(self, ns: str, deployment: str) -> None:
        """kubectl rollout restart: a new pod template, so new pods."""
        now = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        body = {"spec": {"template": {"metadata": {"annotations": {"kubectl.kubernetes.io/restartedAt": now}}}}}
        self.apps.patch_namespaced_deployment(deployment, ns, body)

    def rollout_status(self, ns: str, deployment: str, timeout: float = 180) -> None:
        """kubectl rollout status: the controller saw the last template, every replica is of it and
        available, and no old one is left."""
        deadline = time.monotonic() + timeout
        while True:
            d = self.apps.read_namespaced_deployment(deployment, ns)
            s, wanted = d.status, d.spec.replicas if d.spec.replicas is not None else 1
            if (
                (s.observed_generation or 0) >= d.metadata.generation
                and (s.updated_replicas or 0) == wanted
                and (s.replicas or 0) == wanted
                and (s.available_replicas or 0) == wanted
            ):
                return
            if time.monotonic() > deadline:
                raise OpsError(f"deployment {ns}/{deployment} not rolled out after {timeout:.0f} s")
            time.sleep(self.poll)

    def pod_of(self, ns: str, deployment: str) -> str:
        """A running, not terminating pod of the deployment (the newest), as kubectl exec deploy/x."""
        selector = self.apps.read_namespaced_deployment(deployment, ns).spec.selector.match_labels
        labels = ",".join(f"{k}={v}" for k, v in sorted(selector.items()))
        pods = [
            p
            for p in self.core.list_namespaced_pod(ns, label_selector=labels).items
            if p.status.phase == "Running" and p.metadata.deletion_timestamp is None
        ]
        if not pods:
            raise OpsError(f"no running pod of {ns}/{deployment}")
        return max(pods, key=lambda p: p.metadata.creation_timestamp).metadata.name

    def exec(self, ns: str, deployment: str, command: list[str], echo: bool = True) -> str:
        """Runs a command in a pod of the deployment and returns its standard output, failing on a
        non-zero exit. The output is copied to self.out as it comes when echo is on."""
        return self.exec_pod(ns, self.pod_of(ns, deployment), command, echo)

    def exec_pod(self, ns: str, pod: str, command: list[str], echo: bool = True) -> str:
        """The same in a pod named (a StatefulSet's)."""
        resp = stream(
            self.core.connect_get_namespaced_pod_exec, pod, ns, command=command,
            stdin=False, stdout=True, stderr=True, tty=False, _preload_content=False,
        )
        out = []
        while resp.is_open():
            resp.update(timeout=1)
            if resp.peek_stdout():
                chunk = resp.read_stdout()
                out.append(chunk)
                if echo:
                    self.out.write(chunk)
                    self.out.flush()
            if resp.peek_stderr():
                self.out.write(resp.read_stderr())
                self.out.flush()
        resp.close()
        if resp.returncode != 0:
            raise OpsError(f"{' '.join(command[:2])} in {ns}/{pod} exited with {resp.returncode}")
        return "".join(out)

    def run_script(self, ns: str, deployment: str, script: Path, *args: str) -> str:
        """A Python script of the repository run in a pod of the deployment, as
        `kubectl exec -i deploy/x -- python - <args> < script` did (the text goes as -c: sys.argv[1:]
        are the arguments in both)."""
        return self.exec(ns, deployment, ["python", "-c", script.read_text(), *args])

    def http_json(self, ns: str, deployment: str, url: str, method: str = "GET", body: dict | None = None) -> dict:
        """A JSON answer fetched from inside a pod of the deployment (the Services and the pods'
        localhost are reachable from there, not from the host); `body` sent as JSON."""
        data = None if body is None else json.dumps(body).encode()
        code = ("import json, urllib.request; "
                f"r = urllib.request.Request({url!r}, data={data!r}, method={method!r}, "
                "headers={'content-type': 'application/json'}); "
                "print(json.dumps(json.load(urllib.request.urlopen(r, timeout=10))))")
        return json.loads(self.exec(ns, deployment, ["python", "-c", code], echo=False))

    def wait_gone(self, ns: str, pod: str, timeout: float = 120) -> None:
        """Until the pod no longer exists (deleted with its owner)."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                self.core.read_namespaced_pod(pod, ns)
            except ApiException as e:
                if e.status == 404:
                    return
                raise
            if time.monotonic() > deadline:
                raise OpsError(f"pod {ns}/{pod} still there after {timeout:.0f} s")
            time.sleep(self.poll)

    # Jobs and ConfigMaps

    def apply_configmap(self, ns: str, name: str, files: dict[str, str]) -> None:
        body = client.V1ConfigMap(metadata=client.V1ObjectMeta(name=name, namespace=ns), data=files)
        try:
            self.core.replace_namespaced_config_map(name, ns, body)
        except ApiException as e:
            if e.status != 404:
                raise
            self.core.create_namespaced_config_map(ns, body)

    def delete_job(self, ns: str, name: str, timeout: float = 120) -> None:
        """kubectl delete job --wait: the Job and its pods gone."""
        try:
            self.batch.delete_namespaced_job(name, ns, propagation_policy="Foreground")
        except ApiException as e:
            if e.status == 404:
                return
            raise
        deadline = time.monotonic() + timeout
        while True:
            try:
                self.batch.read_namespaced_job(name, ns)
            except ApiException as e:
                if e.status == 404:
                    return
                raise
            if time.monotonic() > deadline:
                raise OpsError(f"job {ns}/{name} not deleted after {timeout:.0f} s")
            time.sleep(self.poll)

    def run_job(self, manifest: Path, timeout: float, deadline: int | None = None,
                env: dict[str, str] | None = None) -> None:
        """A Job of the repository replaced (the last one deleted, this one created) and waited for;
        its pod's log (every container, init ones too) printed; fails unless it completed. The
        fixed name keeps `make reports` reading its log afterwards (scripts/wait-job.sh did this).
        deadline replaces the manifest's activeDeadlineSeconds (a longer walk, the benchmark); env
        sets variables of its first container (the revocation scenario's settings)."""
        body = yaml.safe_load(manifest.read_text())
        if deadline is not None:
            body["spec"]["activeDeadlineSeconds"] = deadline
        if env:
            container = body["spec"]["template"]["spec"]["containers"][0]
            kept = [e for e in container.get("env", []) if e["name"] not in env]
            container["env"] = kept + [{"name": k, "value": v} for k, v in env.items()]
        ns, name = body["metadata"]["namespace"], body["metadata"]["name"]
        self.delete_job(ns, name)
        self.batch.create_namespaced_job(ns, body)
        deadline, state = time.monotonic() + timeout, None
        while time.monotonic() < deadline:
            conditions = self.batch.read_namespaced_job(name, ns).status.conditions or []
            done = {c.type for c in conditions if c.status == "True"} & {"Complete", "Failed"}
            if done:
                state = done.pop()
                break
            time.sleep(self.poll)
        self.print_job_logs(ns, name)
        self.say(f"Job {ns}/{name}: {state or f'no condition after {timeout:.0f}s'}")
        if state != "Complete":
            raise OpsError(f"job {ns}/{name}: {state or 'timed out'}")

    def print_job_logs(self, ns: str, name: str, tail: int = 200) -> None:
        for pod in self.core.list_namespaced_pod(ns, label_selector=f"job-name={name}").items:
            containers = [c.name for c in (pod.spec.init_containers or [])] + [c.name for c in pod.spec.containers]
            for container in containers:
                try:
                    # The raw body: the client's deserialisation turns the text into a bytes repr.
                    log = self.core.read_namespaced_pod_log(
                        pod.metadata.name, ns, container=container, tail_lines=tail, _preload_content=False
                    ).data.decode("utf-8", "replace")
                except ApiException as e:
                    log = f"(no log: {e.reason})\n"
                self.out.write(log)
            self.out.flush()
