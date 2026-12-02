"""ofar_ops without a cluster: kubectl's semantics of set env and rollout status on a fake API, and
the institutions' alignment before a walk on a fake cluster (decision 69)."""

import io
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from ofar_ops import steps
from ofar_ops.cluster import Cluster, OpsError

ROOT = Path(__file__).parents[2]


def deployment(env=None, generation=1, observed=1, replicas=1, updated=1, available=1, total=1):
    container = NS(name="app", env=[NS(name=k, value=v) for k, v in (env or {}).items()])
    return NS(
        metadata=NS(generation=generation),
        spec=NS(replicas=replicas, template=NS(spec=NS(containers=[container]))),
        status=NS(observed_generation=observed, updated_replicas=updated, replicas=total, available_replicas=available),
    )


class FakeApps:
    def __init__(self, *states):
        self.states, self.patches = list(states), []

    def read_namespaced_deployment(self, name, ns):
        return self.states.pop(0) if len(self.states) > 1 else self.states[0]

    def patch_namespaced_deployment(self, name, ns, body):
        self.patches.append(body)


def cluster_with(apps) -> Cluster:
    c = Cluster.__new__(Cluster)
    c.apps, c.out, c.poll = apps, io.StringIO(), 0
    return c


def test_set_env_patches_only_what_differs():
    apps = FakeApps(deployment({"DEFECT_SEED": "1", "RUN_ID": "a", "DEFECT_RATES": ""}))
    c = cluster_with(apps)
    assert c.set_env("ofb", "proxy", {"DEFECT_SEED": "1", "RUN_ID": None, "DEFECT_RATES": "{}"})
    (env,) = [x["env"] for x in apps.patches[0]["spec"]["template"]["spec"]["containers"]]
    assert env == [{"name": "RUN_ID", "$patch": "delete"}, {"name": "DEFECT_RATES", "value": "{}"}]
    assert not cluster_with(FakeApps(deployment({"A": "1"}))).set_env("ofb", "proxy", {"A": "1", "B": None})


def test_rollout_status_waits_for_the_new_replicas_only():
    rolling = deployment(generation=2, observed=2, updated=1, available=1, total=2)  # an old pod left
    done = deployment(generation=2, observed=2)
    cluster_with(FakeApps(deployment(generation=2, observed=1), rolling, done)).rollout_status("ofb", "proxy")
    with pytest.raises(OpsError):
        cluster_with(FakeApps(rolling)).rollout_status("ofb", "proxy", timeout=0)


class FakeCluster:
    """The calls align_institutions makes, recorded."""

    def __init__(self, deployed, proxy_runs):
        self.deployed, self.proxy_runs, self.calls = deployed, proxy_runs, []

    def exists(self, ns, name):
        return name in self.deployed

    def restart(self, ns, name):
        self.calls.append(("restart", name))

    def rollout_status(self, ns, name):
        self.calls.append(("status", name))

    def http_json(self, ns, name, url):
        return {"run_id": self.proxy_runs["proxy"]}

    def env(self, ns, name, var):
        return self.proxy_runs.get(name)

    def set_env(self, ns, name, values):
        self.calls.append(("set", name, values["RUN_ID"]))

    def say(self, text):
        self.calls.append(("say", text))


def test_align_institutions_fresh_transmitters_and_one_run():
    names = [e["slug"] for e in json.loads((ROOT / "infra/institutions.json").read_text())["institutions"]]
    first, second = names[0], names[1]
    # The first institution keeps v3's names; the second is deployed; the rest are not.
    fake = FakeCluster(
        {"transmitter", f"transmitter-{second}"},
        {"proxy": "run-1", f"proxy-{second}": "old"},
    )
    assert first and steps.align_institutions(fake, ROOT) == "run-1"
    assert fake.calls == [
        ("restart", "transmitter"),
        ("restart", f"transmitter-{second}"),
        ("status", "proxy"),
        ("set", f"proxy-{second}", "run-1"),
        ("status", "transmitter"),
        ("status", "proxy"),
        ("status", f"transmitter-{second}"),
        ("status", f"proxy-{second}"),
        ("say", "run run-1: institutions 2"),
    ]
