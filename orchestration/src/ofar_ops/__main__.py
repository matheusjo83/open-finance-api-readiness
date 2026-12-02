"""make's entry to ofar_ops (decision 69), from the host through the kubeconfig:

  python -m ofar_ops validate                  the institutions aligned, the validator's Job
  python -m ofar_ops limits-run SEED [RUN_ID]  one run of the limits layer
  python -m ofar_ops dag-run DAG [CONF]        a DAG run triggered, followed and summed up

The repository is OFAR_ROOT (make passes its own directory)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import dagrun, steps
from .cluster import Cluster, OpsError, load_config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ofar_ops")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("validate")
    limits = sub.add_parser("limits-run")
    limits.add_argument("seed", type=int)
    limits.add_argument("run_id", nargs="?")
    dag = sub.add_parser("dag-run")
    dag.add_argument("dag_id")
    dag.add_argument("conf", nargs="?", default="{}", help="the run's conf, JSON")
    args = parser.parse_args(argv)

    root = Path(os.environ.get("OFAR_ROOT", Path.cwd()))
    load_config()
    cluster = Cluster()
    try:
        if args.command == "validate":
            steps.validate(cluster, root)
        elif args.command == "limits-run":
            steps.limits_run(cluster, root, args.seed, args.run_id)
        else:
            dagrun.run(cluster, args.dag_id, json.loads(args.conf))
    except OpsError as e:
        print(f"ofar_ops: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
