#!/usr/bin/env bash
# The reference campaign of several institutions (make institutions-campaign; decision 68): every
# institution of infra/institutions.json deployed (alfa at the default rates, beta clean, gama
# with the business classes boosted) and listed in the Directory, then scripts/campaign.sh with
# the CI's walk (5 customers, 3 companies per institution): a run per defect seed, a walk per
# institution in each, one report over all. CI's two institutions are put back at the end, even
# on failure.
# Usage: institutions-campaign.sh <seeds> <name>
set -euo pipefail
seeds=$1 name=$2
restore() { make --no-print-directory institutions-apply INSTITUTIONS=ci >/dev/null; }
trap restore EXIT
make --no-print-directory institutions-apply INSTITUTIONS=all
COMPANIES=3 scripts/campaign.sh "$seeds" 5 "$name"
