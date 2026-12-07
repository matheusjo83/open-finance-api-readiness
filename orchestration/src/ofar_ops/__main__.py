"""make's entry to ofar_ops (decision 69), from the host through the kubeconfig:

  python -m ofar_ops validate                  the institutions aligned, the validator's Job
  python -m ofar_ops limits-run SEED [RUN_ID]  one run of the limits layer
  python -m ofar_ops revocation [--lag L] [REVOCATION_X=V ...]
                                               the revocation scenario (decision 73): the proxy's
                                               classes off, revocation-lag L (seconds or JSON)
  python -m ofar_ops dag-run DAG [KEY=VALUE ...] [--timeout S]
                                               a DAG run triggered with those params, followed
                                               and summed up (a value is JSON when it parses as
                                               such, a string otherwise)

The repository is OFAR_ROOT (make passes its own directory)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import dagrun, steps
from .cluster import Cluster, OpsError, load_config


def conf(pairs: list[str]) -> dict:
    """KEY=VALUE pairs as a DAG run's conf: a value is JSON (a number, an object, null) when it
    parses as JSON, the text itself otherwise (a name)."""
    out = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not key:
            raise SystemExit(f"ofar_ops: not KEY=VALUE: {pair!r}")
        try:
            out[key] = json.loads(value)
        except ValueError:
            out[key] = value
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ofar_ops")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("validate")
    limits = sub.add_parser("limits-run")
    limits.add_argument("seed", type=int)
    limits.add_argument("run_id", nargs="?")
    revocation = sub.add_parser("revocation")
    revocation.add_argument("--lag", default="", help="the proxy's REVOCATION_LAG (empty: off)")
    revocation.add_argument("settings", nargs="*", metavar="REVOCATION_X=V", help="the scenario's settings")
    dag = sub.add_parser("dag-run")
    dag.add_argument("dag_id")
    dag.add_argument("params", nargs="*", metavar="KEY=VALUE", help="the run's params")
    dag.add_argument("--timeout", type=float, default=3600, help="seconds to wait for the run")
    args = parser.parse_args(argv)

    root = Path(os.environ.get("OFAR_ROOT", Path.cwd()))
    load_config()
    cluster = Cluster()
    try:
        if args.command == "validate":
            steps.validate(cluster, root)
        elif args.command == "limits-run":
            steps.limits_run(cluster, root, args.seed, args.run_id)
        elif args.command == "revocation":
            steps.revocation(cluster, root, args.lag, {k: str(v) for k, v in conf(args.settings).items()})
        else:
            dagrun.run(cluster, args.dag_id, conf(args.params), timeout=args.timeout)
    except OpsError as e:
        print(f"ofar_ops: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
