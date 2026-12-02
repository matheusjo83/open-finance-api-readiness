# The Docker Hub images the cluster runs, each pinned by the digest of its linux/amd64 manifest
# (a single-platform image, which kind can load) and loaded into the node from .cache/images by
# scripts/load-image.sh: no pod pulls from Docker Hub, which answered 429 to CI on 2026-12-01
# (decision 64). CI keys the cache of .cache/images on this file.
SEAWEEDFS_IMAGE := chrislusf/seaweedfs:4.54
SEAWEEDFS_DIGEST := sha256:e7d4b80af9bd49b2630a60ac6fbb7ffb620ac6a2c501f689c22a71b9f89f0203
K6_IMAGE := grafana/k6:2.3.0
K6_DIGEST := sha256:7637f6a2c358cf1decd8b1f339649da429f5e91901ecee19bfc0486c9edb5b13
MONGO_IMAGE := mongo:6.0.13
MONGO_DIGEST := sha256:01ac386c1c55e0f26ae1a516383baac2f29937eefe4b6276f8def33d4016e6bd
