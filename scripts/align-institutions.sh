#!/usr/bin/env bash
# Before a walk (make validate; decision 66): every institution deployed (infra/institutions.json,
# those with a transmitter in the cluster) starts from a fresh transmitter, and every institution's
# proxy writes its labels to the walk's run: the first proxy's run id (a campaign sets it there),
# set on the others when theirs differs (which rolls them).
# Usage: align-institutions.sh
set -euo pipefail
suffixes=$(python3 -I -c '
import json
for i, e in enumerate(json.load(open("infra/institutions.json"))["institutions"]):
    print("" if i == 0 else "-" + e["slug"])')
deployed=()
for suffix in $suffixes; do
  kubectl -n ofb get deployment "transmitter$suffix" >/dev/null 2>&1 && deployed+=("$suffix")
done
# The first has no suffix: an empty word the loop above drops, so it is put back here.
kubectl -n ofb get deployment transmitter >/dev/null 2>&1 && deployed=("" "${deployed[@]}")
for suffix in "${deployed[@]}"; do kubectl -n ofb rollout restart "deployment/transmitter$suffix" >/dev/null; done
kubectl -n ofb rollout status deployment/proxy --timeout=3m >/dev/null
run_id=$(kubectl -n ofb exec deploy/proxy -- python -c \
  'import json, urllib.request; print(json.load(urllib.request.urlopen("http://localhost:8080/_proxy/run"))["run_id"])')
for suffix in "${deployed[@]}"; do
  [ -n "$suffix" ] || continue
  current=$(kubectl -n ofb get deployment "proxy$suffix" \
    -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="RUN_ID")].value}')
  if [ "$current" != "$run_id" ]; then
    kubectl -n ofb set env "deployment/proxy$suffix" RUN_ID="$run_id" >/dev/null
  fi
done
for suffix in "${deployed[@]}"; do
  kubectl -n ofb rollout status "deployment/transmitter$suffix" --timeout=3m
  kubectl -n ofb rollout status "deployment/proxy$suffix" --timeout=3m
done
echo "run $run_id: institutions ${#deployed[@]}"
