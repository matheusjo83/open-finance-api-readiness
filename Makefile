# Local platform: a kind cluster with the Spark Operator, SeaweedFS (S3) and an
# Iceberg catalog in Postgres (CloudNativePG). The same targets run in CI.
# Tools are downloaded into .bin/ at pinned versions, checked by SHA-256
# (linux-amd64 only: WSL and the GitHub runners).

SHELL := /bin/bash
comma := ,
.SHELLFLAGS := -euo pipefail -c

BIN := $(CURDIR)/.bin
export PATH := $(BIN):$(PATH)
# Every download retries transient failures (a 503 from raw.githubusercontent.com failed a CI
# run on 2026-11-24); the checksums still decide what is kept (decision 36).
CURL := curl -fsSL --retry 5 --retry-delay 3 --retry-all-errors --connect-timeout 20

CLUSTER := open-finance
# Images go to the worker only: the control plane is tainted NoSchedule, so no pod of ours runs
# there, and loading it too costs a second copy of every image (decision 34).
KIND_LOAD := kind load docker-image --name $(CLUSTER) --nodes $(CLUSTER)-worker
SPARK_IMAGE := ofar/spark:local
TRANSMITTER_IMAGE := ofar/transmitter:local
PROXY_IMAGE := ofar/defect-proxy:local
VALIDATOR_IMAGE := ofar/contract-validator:local
SECURITY_IMAGE := ofar/security-tools:local
AIRFLOW_IMAGE := ofar/airflow:local
# ofar_ops from the host, through the kubeconfig (decision 69): the steps the DAGs run too.
OPS := cd orchestration && OFAR_ROOT=$(CURDIR) uv run --locked --no-dev python -m ofar_ops

KIND_VERSION := v0.33.0
KIND_SHA256 := aee6151561422756b764a4ae28e7f44cda5af5a9eead3cc9985112b1de8d8e0d
HELM_VERSION := v4.3.2
HELM_SHA256 := d1c0278d46beab79582d7e50f5b3dc206944ba8e577cde618513fd07daa53983
KUBECTL_VERSION := v1.37.0
KUBECTL_SHA256 := 6129359f4e1f3848a5572ccb0b26cf28b8ca08cef38c95a765b2f64a2c961a2f
UV_VERSION := 0.13.6
UV_SHA256 := f29c3e94ffabd7e6f3ba521dba169a9b7ec12100bf3257087f0f24f6123f3645

CNPG_CHART_VERSION := 0.29.1
CNPG_CHART_SHA256 := b53d3991fe84bcf38767e7702cae78666265427a127a26fff168ab4207d2b1df
SEAWEEDFS_CHART_VERSION := 4.54.0
SEAWEEDFS_CHART_SHA256 := 83d6e56164284c26be7fc5a8cb635bd7b829c1ea78db360e14b606823290ee6c
SPARK_OPERATOR_CHART_VERSION := 2.6.0
SPARK_OPERATOR_CHART_SHA256 := 9a436e1020952fa299ca642dead1a221880dcd3ece40347a386a6f370bd55a94
# The charts as files, pinned by SHA-256 and kept between runs (CI caches the folder): helm
# fetching them at install had no retry, and GitHub's release downloads behind two of the
# repositories failed twice in a day (618 jwt:expired).
CHARTS := .cache/charts
CNPG_CHART := $(CHARTS)/cloudnative-pg-$(CNPG_CHART_VERSION).tgz
SEAWEEDFS_CHART := $(CHARTS)/seaweedfs-$(SEAWEEDFS_CHART_VERSION).tgz
SPARK_OPERATOR_CHART := $(CHARTS)/spark-operator-$(SPARK_OPERATOR_CHART_VERSION).tgz
# Apache Airflow's chart and the constraints of Airflow 3.4.0 for Python 3.12 (the providers of
# orchestration/Dockerfile), the latter by the commit of the tag constraints-3.4.0 (decision 69).
AIRFLOW_CHART_VERSION := 1.22.0
AIRFLOW_CHART_SHA256 := 1f7d1dfe3d58e2c54899950aba907a43625a18c8b6fb3c54760c21592129a5b6
AIRFLOW_CHART := $(CHARTS)/airflow-$(AIRFLOW_CHART_VERSION).tgz
AIRFLOW_CONSTRAINTS_URL := https://raw.githubusercontent.com/apache/airflow/65a8f021e9a2e07784f4589f0c8919b6bc69a6b4/constraints-3.12.txt
AIRFLOW_CONSTRAINTS_SHA256 := 3cecb4fe4a11d69bd772aef18434825bbed9b344703302ca0a55d50e30a33eda
AIRFLOW_CONSTRAINTS := .cache/airflow/constraints.txt

# Official Open Finance Brasil specifications, pinned by commit and SHA-256. Downloaded, not
# vendored: the upstream repository declares no license.
SPECS_COMMIT := 9116cf09c1c371782a46280eebda4a2b59244675
SPECS_URL := https://raw.githubusercontent.com/OpenBanking-Brasil/openapi/$(SPECS_COMMIT)/swagger-apis
CONSENTS_VERSION := 3.3.1
CONSENTS_SHA256 := 11aefe3b7a87e4ad8c0dcaf32b118a9b7f2b873bbbf171786ada6605809aa223
ACCOUNTS_VERSION := 2.4.2
ACCOUNTS_SHA256 := 0b5b92e11a932019497f285e49ecef57bc8c3a61664a172fabe9b2324e9d8e1f
# Payments (Pix) 5.0.0 is not in that repository, which stops at 4.0.0: it comes from the
# all-services-repo, the source of the portal's own download (same bytes, decision 54).
PAYMENTS_COMMIT := a703a91dd848ae3018655c2c54c793d77e833109
PAYMENTS_VERSION := 5.0.0
PAYMENTS_URL := https://raw.githubusercontent.com/OpenBanking-Brasil/all-services-repo/$(PAYMENTS_COMMIT)/api_payment_initiation_-_open_finance_brasil/$(PAYMENTS_VERSION).yaml
PAYMENTS_SHA256 := 1ee893b757443bbc704ccd8ecee3bbff053bf6933c736c2bf14e25abfd2f9622
SPECS := specs/upstream/consents-$(CONSENTS_VERSION).yml specs/upstream/accounts-$(ACCOUNTS_VERSION).yml \
  specs/upstream/payments-$(PAYMENTS_VERSION).yml

# The PCM's API (Plataforma de Coleta de Métricas), the file the portal links as Telemetria v3.9.3.
# Its info.version is always 1.0.0, so the commit names it. Not linted: not one of the APIs under test.
PCM_COMMIT := de7fb6a9339cc432e3c5290a60d15ec0379d7722
PCM_URL := https://raw.githubusercontent.com/OpenBanking-Brasil/pcm-specs/$(PCM_COMMIT)/PCM-current.openapi.yaml
PCM_SHA256 := ecaab5db5e5e132493cb66158c599ad0c6b9de73e066c21afc8954c6492701f3
PCM_SPEC := specs/upstream/pcm.yml

# The OpenID conformance suite's runner (release-v5.3.5, MIT): scripts/run-test-plan.py and the
# two modules it imports, by commit and SHA-256. Through GitLab's API: its raw URLs refuse curl.
OIDF_COMMIT := 246b2c14b8562012b02d0ac462d667fe49e1a937
OIDF_API := https://gitlab.com/api/v4/projects/openid%2Fconformance-suite/repository/files/scripts%2F
OIDF_DIR := .cache/oidf/$(OIDF_COMMIT)
OIDF_SCRIPTS := $(OIDF_DIR)/run-test-plan.py $(OIDF_DIR)/conformance.py $(OIDF_DIR)/test_plan_parser.py
OIDF_RUN_TEST_PLAN_SHA256 := 30bffed4f9796701eeb0d78a853010a9fdc16aad7e10a054a14f12bf19b4ef25
OIDF_CONFORMANCE_SHA256 := 660214cc6ca9b3c09297f61908a575db7b1552e8f44eecd5740d1c27fa2cfca8
OIDF_TEST_PLAN_PARSER_SHA256 := 2b00870b2dc46f1d44d047c715c0ef6978f24ece97a4a9d3b48ceeea8d01830f
# The PKI, the realm and the plan configuration (make security-render; never committed).
SECURITY_DIR := .cache/security

SPECTRAL_IMAGE := stoplight/spectral:6.17.0@sha256:c8ffae6ee561b70e80402f1ea669e8b37c74fee48a3dbe2147b71359ed987239
SPECTRAL := docker run --rm -v $(CURDIR)/specs:/specs:ro -w /specs $(SPECTRAL_IMAGE)

HELM_INSTALL := helm upgrade --install --wait --timeout 5m
# The Docker Hub images the cluster runs (infra/kind/images.mk), loaded into the node from
# .cache/images (scripts/load-image.sh, decision 64).
include infra/kind/images.mk
IMAGES_CACHE := .cache/images
load_image = scripts/load-image.sh $(CLUSTER) $(1) $(2) $(IMAGES_CACHE)

.PHONY: tools charts specs jars lint-specs check-requirements transmitter-test proxy-test validator-test revocation cluster platform image \
  transmitter-image transmitter-deploy transmitter-smoke proxy-image proxy-deploy proxy-smoke \
  institutions-apply institutions-deploy institutions-smoke institutions-campaign \
  security-test orchestration-test airflow-image airflow-deploy airflow-ui pipeline security-image security-render auth-deploy security-deploy conformance probes variants security-gaps security-reports \
  validator-image validate validator-smoke telemetry-smoke jobs-test business-rules report report-smoke history operational operational-smoke operational-campaign limits limits-smoke limits-job limits-report limits-campaign campaign focused-campaign payments-campaign status-campaign benchmark reports \
  up smoke diagnose down

tools: $(BIN)/kind $(BIN)/helm $(BIN)/kubectl

$(BIN)/kind:
	mkdir -p $(BIN)
	$(CURL) -o $@.tmp https://github.com/kubernetes-sigs/kind/releases/download/$(KIND_VERSION)/kind-linux-amd64
	echo "$(KIND_SHA256)  $@.tmp" | sha256sum -c --quiet
	chmod +x $@.tmp && mv $@.tmp $@

$(BIN)/helm:
	mkdir -p $(BIN)
	$(CURL) -o $(BIN)/helm.tgz https://get.helm.sh/helm-$(HELM_VERSION)-linux-amd64.tar.gz
	echo "$(HELM_SHA256)  $(BIN)/helm.tgz" | sha256sum -c --quiet
	tar -xzf $(BIN)/helm.tgz -C $(BIN) --strip-components=1 linux-amd64/helm
	rm $(BIN)/helm.tgz

# uv runs the Python services' tests (it also fetches the pinned Python 3.13).
$(BIN)/uv:
	mkdir -p $(BIN)
	$(CURL) -o $(BIN)/uv.tgz https://github.com/astral-sh/uv/releases/download/$(UV_VERSION)/uv-x86_64-unknown-linux-gnu.tar.gz
	echo "$(UV_SHA256)  $(BIN)/uv.tgz" | sha256sum -c --quiet
	tar -xzf $(BIN)/uv.tgz -C $(BIN) --strip-components=1 uv-x86_64-unknown-linux-gnu/uv
	rm $(BIN)/uv.tgz

$(BIN)/kubectl:
	mkdir -p $(BIN)
	$(CURL) -o $@.tmp https://dl.k8s.io/release/$(KUBECTL_VERSION)/bin/linux/amd64/kubectl
	echo "$(KUBECTL_SHA256)  $@.tmp" | sha256sum -c --quiet
	chmod +x $@.tmp && mv $@.tmp $@

# Re-downloaded when the Makefile changes, so a new commit or checksum is always applied.
# A chart: helm pull <name> from <repo> at <version>, five attempts, then its SHA-256.
define fetch_chart
mkdir -p $(@D)/tmp
for i in 1 2 3 4 5; do \
  helm pull $(1) --repo $(2) --version $(3) -d $(@D)/tmp && break; \
  [ $$i -lt 5 ] || exit 1; echo "helm pull $(1) failed ($$i/5), retrying in 5s"; sleep 5; \
done
echo "$(4)  $(@D)/tmp/$(@F)" | sha256sum -c --quiet
mv $(@D)/tmp/$(@F) $@
endef

$(CNPG_CHART): | $(BIN)/helm
	$(call fetch_chart,cloudnative-pg,https://cloudnative-pg.github.io/charts,$(CNPG_CHART_VERSION),$(CNPG_CHART_SHA256))

$(SEAWEEDFS_CHART): | $(BIN)/helm
	$(call fetch_chart,seaweedfs,https://seaweedfs.github.io/seaweedfs/helm,$(SEAWEEDFS_CHART_VERSION),$(SEAWEEDFS_CHART_SHA256))

$(SPARK_OPERATOR_CHART): | $(BIN)/helm
	$(call fetch_chart,spark-operator,https://kubeflow.github.io/spark-operator,$(SPARK_OPERATOR_CHART_VERSION),$(SPARK_OPERATOR_CHART_SHA256))

$(AIRFLOW_CHART): | $(BIN)/helm
	$(call fetch_chart,airflow,https://airflow.apache.org,$(AIRFLOW_CHART_VERSION),$(AIRFLOW_CHART_SHA256))

charts: $(CNPG_CHART) $(SEAWEEDFS_CHART) $(SPARK_OPERATOR_CHART) $(AIRFLOW_CHART)

define fetch_spec
mkdir -p $(@D)
$(CURL) -o $@.tmp $(1)
echo "$(2)  $@.tmp" | sha256sum -c --quiet
mv $@.tmp $@
endef

specs: $(SPECS) $(PCM_SPEC)

specs/upstream/consents-$(CONSENTS_VERSION).yml: Makefile
	$(call fetch_spec,$(SPECS_URL)/consents/$(CONSENTS_VERSION).yml,$(CONSENTS_SHA256))

specs/upstream/accounts-$(ACCOUNTS_VERSION).yml: Makefile
	$(call fetch_spec,$(SPECS_URL)/accounts/$(ACCOUNTS_VERSION).yml,$(ACCOUNTS_SHA256))

specs/upstream/payments-$(PAYMENTS_VERSION).yml: Makefile
	$(call fetch_spec,$(PAYMENTS_URL),$(PAYMENTS_SHA256))

$(PCM_SPEC): Makefile
	$(call fetch_spec,$(PCM_URL),$(PCM_SHA256))

$(AIRFLOW_CONSTRAINTS): Makefile
	$(call fetch_spec,$(AIRFLOW_CONSTRAINTS_URL),$(AIRFLOW_CONSTRAINTS_SHA256))

# Lints the pinned specs (fails on errors, prints warnings), then checks that every ofb-* rule
# fires on a fixture built to break it.
lint-specs: specs
	$(SPECTRAL) lint --ruleset ruleset.yaml --fail-severity error $(SPECS:specs/%=%)
	$(SPECTRAL) lint --ruleset ruleset.yaml --format json --quiet fixtures/defective.yml > specs/upstream/defective.json || true
	python3 -I scripts/check-ruleset.py specs/ruleset.yaml specs/upstream/defective.json

$(OIDF_DIR)/run-test-plan.py: Makefile
	$(call fetch_spec,$(OIDF_API)run-test-plan.py/raw?ref=$(OIDF_COMMIT),$(OIDF_RUN_TEST_PLAN_SHA256))

$(OIDF_DIR)/conformance.py: Makefile
	$(call fetch_spec,$(OIDF_API)conformance.py/raw?ref=$(OIDF_COMMIT),$(OIDF_CONFORMANCE_SHA256))

$(OIDF_DIR)/test_plan_parser.py: Makefile
	$(call fetch_spec,$(OIDF_API)test_plan_parser.py/raw?ref=$(OIDF_COMMIT),$(OIDF_TEST_PLAN_PARSER_SHA256))

# The operational requirements (specs/operational) against the pinned specs and their own rules;
# every check must also notice a copy broken on purpose. Runs in the validator's environment (PyYAML).
check-requirements: $(BIN)/uv specs
	cd services/validator && uv run --locked python -I ../../scripts/check-requirements.py \
	  ../../specs/operational/requirements.json $(SPECS:%=../../%)

# Every transmitter response, happy and error paths, validated against the pinned specs.
transmitter-test: $(BIN)/uv specs
	cd services/transmitter && uv run --locked pytest

# Every defect class against the real transmitter in process: contract defects break the specs,
# business defects keep them and break a domain rule; labels, determinism, rates.
proxy-test: $(BIN)/uv specs
	cd services/proxy && uv run --locked pytest

# The validator over the proxy and the real transmitter, in process: no finding on clean
# responses, every contract defect found by its rule, business defects invisible to it.
validator-test: $(BIN)/uv specs
	cd services/validator && uv run --locked pytest

# The security tools: the PKI, the realm against FAPI-BR v2.2.0, the suite's plan configuration.
security-test: $(BIN)/uv specs
	cd services/security && uv run --locked pytest

# The DAGs (they load, their order, the Spark jobs' arguments and pool) and ofar_ops without a
# cluster (decision 69).
orchestration-test: $(BIN)/uv
	cd orchestration && uv run --locked pytest

cluster: tools
	kind get clusters | grep -qx $(CLUSTER) || kind create cluster --config infra/kind/cluster.yaml
	kubectl config use-context kind-$(CLUSTER)
	# kind returns before the nodes are Ready; pods scheduled earlier start late.
	kubectl wait node --all --for=condition=Ready --timeout=3m
	kubectl apply -f infra/k8s/namespaces.yaml

platform: cluster charts
	kubectl apply -f infra/k8s/dev-credentials.yaml -f infra/k8s/lakehouse-config.yaml
	$(HELM_INSTALL) cnpg $(CNPG_CHART) -n cnpg-system --create-namespace -f infra/helm/cloudnative-pg.yaml
	# helm --wait returns when the operator pod is Ready, which can be before the API server
	# reaches its admission webhook; retry until the webhook accepts the Cluster.
	for i in $$(seq 1 12); do \
	  kubectl apply -f infra/k8s/catalog-db.yaml && break; \
	  [ $$i -lt 12 ] || exit 1; echo "CNPG webhook not reachable yet ($$i/12), retrying in 5s"; sleep 5; \
	done
	$(call load_image,$(SEAWEEDFS_IMAGE),$(SEAWEEDFS_DIGEST))
	$(HELM_INSTALL) seaweedfs $(SEAWEEDFS_CHART) -n storage -f infra/helm/seaweedfs.yaml
	$(HELM_INSTALL) spark-operator $(SPARK_OPERATOR_CHART) -n spark-operator --create-namespace \
	  -f infra/helm/spark-operator.yaml
	kubectl -n storage wait cluster.postgresql.cnpg.io/iceberg-catalog --for=condition=Ready --timeout=5m

# The Spark image's jars, checked against images/spark/jars.sha256 (kept when already right).
jars:
	scripts/fetch-jars.sh images/spark/jars.sha256 .cache/jars

image: cluster jars
	docker build -f images/spark/Dockerfile -t $(SPARK_IMAGE) .
	$(KIND_LOAD) $(SPARK_IMAGE)

transmitter-image: cluster
	docker build -t $(TRANSMITTER_IMAGE) services/transmitter
	$(KIND_LOAD) $(TRANSMITTER_IMAGE)

# Applies a manifest with a hash of the image's build inputs in its ofar/image-id annotation, so
# the pod is replaced only when they change. (Docker's image id is not used: with the containerd
# image store it changes on every build, even a fully cached one.)
image_id = $$(cd $(1) && find Dockerfile pyproject.toml uv.lock .python-version src -type f \
  ! -path '*/__pycache__/*' | LC_ALL=C sort | xargs sha256sum | sha256sum | cut -c1-12)
define apply_with_image_id
sed "s|ofar/image-id: .*|ofar/image-id: \"$(call image_id,$(1))\"|" $(2) | kubectl apply -f -
endef

transmitter-deploy: transmitter-image
	$(call apply_with_image_id,services/transmitter,infra/k8s/transmitter.yaml)
	kubectl -n ofb rollout status deployment/transmitter --timeout=3m

security-image: cluster $(OIDF_SCRIPTS)
	docker build --build-context oidf=$(OIDF_DIR) -t $(SECURITY_IMAGE) services/security
	$(KIND_LOAD) $(SECURITY_IMAGE)

# The PKI (made once and kept in .cache/security/pki; delete that folder for new keys), the realm
# and the conformance suite's plan configuration.
# VARIANT: one defect of the security layer (services/security/src/security_tools/variants.py);
# empty, the clean realm and transmitter.
VARIANT ?=
security-render: $(BIN)/uv specs
	cd services/security && uv run --locked python -m security_tools render $(CURDIR)/$(SECURITY_DIR) \
	  $(if $(VARIANT),--variant $(VARIANT))

# Keycloak and the transmitter's mTLS gateway (infra/k8s/auth.yaml), the transmitter's credentials
# as resource server (Secret transmitter-security) and the walk's as receiver (Secret
# walker-security), both in ofb: what the contract validator's walk needs. The pods roll only
# when the realm, the provider jar, the certificates or the gateway's configuration change; the
# transmitter only when its credentials do.
define security_object
kubectl -n security create $(1) --dry-run=client -o yaml | kubectl apply -f -
endef
define config_id
$$(cat $(SECURITY_DIR)/realm*.json $(SECURITY_DIR)/ofar-scripts.jar $(SECURITY_DIR)/keycloak-admin-password \
  $(SECURITY_DIR)/pki/*.pem infra/security/*.conf | sha256sum | cut -c1-12)
endef
auth-deploy: cluster security-render transmitter-deploy
	$(call security_object,secret generic keycloak-tls --from-file=tls.crt=$(SECURITY_DIR)/pki/keycloak.pem \
	  --from-file=tls.key=$(SECURITY_DIR)/pki/keycloak.key --from-file=ca.pem=$(SECURITY_DIR)/pki/ca.pem)
	$(call security_object,secret generic gateway-tls --from-file=tls.crt=$(SECURITY_DIR)/pki/gateway.pem \
	  --from-file=tls.key=$(SECURITY_DIR)/pki/gateway.key --from-file=ca.pem=$(SECURITY_DIR)/pki/ca.pem)
	@# Every institution's realm (decision 65): ofb, and ofb-<slug> from realm-<slug>.json.
	$(call security_object,secret generic keycloak-realm --from-file=ofb-realm.json=$(SECURITY_DIR)/realm.json \
	  $(foreach f,$(wildcard $(SECURITY_DIR)/realm-*.json),--from-file=$(patsubst realm-%.json,ofb-%-realm.json,$(notdir $(f)))=$(f)))
	$(call security_object,secret generic keycloak-providers --from-file=ofar-scripts.jar=$(SECURITY_DIR)/ofar-scripts.jar)
	$(call security_object,secret generic keycloak-admin --from-file=password=$(SECURITY_DIR)/keycloak-admin-password)
	$(call security_object,configmap gateway-nginx --from-file=nginx.conf=infra/security/gateway.conf)
	$(call security_object,secret generic probe-security --from-file=ca.pem=$(SECURITY_DIR)/pki/ca.pem \
	  --from-file=probe.pem=$(SECURITY_DIR)/pki/probe.pem --from-file=probe.key=$(SECURITY_DIR)/pki/probe.key \
	  --from-file=probe.jwks.json=$(SECURITY_DIR)/pki/probe.jwks.json)
	kubectl -n ofb create secret generic transmitter-security --dry-run=client -o yaml \
	  --from-file=ca.pem=$(SECURITY_DIR)/pki/ca.pem --from-file=transmitter.pem=$(SECURITY_DIR)/pki/transmitter.pem \
	  --from-file=transmitter.key=$(SECURITY_DIR)/pki/transmitter.key \
	  --from-file=transmitter.jwks.json=$(SECURITY_DIR)/pki/transmitter.jwks.json \
	  --from-file=transmitter-signing.jwks.json=$(SECURITY_DIR)/pki/transmitter-signing.jwks.json \
	  --from-file=directory.json=$(SECURITY_DIR)/pki/directory.json | kubectl apply -f -
	kubectl -n ofb create secret generic walker-security --dry-run=client -o yaml \
	  --from-file=ca.pem=$(SECURITY_DIR)/pki/ca.pem --from-file=walker.pem=$(SECURITY_DIR)/pki/walker.pem \
	  --from-file=directory.json=$(SECURITY_DIR)/pki/directory.json \
	  --from-file=walker.key=$(SECURITY_DIR)/pki/walker.key --from-file=walker.jwks.json=$(SECURITY_DIR)/pki/walker.jwks.json \
	  --from-file=keycloak-admin-password=$(SECURITY_DIR)/keycloak-admin-password \
	  --from-file=walker-user-password=$(SECURITY_DIR)/walker-user-password | kubectl apply -f -
	kubectl -n ofb set env deployment/transmitter TRANSMITTER_DEFECTS="$$(cat $(SECURITY_DIR)/transmitter-defects)"
	kubectl -n ofb patch deployment transmitter -p "{\"spec\":{\"template\":{\"metadata\":{\"annotations\":\
	{\"ofar/security-id\":\"$$(cat $(SECURITY_DIR)/pki/ca.pem $(SECURITY_DIR)/pki/transmitter* $(SECURITY_DIR)/pki/directory.json | sha256sum | cut -c1-12)\"}}}}}"
	@# The defect proxy signs its payment classes' messages with the transmitter's key (only that
	@# file): it rolls when the key changes, if it is deployed (make proxy-deploy).
	kubectl -n ofb create secret generic proxy-security --dry-run=client -o yaml \
	  --from-file=transmitter-signing.jwks.json=$(SECURITY_DIR)/pki/transmitter-signing.jwks.json | kubectl apply -f -
	if kubectl -n ofb get deployment proxy >/dev/null 2>&1; then \
	  kubectl -n ofb patch deployment proxy -p "{\"spec\":{\"template\":{\"metadata\":{\"annotations\":\
	{\"ofar/security-id\":\"$$(sha256sum < $(SECURITY_DIR)/pki/transmitter-signing.jwks.json | cut -c1-12)\"}}}}}" && \
	  kubectl -n ofb rollout status deployment/proxy --timeout=3m; fi
	sed "s|ofar/config-id: .*|ofar/config-id: \"$(config_id)\"|" infra/k8s/auth.yaml | kubectl apply -f -
	kubectl -n security delete deployment/rs-stub service/rs-stub configmap/rs-stub-nginx secret/rs-stub-tls \
	  --ignore-not-found
	kubectl -n ofb rollout status deployment/transmitter --timeout=3m
	for d in keycloak gateway; do kubectl -n security rollout status deployment/$$d --timeout=6m; done

# The above and the OpenID conformance suite (infra/k8s/security.yaml).
security-deploy: auth-deploy
	$(call security_object,secret generic conformance-tls --from-file=tls.crt=$(SECURITY_DIR)/pki/conformance.pem \
	  --from-file=tls.key=$(SECURITY_DIR)/pki/conformance.key --from-file=ca.pem=$(SECURITY_DIR)/pki/ca.pem)
	$(call security_object,secret generic conformance-plan --from-file=plan.json=$(SECURITY_DIR)/plan.json \
	  --from-file=plan-payments.json=$(SECURITY_DIR)/plan-payments.json)
	$(call security_object,configmap conformance-nginx --from-file=nginx.conf=infra/security/conformance-nginx.conf)
	$(call load_image,$(MONGO_IMAGE),$(MONGO_DIGEST))
	sed "s|ofar/config-id: .*|ofar/config-id: \"$(config_id)\"|" infra/k8s/security.yaml | kubectl apply -f -
	for d in conformance conformance-mongo; do kubectl -n security rollout status deployment/$$d --timeout=6m; done

# One run of the conformance suite's Brazil plan against Keycloak (infra/k8s/conformance-run.yaml).
# FLAVOUR: accounts (the Accounts API as the resource) or payments (signed payment consents and
# Pix payments; suite.py).
FLAVOUR ?= accounts
conformance: security-image
	kubectl -n security delete job conformance-run --ignore-not-found --wait
	sed -e "s|\"PLAN_NAME\"|\"$$(cat $(SECURITY_DIR)/plan-name.txt)\"|" \
	  -e "s|/plan/PLAN_FILE|/plan/$(if $(filter payments,$(FLAVOUR)),plan-payments.json,plan.json)|" \
	  -e "s|\"PLAN_FLAVOUR\"|\"$(FLAVOUR)\"|" \
	  -e "s|\"DEPLOYED_VARIANT\"|\"$$(cat $(SECURITY_DIR)/variant)\"|" infra/k8s/conformance-run.yaml | kubectl apply -f -
	scripts/wait-job.sh security conformance-run 7200

# Our own detectors against what make auth-deploy deployed (infra/k8s/probes-run.yaml).
# PROBE_SET: all, or fapi (the four of FAPI-BR's gaps).
PROBE_SET ?= all
probes: security-image
	kubectl -n security delete job probes-run --ignore-not-found --wait
	sed -e "s|\"DEPLOYED_VARIANT\"|\"$$(cat $(SECURITY_DIR)/variant)\"|" \
	  -e "s|\"PROBE_SET_VALUE\"|\"$(PROBE_SET)\"|" infra/k8s/probes-run.yaml | kubectl apply -f -
	scripts/wait-job.sh security probes-run 600

# Every variant of the security layer, one plan run and one probes run each, then the clean
# baseline again: the runs' lines and the detection report, gated, in reports/variants/
# (VARIANTS: a subset, space-separated; `baseline` and `<id>:probes` allowed). About an hour.
VARIANTS ?=
variants:
	scripts/variants.sh "$(or $(VARIANTS),$$(cd services/security && uv run --locked python -m security_tools variants))" \
	  "$(or $(REPORT_NAME),variants-$$(date -u +%Y%m%d))"

# CI's security check: FAPI-BR's four gaps with their probes alone (a minute each), then the
# clean baseline with the whole plan (its accounts flavour) and every probe, the payments' too;
# the payment gaps and the payments flavour are local (decision 58). The detection report, gated
# (reports/variants/security-ci.md).
security-gaps: security-deploy
	FLAVOURS=accounts GAP_PROBES=fapi scripts/variants.sh \
	  "$$(cd services/security && uv run --locked python -m security_tools gaps --flavour accounts) baseline" \
	  "$(or $(REPORT_NAME),security-ci)"

# Calls the transmitter through its Service from inside the cluster.
transmitter-smoke:
	kubectl -n ofb exec -i deploy/transmitter -- python - < scripts/transmitter_smoke.py

proxy-image: cluster
	docker build -t $(PROXY_IMAGE) services/proxy
	$(KIND_LOAD) $(PROXY_IMAGE)

# Both proxies: the walk's and the limits one (only the limit classes on, for k6).
# The transmitting institutions beyond the first (infra/institutions.json, decision 65): each one's
# transmitter, defect proxy and mTLS gateway, from the first's manifests with the names changed,
# and the Directory's stand-in listing those deployed (http://directory.ofb.svc). Its realm comes
# with the others' in make auth-deploy. INSTITUTIONS: ci (those CI deploys) or all (the campaign).
# institutions-apply assumes the images, Keycloak and the first institution are deployed (CI's
# order); institutions-deploy makes sure of it.
INSTITUTIONS ?= ci
institutions-apply: $(BIN)/uv specs
	cd services/security && uv run --locked python -m security_tools institutions $(CURDIR)/$(SECURITY_DIR) \
	  --which $(INSTITUTIONS) --transmitter-image-id "$(call image_id,services/transmitter)" \
	  --proxy-image-id "$(call image_id,services/proxy)"
	kubectl apply -f $(SECURITY_DIR)/k8s/
	kubectl -n ofb rollout status deployment/directory --timeout=3m
	for f in $(SECURITY_DIR)/k8s/institution-*.yaml; do \
	  [ -e "$$f" ] || continue; slug=$$(basename $$f .yaml); slug=$${slug#institution-}; \
	  for d in transmitter proxy; do kubectl -n ofb rollout status deployment/$$d-$$slug --timeout=3m || exit 1; done; \
	  kubectl -n security rollout status deployment/gateway-$$slug --timeout=3m || exit 1; \
	done

institutions-deploy: auth-deploy proxy-deploy
	$(MAKE) --no-print-directory institutions-apply

# Every institution through the Directory: its organisation and keystore, its realm's discovery
# document, and its gateway answering through its proxy (scripts/institutions_smoke.py).
institutions-smoke:
	kubectl -n ofb exec -i deploy/proxy -- python - < scripts/institutions_smoke.py

proxy-deploy: proxy-image
	$(call apply_with_image_id,services/proxy,infra/k8s/proxy.yaml)
	$(call apply_with_image_id,services/proxy,infra/k8s/proxy-limits.yaml)
	kubectl -n ofb rollout status deployment/proxy --timeout=3m
	kubectl -n ofb rollout status deployment/proxy-limits --timeout=3m

# Walks the seeded resources through the proxy and reads the labels back from SeaweedFS.
proxy-smoke:
	kubectl -n ofb exec -i deploy/proxy -- python - < scripts/proxy_smoke.py

# The business rules and the detection report over validation runs exported in process
# (transmitter, proxy, validator), with a local Spark (Python 3.10 and Java 17, as in the image).
jobs-test: $(BIN)/uv specs
	rm -rf jobs/tests/.runs
	cd services/validator && uv run --locked python -W ignore -m tests.export_runs ../../jobs/tests/.runs
	@# One process: every run built by one build() (jobs/tests/conftest.py).
	cd jobs && uv run --locked pytest

# The pinned specs go in as a named build context (they are outside services/validator).
validator-image: cluster specs
	docker build --build-context specs=specs/upstream -t $(VALIDATOR_IMAGE) services/validator
	$(KIND_LOAD) $(VALIDATOR_IMAGE)

# One validation run through the gateway and the proxy, as a Job: results and exchanges in
# SeaweedFS. The walk is the same receiver (its certificate) in every run, so the transmitter
# starts afresh first: its monthly limits count per receiver (decision 50). Needs auth-deploy.
validate: validator-image $(BIN)/uv
	@# Fresh transmitters, every institution's proxy on the walk's run (decision 66), then the Job.
	$(OPS) validate

# The revocation scenario (backlog item 25, decision 73, docs/revocation.md): through the first
# institution's gateway and proxy, how long each Accounts endpoint takes to refuse a consent once
# its revocation (DELETE 204) is in hand; fails unless every endpoint blocks within the deadline
# and stays blocked. Needs auth-deploy. REVOCATION_LAG sets the proxy's timed class
# revocation-lag (seconds, or {"lag": s, "reopen_at": s, "reopen_for": s}: a demonstration of a
# fail); REVOCATION_DEADLINE, _INTERVAL, _TIMEOUT, _WINDOW, _MAX_GAP the scenario's parameters
# (seconds; defaults 5, 0.25, 2, 5, 1 in infra/k8s/revocation.yaml).
REVOCATION_VARS = DEADLINE INTERVAL TIMEOUT WINDOW MAX_GAP
revocation: validator-image $(BIN)/uv
	$(OPS) revocation --lag '$(REVOCATION_LAG)' \
	  $(foreach v,$(REVOCATION_VARS),$(if $(REVOCATION_$(v)),REVOCATION_$(v)=$(REVOCATION_$(v))))

# Joins the last run's results with the proxy's labels: the contract layer must be exact.
validator-smoke:
	kubectl -n ofb exec -i deploy/proxy -- python - < scripts/validator_smoke.py

# Pairs the last run's PCM reports of both sides: each exchange reported once per side, consistent.
telemetry-smoke:
	kubectl -n ofb exec -i deploy/proxy -- python - < scripts/telemetry_smoke.py

# The business-rules job over one run (RUN_ID, default the proxy's current run), as a
# SparkApplication: bronze, silver and gold Iceberg tables in lake.ofb.
PROXY_RUN_ID = kubectl -n ofb exec deploy/proxy -- python -c \
  "import json, urllib.request; print(json.load(urllib.request.urlopen('http://localhost:8080/_proxy/run'))['run_id'])"

# $(call spark_app,<name>,<manifest>,<sed expressions>): replaces the SparkApplication and waits.
define spark_app
kubectl -n spark delete sparkapplication $(1) --ignore-not-found --wait
sed $(3) $(2) | kubectl apply -f -
scripts/wait-sparkapp.sh spark $(1) 600
endef

business-rules:
	@run_id="$${RUN_ID:-$$($(PROXY_RUN_ID))}"; echo "run $$run_id"; \
	$(MAKE) --no-print-directory _business RUN_ID="$$run_id"

_business:
	$(call spark_app,business-rules,jobs/business/sparkapp.yaml,-e 's|"RUN_ID"|"$(RUN_ID)"|')

# The detection report over RUNS (comma-separated, default the proxy's current run), named
# REPORT_NAME (default: the first run): lake.ofb.detection_* and s3a://lakehouse/reports/<name>/report.md.
report:
	@runs="$${RUNS:-$$($(PROXY_RUN_ID))}"; echo "runs $$runs"; \
	$(MAKE) --no-print-directory _report RUNS="$$runs" REPORT_NAME="$(REPORT_NAME)" REPORT_ARGS="$(REPORT_ARGS)"

# The same, failing when an invariant breaks (precision 1, conditional recall 1).
report-smoke:
	$(MAKE) --no-print-directory report REPORT_ARGS='"--gate", '

_report:
	$(call spark_app,detection-report,jobs/report/sparkapp.yaml,-e 's|"RUNS"|"$(RUNS)"$(if $(REPORT_NAME),$(comma) "--name"$(comma) "$(REPORT_NAME)")|' -e 's|arguments: \[|arguments: [$(REPORT_ARGS)|')

# A seeded 90-day history of PCM reports of both sides, with operational defects built in, and its
# labels (docs/history.md): s3a://lakehouse/pcm/{client,server}/ and pcm-labels/ under
# run=history-s<seed>-90d-<minutes>x<per minute>. CI uses the defaults; a campaign, every minute.
HISTORY_SEED ?= 1
HISTORY_MINUTES ?= 30
HISTORY_PER_MINUTE ?= 3
history:
	$(call spark_app,history,jobs/history/sparkapp.yaml,-e 's|"SEED"|"$(HISTORY_SEED)"|' -e 's|"MINUTES"|"$(HISTORY_MINUTES)"|' -e 's|"PER_MINUTE"|"$(HISTORY_PER_MINUTE)"|')

# The operational metrics of one run's PCM reports (RUN_ID, default the proxy's current run) into
# lake.ofb.operational_* (docs/operational-job.md); OPERATIONAL_ARGS adds arguments.
operational:
	@run_id="$${RUN_ID:-$$($(PROXY_RUN_ID))}"; echo "run $$run_id"; \
	$(MAKE) --no-print-directory _operational RUN_ID="$$run_id" OPERATIONAL_ARGS='$(OPERATIONAL_ARGS)'

# The same over the history of `make history`, failing on any difference with its labels, with its
# detection report gated (docs/operational-report.md).
operational-smoke:
	$(MAKE) --no-print-directory _operational RUN_ID="history-s$(HISTORY_SEED)-90d-$(HISTORY_MINUTES)x$(HISTORY_PER_MINUTE)" \
	  OPERATIONAL_ARGS='"--check", "--report", "history-s$(HISTORY_SEED)", "--gate", '

# An operational campaign (decision 70): the operational_campaign DAG, a history per seed 1..SEEDS
# at the CI volume, each checked and gated, and one detection report over all of them, gated,
# named OPERATIONAL_REPORT, printed from the driver's log.
OPERATIONAL_REPORT ?= operational-$$(date -u +%Y%m%d)
operational-campaign: $(BIN)/uv
	$(OPS) dag-run operational_campaign --timeout $(CAMPAIGN_TIMEOUT) seeds=$(SEEDS) name="$(OPERATIONAL_REPORT)"
	kubectl -n spark logs operational-driver | sed -n '/^# Operational detection report/,/^OPERATIONAL_REPORT /p'

_operational:
	$(call spark_app,operational,jobs/operational/sparkapp.yaml,-e 's|"RUN_ID"|"$(RUN_ID)"|' -e 's|arguments: \[|arguments: [$(OPERATIONAL_ARGS)|')

# One run of the limits layer (ofar_ops limits-run): the limits proxy with LIMITS_SEED (and
# LIMITS_RUN_ID, if given), a fresh
# transmitter, the k6 Job through the proxy and the upload of its client log.
LIMITS_SEED ?= 42
limits: validator-image $(BIN)/uv
	$(call load_image,$(K6_IMAGE),$(K6_DIGEST))
	$(OPS) limits-run "$(LIMITS_SEED)" $(LIMITS_RUN_ID)

# Checks the last limits run: a label per request, the bursts in one minute, the clean cases at
# the minimums exactly (scripts/limits_smoke.py).
limits-smoke:
	kubectl -n ofb exec -i deploy/proxy-limits -- python - < scripts/limits_smoke.py

# The limits job over one limits run (RUN_ID, default the limits proxy's current run): each
# refusal judged from the client's log into lake.ofb.limits_* (docs/limits-job.md); LIMITS_ARGS
# adds arguments.
LIMITS_RUN_ID = kubectl -n ofb exec deploy/proxy-limits -- python -c \
  "import json, urllib.request; print(json.load(urllib.request.urlopen('http://localhost:8080/_proxy/run'))['run_id'])"
limits-job:
	@run_id="$${RUN_ID:-$$($(LIMITS_RUN_ID))}"; echo "run $$run_id"; \
	$(MAKE) --no-print-directory _limits RUN_ID="$$run_id" LIMITS_ARGS='$(LIMITS_ARGS)'

# The same, with the run's detection report gated, named after the run.
limits-report:
	@run_id="$${RUN_ID:-$$($(LIMITS_RUN_ID))}"; echo "run $$run_id"; \
	$(MAKE) --no-print-directory _limits RUN_ID="$$run_id" LIMITS_ARGS='"--report", "'"$$run_id"'", "--gate", '

# A limits campaign (decision 70): the limits_campaign DAG, a limits run per seed 1..SEEDS, each
# checked, judged and gated, and one detection report over all of them, gated, named
# LIMITS_REPORT, printed from the driver's log.
LIMITS_REPORT ?= limits-$$(date -u +%Y%m%d)
limits-campaign: validator-image $(BIN)/uv
	$(call load_image,$(K6_IMAGE),$(K6_DIGEST))
	$(OPS) dag-run limits_campaign --timeout $(CAMPAIGN_TIMEOUT) seeds=$(SEEDS) name="$(LIMITS_REPORT)"
	kubectl -n spark logs limits-driver | sed -n '/^# Limits detection report/,/^LIMITS_REPORT /p'

_limits:
	$(call spark_app,limits,jobs/limits/sparkapp.yaml,-e 's|"RUN_ID"|"$(RUN_ID)"|' -e 's|arguments: \[|arguments: [$(LIMITS_ARGS)|')

# A campaign (decision 70): the campaign DAG, SEEDS runs (one per defect seed) with CUSTOMERS
# customers and COMPANIES companies, validated, checked and reported together as REPORT_NAME;
# CI's settings are put back at the end, even on failure. The kinds of campaign differ in their
# rates only, presets of infra/campaigns.json; RATES (JSON) replaces a preset's. make follows the
# DAG run (CAMPAIGN_TIMEOUT seconds at most) and prints the report from the driver's log.
SEEDS ?= 3
CUSTOMERS ?= 50
COMPANIES ?= 15
CAMPAIGN_TIMEOUT ?= 43200
# campaign_dag(preset,customers,companies,default name)
define campaign_dag
$(OPS) dag-run campaign --timeout $(CAMPAIGN_TIMEOUT) seeds=$(SEEDS) customers=$(2) companies=$(3) \
  preset=$(1) name="$(or $(REPORT_NAME),$(4)-$$(date -u +%Y%m%d))" $(if $(RATES),rates='$(RATES)') && \
kubectl -n spark logs detection-report-driver | sed -n '/^# Detection report/,/^REPORT /p'
endef
CAMPAIGN_IMAGES = validator-image $(BIN)/uv
campaign: $(CAMPAIGN_IMAGES)
	$(call campaign_dag,reference,$(CUSTOMERS),$(COMPANIES),campaign)

# A focused campaign: the same, with the contract classes off and the business classes boosted
# (preset focused), to measure each business rule on many cases. Reported apart from the
# reference campaign: the mix is artificial (docs/report.md, decision 37).
focused-campaign: $(CAMPAIGN_IMAGES)
	$(call campaign_dag,focused,$(CUSTOMERS),$(COMPANIES),focused)

# A payments campaign: the same, with the data APIs' classes off and the Payments API's at their
# defaults (preset payments, decision 57), to measure the payment rules on many settlements,
# repeats and cancellations. PAYMENTS_CUSTOMERS customers: each settles a Pix (two logins and
# about twenty exchanges); the catalogue is once per walk.
PAYMENTS_CUSTOMERS ?= 20
payments-campaign: $(CAMPAIGN_IMAGES)
	$(call campaign_dag,payments,$(PAYMENTS_CUSTOMERS),$(COMPANIES),payments)

# A payment status campaign: the same, with every response class off and the payment status
# classes boosted where their payments are few (preset status, decision 62): a walk has one RJCT,
# one SCHD then CANC and one SCHD left so, whatever its customers, so the rare classes grow with
# the seeds only. Reported apart, like the focused campaign: the mix is artificial.
status-campaign: $(CAMPAIGN_IMAGES)
	$(call campaign_dag,status,$(CUSTOMERS),$(COMPANIES),payment-status)

# The reference campaign of several institutions (decision 68): all three deployed and listed,
# then the campaign DAG with the CI's walk (5 customers, 3 companies per institution): a run per
# defect seed with a walk per institution, one report over all. CI's two institutions are put
# back at the end, even on failure (which institutions are deployed is make's: their manifests
# come from the PKI on the host).
institutions-campaign: $(CAMPAIGN_IMAGES)
	$(MAKE) --no-print-directory institutions-apply INSTITUTIONS=all
	@status=0; ( $(call campaign_dag,reference,5,3,institutions) ) || status=$$?; \
	  $(MAKE) --no-print-directory institutions-apply INSTITUTIONS=ci >/dev/null; exit $$status

# The scale benchmark (decision 71): the benchmark DAG, one point at a time, the Spark jobs' event
# logs on. BENCH_HISTORY: history points, minutes x requests per minute (CI's is 30x3); BENCH_WALK:
# walk points, customers (companies a third); BENCH_DEADLINE: seconds a walk may take. Then the
# time, memory and storage per point, in lake.ofb.benchmark_* and the report printed from the
# driver's log (s3a://lakehouse/reports/<name>/benchmark.md). The Spark and Airflow images are
# rebuilt first (they hold the job and the DAG). Not in CI: hours at the large points.
BENCH_HISTORY ?= ["30x3"]
BENCH_WALK ?= [5]
BENCH_DEADLINE ?= 10800
BENCH_NAME ?= benchmark-$$(date -u +%Y%m%d-%H%M)
benchmark: image validator-image airflow-deploy $(BIN)/uv
	$(OPS) dag-run benchmark --timeout $(CAMPAIGN_TIMEOUT) name="$(BENCH_NAME)" \
	  history='$(BENCH_HISTORY)' walk='$(BENCH_WALK)' walk_deadline=$(BENCH_DEADLINE)
	kubectl -n spark logs benchmark-driver | sed -n '/^# Scale benchmark/,/^BENCHMARK /p'

# Airflow in the cluster (decision 69): our image (the providers, the DAGs, ofar_ops), its
# database in the catalog's Postgres, what its tasks may do (infra/k8s/airflow.yaml), the chart,
# and the pool that runs the Spark jobs one at a time.
airflow-image: cluster $(AIRFLOW_CONSTRAINTS)
	docker build -f orchestration/Dockerfile -t $(AIRFLOW_IMAGE) .
	$(KIND_LOAD) $(AIRFLOW_IMAGE)

airflow-deploy: airflow-image charts
	kubectl apply -f infra/k8s/dev-credentials.yaml -f infra/k8s/catalog-db.yaml -f infra/k8s/airflow.yaml
	kubectl -n storage wait database.postgresql.cnpg.io/airflow --for=jsonpath='{.status.applied}'=true --timeout=2m
	@# The migration Job (no helm hook: helm --wait would wait for pods waiting on it) is created
	@# anew each time, its template being immutable; `airflow db migrate` is idempotent.
	kubectl -n airflow delete job airflow-run-airflow-migrations --ignore-not-found --wait
	$(HELM_INSTALL) airflow $(AIRFLOW_CHART) -n airflow -f infra/helm/airflow.yaml \
	  --set-string "airflowPodAnnotations.ofar/image-id=$$(docker image inspect -f '{{.Id}}' $(AIRFLOW_IMAGE))"
	kubectl -n airflow exec airflow-scheduler-0 -c scheduler -- \
	  airflow pools set spark 1 "The Spark jobs, one at a time (kind, the CI runner)" >/dev/null

# Airflow's UI at http://localhost:8081 (no login: local only), until interrupted.
airflow-ui:
	kubectl -n airflow port-forward svc/airflow-api-server 8081:8080

# CI's pipeline from the walk to the limits job as one DAG run (ci_pipeline), followed until it
# ends: a line per task, the table of durations, the failed tasks' logs (ofar_ops dag-run). The
# images its Jobs run are made first (the DAG builds none): the validator's, and k6 in the node.
pipeline: validator-image $(BIN)/uv
	$(call load_image,$(K6_IMAGE),$(K6_DIGEST))
	$(OPS) dag-run ci_pipeline

up: platform image transmitter-deploy proxy-deploy auth-deploy institutions-apply airflow-deploy

# Writes an Iceberg table to SeaweedFS through the Postgres catalog and reads it back.
smoke:
	kubectl -n spark delete sparkapplication smoke --ignore-not-found --wait
	kubectl apply -f jobs/smoke/sparkapp.yaml
	scripts/wait-sparkapp.sh spark smoke 600

# The current run's data (labels, contract results, exchanges, detection report, from the
# object store) and the logs of its jobs, in reports/: what CI uploads as the `reports` artifact.
reports:
	rm -rf reports && mkdir -p reports/logs
	kubectl -n ofb exec -i deploy/proxy -- python - < scripts/collect_reports.py | tar -xzf - -C reports
	-kubectl -n ofb logs job/contract-validator > reports/logs/contract-validator.log
	-kubectl -n ofb logs job/limits-k6 --all-containers > reports/logs/limits-k6.log
	-kubectl -n ofb logs job/revocation-scenario > reports/logs/revocation.log
	-kubectl -n spark logs business-rules-driver > reports/logs/business-rules.log
	-kubectl -n spark logs detection-report-driver > reports/logs/detection-report.log
	@# The history's and the operational job's: their report is no longer in CI's step log since
	@# the steps run in Airflow (decision 69), only in the task's log there.
	-kubectl -n spark logs history-driver > reports/logs/history.log
	-kubectl -n spark logs operational-driver > reports/logs/operational.log
	-kubectl -n spark logs limits-driver > reports/logs/limits.log
	-kubectl -n security logs job/conformance-run > reports/logs/conformance.log
	find reports -type f | LC_ALL=C sort

# The conformance and probes runs' logs alone (CI's security job, whose cluster has no lakehouse).
# Keeps reports/variants (make security-gaps writes the report there).
security-reports:
	rm -rf reports/logs && mkdir -p reports/logs
	-kubectl -n security logs job/conformance-run > reports/logs/conformance.log
	-kubectl -n security logs job/probes-run > reports/logs/probes.log
	find reports -type f | LC_ALL=C sort

diagnose:
	-kubectl get pods -A -o wide
	-kubectl -n spark get sparkapplications -o yaml
	-kubectl get events -A --sort-by=.lastTimestamp | tail -50
	-kubectl -n ofb get jobs -o wide
	-kubectl -n security get jobs -o wide
	-for ns in storage spark spark-operator cnpg-system ofb security; do \
	  for p in $$(kubectl -n $$ns get pods -o name); do \
	    echo "=== $$ns/$$p"; kubectl -n $$ns logs $$p --all-containers --tail=80; done; done

down: tools
	kind delete cluster --name $(CLUSTER)
