"""The pipeline's steps that are not a Spark job: what scripts/align-institutions.sh and
scripts/limits-run.sh did, and the validator's Job (decision 69). Airflow's tasks and make run
these same functions; ROOT is the repository (on the host) or its copy in the Airflow image."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from .cluster import Cluster

NS = "ofb"
SECURITY_NS = "security"


def proxy_run_id(cluster: Cluster, deployment: str = "proxy") -> str:
    """The run a proxy writes its labels to (make's PROXY_RUN_ID and LIMITS_RUN_ID)."""
    return cluster.http_json(NS, deployment, "http://localhost:8080/_proxy/run")["run_id"]


def deployed_institutions(cluster: Cluster, root: Path) -> list[str]:
    """The suffixes of the institutions of infra/institutions.json with a transmitter in the
    cluster: "" for the first (v3's names), "-<slug>" for the others (decision 65)."""
    entries = json.loads((root / "infra/institutions.json").read_text())["institutions"]
    suffixes = ["" if i == 0 else "-" + e["slug"] for i, e in enumerate(entries)]
    return [s for s in suffixes if cluster.exists(NS, "transmitter" + s)]


def align_institutions(cluster: Cluster, root: Path) -> str:
    """Before a walk (decision 66): every deployed institution starts from a fresh transmitter, and
    every institution's proxy writes its labels to the walk's run, the first proxy's (a campaign
    sets it there), set on the others when theirs differs (which rolls them). Returns the run id."""
    deployed = deployed_institutions(cluster, root)
    for suffix in deployed:
        cluster.restart(NS, "transmitter" + suffix)
    cluster.rollout_status(NS, "proxy")
    run_id = proxy_run_id(cluster)
    for suffix in deployed:
        if suffix and cluster.env(NS, "proxy" + suffix, "RUN_ID") != run_id:
            cluster.set_env(NS, "proxy" + suffix, {"RUN_ID": run_id})
    for suffix in deployed:
        cluster.rollout_status(NS, "transmitter" + suffix)
        cluster.rollout_status(NS, "proxy" + suffix)
    cluster.say(f"run {run_id}: institutions {len(deployed)}")
    return run_id


def validate(cluster: Cluster, root: Path, deadline: int = 900) -> str:
    """One validation run (make validate): the institutions aligned, then the validator's Job
    through the gateways and the proxies, which may take deadline seconds (the manifest's 900 by
    default; more for a large walk). Returns the run id."""
    cluster.delete_job(NS, "contract-validator")
    run_id = align_institutions(cluster, root)
    cluster.run_job(root / "infra/k8s/validator.yaml", deadline, None if deadline == 900 else deadline)
    return run_id


def ensure_event_log_dir(cluster: Cluster) -> None:
    """The Spark jobs' event log directory in the object store (decision 71): Spark refuses to
    start when it is missing, and an object store has no empty directories, so its marker object
    is written, from the proxy's pod (it has the bucket's credentials and boto3)."""
    code = """
import boto3, os
s3 = boto3.client("s3", endpoint_url=os.environ["S3_ENDPOINT"], region_name=os.environ["AWS_REGION"],
                  aws_access_key_id=os.environ["S3_ACCESS_KEY_ID"],
                  aws_secret_access_key=os.environ["S3_SECRET_ACCESS_KEY"])
s3.put_object(Bucket="lakehouse", Key="benchmark/eventlogs/", Body=b"")
"""
    cluster.exec(NS, "proxy", ["python", "-c", code])


def wait_new_pods(cluster: Cluster, run_id: str, instance: str, timeout: float = 90) -> None:
    """Right after a rollout a Service may still route to the old pod: waits until the limits
    proxy's and the transmitter's Services answer from the new pods five times in a row."""
    code = f"""
import json, sys, time, urllib.request
def get(url, key):
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return json.load(r)[key]
    except Exception:
        return None
expected = {{("http://proxy-limits.ofb.svc/_proxy/run", "run_id"): {run_id!r},
            ("http://transmitter.ofb.svc/healthz", "instance"): {instance!r}}}
deadline, seen = time.monotonic() + {timeout}, 0
while seen < 5:
    seen = seen + 1 if all(get(url, key) == value for (url, key), value in expected.items()) else 0
    if time.monotonic() > deadline:
        sys.exit("the Services do not answer from the new pods after {timeout:.0f} s")
    time.sleep(0.5)
"""
    cluster.exec(NS, "proxy-limits", ["python", "-c", code])


def limits_run(cluster: Cluster, root: Path, seed: int, run_id: str | None = None, timeout: float = 600) -> str:
    """One run of the limits layer (docs/limits.md): the limits proxy with the seed and a run id of
    its own, a fresh transmitter (the load's origins are the same in every run, so both start
    from zero counters), then the k6 Job and the upload of its log. Returns the run id."""
    run_id = run_id or f"limits-s{seed}-{dt.datetime.now(dt.UTC):%Y%m%dT%H%M%SZ}"
    cluster.set_env(NS, "proxy-limits", {"DEFECT_SEED": str(seed), "RUN_ID": run_id})
    cluster.restart(NS, "transmitter")
    cluster.rollout_status(NS, "transmitter")
    cluster.rollout_status(NS, "proxy-limits")
    instance = cluster.http_json(NS, "transmitter", "http://localhost:8080/healthz")["instance"]
    wait_new_pods(cluster, run_id, instance)
    cluster.apply_configmap(NS, "limits-k6", {"limits.js": (root / "infra/k6/limits.js").read_text()})
    cluster.run_job(root / "infra/k8s/limits-k6.yaml", timeout)
    cluster.say(f"limits run {run_id} (seed {seed})")
    return run_id


def smoke(cluster: Cluster, root: Path, name: str, deployment: str = "proxy") -> None:
    """One of the in-cluster checks (scripts/<name>_smoke.py) run in a pod of the deployment, as
    make's *-smoke targets do."""
    cluster.run_script(NS, deployment, root / f"scripts/{name}_smoke.py")


# Detection campaigns (decision 70): what scripts/campaign.sh did around each walk.

# The settings CI's walk runs with, put back after a campaign: the proxy's defect seed and rates
# (its defaults: DEFECT_RATES empty) and the first transmitter's size.
DEFAULT_SEED, DEFAULT_CUSTOMERS, DEFAULT_COMPANIES = 218, 5, 3


def preset_rates(root: Path, preset: str) -> dict | None:
    """The rates of a kind of campaign (infra/campaigns.json): None, the proxy's defaults."""
    presets = json.loads((root / "infra/campaigns.json").read_text())["presets"]
    if preset not in presets:
        raise ValueError(f"no campaign preset {preset!r}: one of {', '.join(presets)}")
    return presets[preset]["rates"]


def size_transmitter(cluster: Cluster, customers: int, companies: int) -> None:
    """The first institution's transmitter with that many customers and companies, rolled out."""
    cluster.set_env(NS, "transmitter", {
        "TRANSMITTER_CUSTOMERS": str(customers), "TRANSMITTER_COMPANIES": str(companies),
    })
    cluster.rollout_status(NS, "transmitter")


def fresh_authorisation_server(cluster: Cluster) -> None:
    """Keycloak restarted before a campaign: its sessions last a consent (366 days, 8.1 item 11),
    so a walk's stay in memory after it ends; a 1,000-customer walk left 1.7 GB of them, and the
    next walk on the same pod would have passed its 2Gi (decision 72). It imports the realms
    afresh at every start."""
    cluster.restart(SECURITY_NS, "keycloak")
    cluster.rollout_status(SECURITY_NS, "keycloak", timeout=360)


def configure_run(cluster: Cluster, root: Path, seed: int, run_id: str, rates: dict | None) -> None:
    """The proxies set for one run of a campaign: the first with the seed, the run id and the
    rates; every other deployed institution's with a seed of its own, the seed plus 1000 times its
    place in infra/institutions.json (its rates are its profile's). The walk (validate) then puts
    their run ids on the first's."""
    cluster.set_env(NS, "proxy", {
        "DEFECT_SEED": str(seed), "RUN_ID": run_id, "DEFECT_RATES": json.dumps(rates) if rates else "",
    })
    entries = json.loads((root / "infra/institutions.json").read_text())["institutions"]
    others = [f"proxy-{e['slug']}" for e in entries[1:]]
    for place, deployment in enumerate(others, 1):
        if cluster.exists(NS, deployment):
            cluster.set_env(NS, deployment, {"DEFECT_SEED": str(seed + 1000 * place)})
    for deployment in ["proxy", *others]:
        if cluster.exists(NS, deployment):
            cluster.rollout_status(NS, deployment)
    cluster.say(f"run {run_id}: seed {seed}, rates {'default' if not rates else len(rates)}")


def restore_defaults(cluster: Cluster) -> None:
    """After a campaign, even a failed one: CI's walk settings back (seed, no run id: a generated
    one; default rates; the transmitter's size)."""
    cluster.set_env(NS, "proxy", {"DEFECT_SEED": str(DEFAULT_SEED), "RUN_ID": None, "DEFECT_RATES": ""})
    size_transmitter(cluster, DEFAULT_CUSTOMERS, DEFAULT_COMPANIES)
    cluster.rollout_status(NS, "proxy")


# The revocation scenario's settings make passes on (docs/revocation.md).
REVOCATION_SETTINGS = ("REVOCATION_DEADLINE", "REVOCATION_INTERVAL", "REVOCATION_TIMEOUT", "REVOCATION_WINDOW",
                       "REVOCATION_MAX_GAP")
SCENARIO_URL = "http://localhost:8080/_proxy/scenario"


def revocation(cluster: Cluster, root: Path, lag: str = "", settings: dict[str, str] | None = None) -> str:
    """The revocation scenario (decision 73): the first proxy in the scenario's mode (its drawn
    classes off, which would answer for the transmitter: consent-not-enforced serves a revoked
    consent at its rate; the timed class revocation-lag as asked, empty: off, the transmitter
    measured as it is; labels in the run `<run>-revocation`), the scenario's Job, then the proxy
    back to its run, even when the Job fails. No restart: the walk's run stays the proxy's (make
    reports collects it). Returns the scenario's run id. Fails, after printing the Job's log,
    when the verdict is not pass."""
    unknown = set(settings or {}) - set(REVOCATION_SETTINGS)
    if unknown:
        raise ValueError(f"revocation: unknown settings {sorted(unknown)}")
    cluster.http_json(NS, "proxy", SCENARIO_URL, method="DELETE")  # a mode an aborted run left on
    run_id = cluster.http_json(NS, "proxy", SCENARIO_URL, method="POST", body={"revocation_lag": lag or None})["run_id"]
    try:
        cluster.say(f"revocation scenario: run {run_id}, proxy classes off, revocation-lag {lag or 'off'}")
        cluster.run_job(root / "infra/k8s/revocation.yaml", 360, env={k: v for k, v in (settings or {}).items() if v})
        return run_id
    finally:
        cluster.http_json(NS, "proxy", SCENARIO_URL, method="DELETE")
