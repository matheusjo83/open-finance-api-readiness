#!/usr/bin/env bash
# A detection campaign (make campaign): for each defect seed 1..SEEDS, the proxy gets that seed
# and a run id <name>-seed<k>, the transmitter CUSTOMERS customers and COMPANIES companies (the
# environment, 3 by default); the validator walks it and
# the business-rules job checks it. Then one report over all the runs, named <name>. The default
# settings (seed 218, 5 customers, 3 companies, generated run id, default rates) are restored at the end, even
# on failure. The optional rates (JSON, the proxy's DEFECT_RATES) apply to every run of the
# campaign: make focused-campaign passes them. The other institutions deployed (decision 68) get a
# defect seed of their own per run (the seed plus 1000 times their place in infra/institutions.json)
# and keep their profile's rates; make validate puts them on the run.
# Usage: campaign.sh <seeds> <customers> <name> [rates]
set -euo pipefail

seeds=$1 customers=$2 name=$3 rates=${4:-} companies=${COMPANIES:-3}
restore() {
  kubectl -n ofb set env deploy/proxy DEFECT_SEED=218 RUN_ID- DEFECT_RATES= >/dev/null
  kubectl -n ofb set env deploy/transmitter TRANSMITTER_CUSTOMERS=5 TRANSMITTER_COMPANIES=3 >/dev/null
  kubectl -n ofb rollout status deploy/transmitter --timeout=3m >/dev/null
  kubectl -n ofb rollout status deploy/proxy --timeout=3m >/dev/null
}
trap restore EXIT

kubectl -n ofb set env deploy/transmitter TRANSMITTER_CUSTOMERS="$customers" TRANSMITTER_COMPANIES="$companies" >/dev/null
kubectl -n ofb rollout status deploy/transmitter --timeout=3m

others=$(python3 -I -c '
import json
for i, e in enumerate(json.load(open("infra/institutions.json"))["institutions"][1:], 1):
    print(str(i) + ":proxy-" + e["slug"])')
runs=()
for seed in $(seq 1 "$seeds"); do
  run_id="$name-seed$seed"
  echo "=== $run_id"
  kubectl -n ofb set env deploy/proxy DEFECT_SEED="$seed" RUN_ID="$run_id" DEFECT_RATES="$rates" >/dev/null
  kubectl -n ofb rollout status deploy/proxy --timeout=3m
  for entry in $others; do
    place=${entry%%:*} other=${entry#*:}
    kubectl -n ofb get deployment "$other" >/dev/null 2>&1 || continue
    kubectl -n ofb set env "deploy/$other" DEFECT_SEED="$((seed + 1000 * place))" >/dev/null
  done
  make --no-print-directory validate
  make --no-print-directory business-rules RUN_ID="$run_id"
  runs+=("$run_id")
done

make --no-print-directory report RUNS="$(IFS=,; echo "${runs[*]}")" REPORT_NAME="$name"
