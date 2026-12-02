#!/usr/bin/env bash
# Loads a Docker Hub image the cluster runs into the kind node, so that its pods never pull it
# (imagePullPolicy: Never; decision 64). The image is pinned by the digest of its linux/amd64
# manifest: a single-platform image, which kind can load (the multi-platform index cannot be
# saved whole from the local store). It is fetched once, with retries (Docker Hub answers 429
# to the shared runners now and then), and kept as an archive in the cache directory, which CI
# keeps between runs.
# Usage: load-image.sh <cluster> <image:tag> <sha256:digest> <cache dir>
set -euo pipefail
cluster=$1 image=$2 digest=$3 dir=$4
repository=${image%:*}
archive="$dir/$(printf '%s' "$image" | tr '/:' '__')-${digest#sha256:}.tar"
if [ ! -s "$archive" ]; then
  mkdir -p "$dir"
  for attempt in 1 2 3 4 5; do
    docker pull -q "$repository@$digest" && break
    [ "$attempt" -lt 5 ] || exit 1
    echo "pull of $repository@$digest failed ($attempt/5), retrying in $((15 * attempt))s"
    sleep $((15 * attempt))
  done
  docker tag "$repository@$digest" "$image"
  docker save "$image" -o "$archive.tmp"
  mv "$archive.tmp" "$archive"
fi
kind load image-archive "$archive" --name "$cluster" --nodes "$cluster-worker"
