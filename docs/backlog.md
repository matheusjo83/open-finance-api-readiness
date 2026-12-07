# Backlog

The goal: a reproducible pipeline that validates regulated Open Finance Brasil APIs in layers
(specification, contract, business rules, then security and operations) and measures what it
detects, against defects injected on purpose (precision and recall per defect class).

## MVP: Consents + Accounts, layers 1 to 3

- [x] **0. Platform skeleton**: kind, Spark Operator, SeaweedFS, Iceberg catalog in Postgres, `make up` / `make smoke`, CI.
- [x] **1. Specs**: the official OpenAPI files of Consents 3.3.1 and Accounts 2.4.2, pinned, linted with Spectral (`spectral:oas` plus `ofb-*` convention rules); known findings in [spec-findings.md](spec-findings.md).
- [x] **2a. Synthetic transmitter**: Consents 3.3.1 and Accounts 2.4.2 over a seeded, coherent dataset with consent state; every response validated against the pinned specs ([transmitter.md](transmitter.md)).
- [x] **2b. Defect proxy**: in front of the transmitter, 8 defect classes (4 contract, 4 business) chosen deterministically per request, every exchange labelled (ground truth) as JSONL in the object store ([defects.md](defects.md)).
- [x] **3. Contract validator**: walks the seeded resources through the proxy, checks every response against the pinned specs (openapi-core) plus an `x-fapi-interaction-id` echo rule and a strict rule for undeclared fields; results and exchanges as JSONL in the object store, keyed like the labels ([validator.md](validator.md)).
- [x] **4. Business rules job**: PySpark reads the exchanges the validator recorded (S3A), skips what the contract layer failed, applies one rule per business defect class, writes bronze, silver and gold Iceberg tables partitioned by run ([business-rules.md](business-rules.md)).
- [x] **5. Detection report**: precision per layer and per rule, strict and conditional recall per class (inconclusive apart), 95 % Wilson intervals, who-found-what matrix; Iceberg tables and Markdown; gate on the catalogue's invariants in CI; multi-seed campaigns ([report.md](report.md), [detection-report.md](detection-report.md)).

Released as [v1.0.0](https://github.com/matheusjo83/open-finance-api-readiness/releases/tag/v1.0.0).

## After the MVP

- [x] **6. Volume for the rare classes**: every customer gets the non-happy consents, the walk uses them on the accounts list and every balance, and new consents re-read the balances (`BALANCE_CONSENTS`). In the reference campaign, `consent-not-enforced` goes from 3 to 661 positives and `inconsistent-balance` from 10 to 40. The campaign also caught a pagination case that said pass without evidence (decision 31). Released as [v1.1.0](https://github.com/matheusjo83/open-finance-api-readiness/releases/tag/v1.1.0).
- [x] **7. A second source of consent state**: each consent was read once, so when that read failed the contract layer, its accounts checks were inconclusive: 81 of the 89 inconclusive business checks in v1.1.0's reference campaign. The walk now reads each consent twice before use, the second time with a renewed client-credentials token, so the second read gets a draw of its own (decision 33). Released as [v1.2.0](https://github.com/matheusjo83/open-finance-api-readiness/releases/tag/v1.2.0).
- [x] **8. Spark image step in CI**: it took 60 to 105 seconds. The jars were thought to be the cause, but measured they take about 3 seconds to download; most of the step was `kind load` of a 3.4 GB image into both nodes. The jars now get their mode from `ADD --chmod` (no second 400 MB layer, 2.6 GB image), and every image is loaded into the worker only (decision 34). A layer or jar cache was left out: it would save seconds, not tens of them.

Items 8 to 12 were released together as [v1.3.0](https://github.com/matheusjo83/open-finance-api-readiness/releases/tag/v1.3.0), with the reference and focused campaigns of 2026-11-24.

- [x] **9. Focused campaign**: the rare classes at boosted rates, the contract classes off, reported apart from the reference campaign ([focused-report.md](focused-report.md), decision 37). Each business rule now has 55 to 534 cases; conditional recall stays at 100 %. The campaign also showed the business-rules job short of memory, which got the report's overhead.
- [x] **10. Memory of the detection report**: in the reference campaign of 2026-11-23 one report executor was OOMKilled (Spark retried the task). Its pod peaked at 1051 MiB of 1433 MiB on a rerun: 1g of heap plus the default 384m overhead. The overhead is now 768m for the driver and the executor, the heap unchanged; the rerun peaked at 981 MiB of 1792 MiB, with the same report (decision 35).
- [x] **11. Consent renewal**: `POST /consents/{consentId}/extends` and `GET /consents/{consentId}/extensions` in the transmitter, the walk and the validator, two business classes (`broken-extension-history`, `extension-not-reflected`) with a rule each (decision 38). Multiple approvers and the permission-group rules need business customers and stay for later (below).
- [x] **12. Jars of the Spark image cached in CI**: Maven Central answered every jar with one wrong body on 3 of 6 CI runs on 2026-11-23 (the checksums rejected it). The jars are now fetched by `make jars` with a mirror and retries, and CI caches them (decision 36).

## Operational layer

Designed on 2026-11-25. The SLAs are measured per minute, day and 90 days and a run lasts
minutes, so the live capture and the history are separate. Items 13 to 16 and 18 make up v1.4.0
(measurement); item 17 changes the transmitter and is left for v1.5.0 (limits).

- [x] **13. Requirements**: response time, availability, limits and PCM reporting per endpoint of the pinned APIs, each number with its source and version, the disagreements between sources with the reading chosen, checked against the specs and the manual's worked examples ([operational.md](operational.md), decisions 39 and 40).
- [x] **14. Telemetry**: the validator (client) and the proxy (server) write one PCM report per exchange, paired by `x-fapi-interaction-id` and checked in the cluster (`make telemetry-smoke`); the PCM's OpenAPI file pinned by commit. Where that file and the portal disagree, the reports follow the portal ([telemetry.md](telemetry.md), decision 41).
- [x] **15. 90-day history**: a seeded PySpark generator of 90 days of reports of both sides, in the live format, with six operational classes and four edges built in and labelled per endpoint, API and day; the reports recount to the labels ([history.md](history.md), decision 42).
- [x] **16. Operational job**: PySpark pairs the reports as the PCM does and computes the P95, the daily and 90-day availability, the share of 529 and the reporting goals per day and per month into `lake.ofb.operational_*`; over a history it reproduces every label, which CI checks (`make operational-smoke`) ([operational-job.md](operational-job.md), decision 43).
- [x] **17. Limits** (v1.5.0): the transmitter applies the traffic and monthly limits at the minimums; a proxy of its own refuses too early or where no limit applies, drawn per test case; k6 drives 34 test cases through it; PySpark judges each 429 and 423 from the client's log alone (early by the 60 seconds before it, early by the counted calls of the Brasília month, any on Consents), with its detection report gated in CI and over a twenty-seed reference campaign ([limits.md](limits.md), [limits-job.md](limits-job.md), decisions 45 to 47).
- [x] **18. Report**: precision and recall of each operational verdict against the history's causes, per its own unit, with the edges, apart from the other layers; gated in CI and over a five-seed reference campaign ([operational-report.md](operational-report.md), decision 44).

Items 13 to 16 and 18 were released together as [v1.4.0](https://github.com/matheusjo83/open-finance-api-readiness/releases/tag/v1.4.0), with the operational reference campaign of 2026-11-26. Item 17 was released as [v1.5.0](https://github.com/matheusjo83/open-finance-api-readiness/releases/tag/v1.5.0), with the limits reference campaign of 2026-11-27.

### Found along the way

Small items, to take with the next release that touches them:

- **Consent ids at random**: the transmitter creates consents with `uuid4`, so the defects drawn for created consents differ from run to run (a proxy test failed 1 run in 16 on it, fixed in PR #22). Seeded ids would make whole runs reproducible, but they change every draw of the campaigns. **Kept** (decision 63): for a release that redoes the reference campaigns.
- **`make proxy-smoke` right after a rollout** sometimes times out connecting (the old pod still behind the Service). **Done in v1.5.0**: it waits for the Service to answer from the new pod and tries a failed call again (`scripts/proxy_smoke.py`).
- **Timeouts**: a call the client gives up on after 15 seconds should be reported with 408, and the proxy's upstream timeout (10 seconds) answers 500, not the manual's 504. **Done in v3.1.0** (decision 63): the walk keeps a 408 and goes on, the contract layer skips it, the proxy answers 504; a latency class can now be added.
- **Docker Hub's limit in CI** (2026-12-01, a 429 on the suite's mongo). **Done in v3.1.0** for the images the cluster runs (decision 64: loaded from a cache, never pulled). The base images of the `docker build`s (python, apache/spark, kindest/node, spectral) still come from Docker Hub through the runner's Docker; if one fails, the same cache (`docker save` of the pinned digest) or a pull-through mirror would cover them.
- **Payment status events after the first flush**: the proxy reported a payment once, at the first flush after its first event, so a cancellation after its SCHD was never sent. **Done in v3.1.0** (decision 63): later events are sent at the next flush, keeping the payment's class; a flush with `?final=false` holds back the pending payments, drawn once final or at the last flush. The walk flushes once, at its end, so no draw changed.
- **Every minute of the day**: the history at full volume (about 57 million reports). **Done in v4.2.0** (item 24, decision 72): the operational job runs it in 3,310 s with 64 shuffle partitions past 4 GiB of reports and a 1536m executor overhead ([benchmark.md](benchmark.md)).
- **The jobs' tests in CI** grew by about 100 seconds with item 20 (136 to 238 s): the four consent rules run in the `build()` of every exported run, and the nine cases of `test_our_reading_of_the_groups` each start a Spark job. The checks job is still shorter than the platform job. If it nears it, the cases can share one DataFrame and each run's `build()` can be cached for the session. **Done in v3.1.0** (decisions 59 and 60): two workers (pytest-xdist) helped locally but were slower on the CI runner (340 to 397 s); every exported run now goes through one `build()` per session, in one process: 315 to 184 s on four local cores.

## Security layer

Designed on 2026-11-27 (decision 48), for v2.0.0: it changes the base (real OAuth flows and mTLS
in the walk).

- [x] **19. FAPI-BR** ([security.md](security.md)): the transmitter's authorisation server and its detection.
  - [x] Stage 1: a PKI of our own, Keycloak 26.8.2 with a realm set for FAPI-BR v2.2.0, the OpenID conformance suite's Brazil plan headless against it with a stand-in resource server, gated on the known outcomes in CI. Clean baseline: 54 of 67 modules passed, 8 known (5 of Keycloak itself), 4 for review with evidence, none unexpected, in 158 s.
  - [x] Stage 2a: the transmitter as resource server behind an mTLS gateway (token signature, audience, `cnf.x5t#S256`, introspection, `consent:<id>`, the client's own consents, revocation), the organisation id from the certificate instead of `x-mock-client-org-id`, the consent approved by a Keycloak script mapper as the token is issued. Clean baseline: 56 of 67 passed, 6 known (all of Keycloak), 4 for review, none unexpected, in 175 s.
  - [x] Stage 2b: the walk with real flows (client_credentials, PAR, PKCE, the scripted login and grant, both id_tokens decrypted and checked) through the gateway and the defect proxy, its customers as Keycloak users, the proxy's draw keyed on the consent (and a repeat's occurrence) instead of the bearer, the origin from the certificate; Keycloak and the gateway in the platform job. The stand-ins stay for the tests in process and the limits' k6 load (decision 50). Seed 42: 332 exchanges, 35 logins, report gate ok.
  - [x] Stage 3: 11 variants, one per run, each breaking one requirement of v2.2.0: 7 of the realm (PAR or PKCE optional, an RS256 id_token, 1800-second tokens, refresh rotation, an unencrypted id_token, a 60-second request_uri in place of a reusable one, which Keycloak cannot do) and 4 of the transmitter (unbound, expired, another client's consent, no introspection), labelled; `make variants` measures what the suite detects: 7 of 11, two clean baselines, interrupted modules counted apart as noise (decision 51).
  - [x] Stage 4: four probes of our own, one per gap of the suite (a request by value without PAR, the PAR `expires_in`, an expired token, another client's consent), each with a control; the detection report per run, gated (every baseline clean, every variant detected but a masked one); `expired-token` masked by introspection. Reference campaign: 13 runs, 10 of 10 observable variants detected, the suite 7 and the probes 3, both baselines clean. CI runs the gaps with the probes and the baseline with both (decision 52).

Item 19 was released as [v2.0.0](https://github.com/matheusjo83/open-finance-api-readiness/releases/tag/v2.0.0), with the security reference campaign of 2026-11-28.

## Consent rules and business customers

Designed on 2026-11-28 (decision 53), for v2.1.0.

- [x] **20. Rest of the consent state machine** ([transmitter.md](transmitter.md#permission-groups)): the permission groups and business customers with multiple approvers.
  - [x] Stage 1: the transmitter judges the permission groups (the five 422s of the groups and of business customers, every one that applies), grants without the groups of products it does not offer (credit cards) and keeps the grouped ones; companies in the dataset (a stream of their own, the customers' draws unchanged), each with two representatives, one with a single approval and two with multiple approvers; a business consent approved by a representative, accounts pending a second approval left out of the list and answering 403 `STATUS_RESOURCE_PENDING_AUTHORISATION`, renewal by any representative and 422 `DEPENDE_MULTIPLA_ALCADA` with multiple approvers. The walk is unchanged.
  - [x] Stage 2: the walk's catalogue of creation requests (four valid, six refused by the groups) and the companies' consents (representatives as Keycloak users, a renewal by the second representative, a second approval that shares the pending accounts); five business classes in the proxy (`permission-rule-ignored`, `wrong-permission-error`, `permissions-not-trimmed`, `pending-resource-served`, `multiple-approval-ignored`), each valid against the specs, at rate 0 until stage 3; the rates checked per route. Found on the way: Keycloak's user profile dropped the users' `cpf`, so the transmitter's check of the customer never ran in the real flows; the realm declares it now ([security.md](security.md#findings)).
  - [x] Stage 3: four business rules (`consent.permission-groups` and `consent.permissions-granted`, our own judge of the groups in Spark; `accounts.listed`, an account served must be in the consent's last list; `consent.renewal-approvals`, a business renewal after a refusal pending multiple approvals), the five classes on at 0.2 and in the detection report, gated; the catalogue once per company; campaigns with `COMPANIES` (default 15).

Item 20 was released as [v2.1.0](https://github.com/matheusjo83/open-finance-api-readiness/releases/tag/v2.1.0), with the reference and focused campaigns of 2026-11-28.

## Payments

Designed on 2026-11-28 (decision 54), for v3.0.0: a major version, since it adds signed messages
to the walk as item 19 added the real flows.

- [x] **21. Payments (Pix)** ([transmitter.md](transmitter.md#payments)): a second API family,
  Payments 5.0.0, Pix immediate and single scheduled, a settlement that debits the Accounts data,
  every message signed, business customers with multiple approvers.
  - [x] Stage 1: the transmitter ([transmitter.md](transmitter.md#payments)): Payments 5.0.0 pinned
    and linted (no 429 declared: a warning of its own rule); the seven operations with signed
    messages (400 `BAD_SIGNATURE`, 403 `INVALID_CLIENT`, the jti once) and idempotency; the consent
    (5 minutes to approve, 60 to consume, the debtor account chosen at the approval, its
    rejections) and the payment (`RCVD`, `ACCP` or `RJCT`, `ACSC` with a `PIX` debit in the
    account; `SCHD` and its cancellation); `PARTIALLY_ACCEPTED` for multiple approvers; the PKI's
    signing key of the transmitter and the Directory's stand-in; the realm's `payments` scope.
    The walk is unchanged.
  - [x] Stage 2a: the walk's payments with the real flows ([validator.md](validator.md#the-walk):
    a settled Pix per customer, read again in the Accounts API under a new consent; the catalogue
    once: the consent's refusals, the repeat and the conflict of a key, a divergent payment, one
    beyond the balance, a scheduled one cancelled, a company's two approvals); the contract rules
    `signature.present`, `signature.valid` and `signature.claims`, the messages against the
    schemas, the decoded messages in the exchange log; the payments' PCM reports on both sides
    (the portal's additionalInfo, the transmitter's organisationId as `serverOrgId`); the
    payments in the operational requirements, declared and checked, not measured
    (`endpoints.measured`); the balance rule pairs a balance with its own consent's history
    first (decision 55).
  - [x] Stage 2b: the proxy's eleven classes at rate 0 ([defects.md](defects.md#payment-classes),
    decision 56), a changed message signed again with the transmitter's key: `bad-signature`,
    `wrong-claims`, `unsigned-response` (each found by its signature rule);
    `idempotency-ignored`, `idempotency-conflict-accepted`, `payment-diverges-accepted`,
    `pending-approval-paid`, `consent-not-consumed`, `status-regression`,
    `cancellation-wrongly-accepted`, `settlement-not-reflected` (passing the contract). The
    payments' draw keyed on the route and its occurrence; the settlement drawn when a payment is
    first served settled.
  - [x] Stage 3: the eight payment rules ([business-rules.md](business-rules.md#payments),
    decision 57), over every Payments message of the walk as evidence, judged where the contract
    layer passed; the eleven classes on (contract 0.02, the catalogue's 0.5, the per-customer
    ones 0.2; the four of `POST /pix/payments` an exclusive group) and in the detection report,
    gated; `make payments-campaign`.
  - [x] Stage 4: the suite's payments flavour in the local security campaign
    ([security.md](security.md#payments-backlog-item-21-stage-4), decision 58): the plan with
    `payments` in the scope, the transmitter's keystore stand-in, a payer among the realm's users;
    seven payment variants of the transmitter, four probes of ours (in CI, at the baseline only);
    reference campaign 7 of 7 detected, the suite 3 and the probes 4.

Item 21 was released as [v3.0.0](https://github.com/matheusjo83/open-finance-api-readiness/releases/tag/v3.0.0), with the payments reference campaign and the payment security campaign of 2026-11-30.

## Payment status reports

Designed on 2026-11-30, for v3.1.0.

- [x] **Payment status reports** (v3.1.0; decision 55 left them for an item of their own): the transmitter, as the
  server, reports the walk's payments to the PCM's Payment Status API (`/report-api/v1/payments/status`:
  `SCHD` at a scheduled payment's creation, `ACSC` or `RJCT` at the settlement, `CANC` at the cancellation),
  and a PySpark job checks them against the payments' reports of both sides, by the portal's pages of
  2026-11-17 (2084667493, 2253488217, 2084667477, 1215954945). A seeded draw in the transmitter's reporter
  breaks some reports, labelled, in eight classes: the portal's five cross checks (`status-report-missing`,
  `payment-type-mismatch`, `final-status-mismatch`, `reason-missing`, `schd-missing`), `status-report-late`
  (after 08:00 in Brasília on D+1), `status-report-discarded` (an `eventDateTime` older than 7 days or in the
  future, a property outside the contract) and `invalid-reason-code`. Gated in CI.
  - Also in v3.1.0: the `endToEndId`'s time is UTC (12 hours of tolerance for an immediate Pix, the scheduled
    date for a scheduled one), not the day in Brasília; CI's security check without the payment gaps; the
    jobs' tests in CI back to 300 seconds or less.
  - Left out: the payments measured by the history and the operational job (`endpoints.measured`).
  - Stage 1 (#51): the holder's reports, written by the proxy, eight classes at rate 0. Stage 2
    (decision 61): the eight rules `reporting.*` in the business-rules job, the detection report's
    `reporting` layer gated, default rates 0.12, the jobs' tests over a run with all eight. Stage 3
    (decision 62): a campaign of the eight classes, twenty seeds, 180 payments, precision and
    recall 100 % ([status-report.md](status-report.md)).

## Later

Each one is a release of its own, designed before it is built (sources, scope, defect classes,
rules and their gate), as items 13, 19, 20 and 21 were. What follows is the scope as seen now, what
each depends on and the questions its design must answer. Suggested order: 22 to 24.

- [x] **22. Several institutions** (v4.0.0): the receiver against many transmitters
  ([institutions.md](institutions.md)). Designed on 2026-12-01: one Keycloak with a realm each,
  two institutions in CI and three profiles in the campaign, the Directory's participants listing
  without DCR. Stage 1 (decision 65): the institutions, their keys, realms and deployments, the
  Directory's stand-in. Stage 2 (66): the walk through the Directory, one run with a walk per
  institution, the institution in the data. Stage 3 (67): the detection report per institution,
  the gate in each. Stage 4 (68): a reference campaign of the three, 8 seeds, precision 100 % in
  every layer and institution, the clean one with nothing flagged
  ([institutions-report.md](institutions-report.md)).
  - Scope: N transmitters, each an organisation with its own certificates, dataset and defect
    seed; a Directory stand-in (participants, their endpoints and keys) that the walk reads
    instead of fixed URLs.
  - Measures: detection per institution and across them; the PCM pairing and the operational
    verdicts per institution (the overload verdict is per institution already).
  - Depends on item 19; payments (item 21) would be walked per institution too.
  - Closes part of v2.0.0's "no Directory" limitation; software statements and ICP-Brasil
    certificates stay out.
  - Questions: one Keycloak with a realm per institution, or one Keycloak each; how far the
    Directory stand-in goes (dynamic client registration with a software statement or not).
- [x] **23. Orchestration (Airflow)** (v4.1.0): the pipeline as DAGs instead of a sequence of
  Make targets ([orchestration.md](orchestration.md)). Designed on 2026-12-02: the official chart
  with the LocalExecutor, native operators plus `ofar_ops`, CI through one DAG, the campaigns as
  DAGs; two PRs. PR 1 (decision 69): Airflow in the cluster, `ofar_ops`, the single-run DAGs and
  `ci_pipeline`, CI's platform job through `make pipeline` (808 → 793 s). PR 2 (70): the campaign
  DAGs, presets in `infra/campaigns.json`, the bash campaign scripts gone; an equivalence campaign
  of the three institutions (8 seeds) with the reference's volume and figures. Campaigns vary the
  seed, not a date: no backfills. The proxy-smoke retry was done in item 17.
- [x] **24. Scale benchmark** (v4.2.0): what the jobs cost at a real receiver's volume
  ([benchmark.md](benchmark.md)). Designed on 2026-12-02: kind on this laptop only; history points
  30x3 to 1440x20, walk points 5 to 1,000 customers; one tuning round; two PRs. PR 1 (decision 71):
  the instrumentation, the `benchmark` DAG and job. PR 2 (72): the reference round. The
  operational job broke at a full day of reports (its executor OOMKilled off the heap) and was
  tuned with 64 partitions past 4 GiB of reports and a 1536m overhead (3,310 s, no executor lost). The walk of 1,000
  customers met four limits outside Spark, among them Keycloak ending refresh tokens with
  30-minute sessions, against FAPI-BR 8.1 item 11. It also found a transmitter defect no smaller
  walk had shown. 3,000 customers and a real cluster are extrapolated, not run.
- [x] **25. Revocation propagation** (v4.3.0): how long each protected endpoint takes to refuse a
  consent once its revocation is confirmed, failed past a deadline ([revocation.md](revocation.md),
  decision 73). Designed on 2026-12-07: a validator scenario as a Job in `ci_pipeline`; T0 at the
  DELETE's 204; six Accounts endpoints observed in parallel every 0.25 s, a control consent as
  witness; 5 s deadline and 5 s window, the lab's tolerance for the "imediata" of Resolução
  Conjunta nº 1/2020, art. 15, § 3º, II; pass, fail or inconclusive per endpoint. The proxy's
  timed class `revocation-lag` shows the fail and reopen paths in the cluster. The transmitter
  blocks at the first call (0.28 s observed).
