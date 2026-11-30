#!/usr/bin/env bash
# The security layer's variants (make variants, make security-gaps; decisions 51 and 52): for
# each one, Keycloak and the transmitter with that defect, one run of the suite's plan per flavour
# it takes (security_tools flavours) and one of our probes, their CONFORMANCE and PROBES lines kept; then the detection report, gated
# (security_tools report). The id `baseline` is a clean run among them. An id ending in `:probes`
# runs the probes alone (the suite's gaps in CI: seconds, not the plan's minutes). Unless the
# last id is `baseline`, the clean baseline is deployed again at the end, even on failure.
# Usage: variants.sh "<id>[:probes] ..." <name>
set -euo pipefail

ids=$1 name=$2
out=reports/variants
mkdir -p "$out"
log="$out/$name.log"
: > "$log"
: > "$out/$name.modules.log"
last=${ids##* }
restore() {
  [ "$last" = baseline ] || make --no-print-directory security-deploy VARIANT= >/dev/null
}
trap restore EXIT

for entry in $ids; do
  id=${entry%:probes}
  echo "=== $entry"
  start=$(date +%s)
  variant=$id
  [ "$id" = baseline ] && variant=
  if [ "$entry" = "$id" ]; then
    make --no-print-directory security-deploy VARIANT="$variant" >/dev/null
    # The plan's flavours the variant takes (the baseline: all of them).
    # FLAVOURS (the environment) narrows them: CI's baseline takes the accounts flavour only.
    for flavour in ${FLAVOURS:-$(cd services/security && uv run --locked python -m security_tools flavours "$id")}; do
      # A variant's run exits 0 whatever it found; only a plan that did not run fails it.
      make --no-print-directory conformance FLAVOUR="$flavour" >/dev/null 2>&1 || true
      kubectl -n security logs job/conformance-run | grep -E '^(MODULE|CONFORMANCE) ' | sed "s/^/$id $flavour /" >> "$out/$name.modules.log"
      line=$(kubectl -n security logs job/conformance-run | grep '^CONFORMANCE ' || true)
      if [ -z "$line" ]; then
        echo "no CONFORMANCE line for $id ($flavour)" >&2
        exit 1
      fi
      echo "$line" >> "$log"
      echo "$line" | python3 -c 'import json,sys; r=json.loads(sys.stdin.read().split(" ",1)[1]); print(" suite (" + r.get("flavour", "accounts") + "):", len(set(r["unexpected"]) - set(r.get("noise", []))), "modules", r.get("unexpected_conditions"))'
    done
  else
    make --no-print-directory auth-deploy VARIANT="$variant" >/dev/null
  fi
  # A probe without a result fails the Job; the report says which.
  # GAP_PROBES (the environment) narrows the probes of a run of probes alone (CI: fapi).
  probe_set=all
  [ "$entry" = "$id" ] || probe_set=${GAP_PROBES:-all}
  make --no-print-directory probes PROBE_SET="$probe_set" >/dev/null 2>&1 || true
  line=$(kubectl -n security logs job/probes-run | grep '^PROBES ' || true)
  if [ -z "$line" ]; then
    echo "no PROBES line for $id" >&2
    exit 1
  fi
  echo "$line" >> "$log"
  echo "$line" | python3 -c 'import json,sys; r=json.loads(sys.stdin.read().split(" ",1)[1]); print(" probes:", " ".join(p["probe"] + "=" + p["outcome"] for p in r["probes"]))'
  echo " $(( $(date +%s) - start )) s"
done

(cd services/security && uv run --locked python -m security_tools report "$OLDPWD/$log" "$OLDPWD/$out/$name.md" --name "$name")
