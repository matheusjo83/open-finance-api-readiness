# Several institutions: reference campaign (2026-12-02)

A snapshot of `make institutions-campaign SEEDS=8 REPORT_NAME=institutions-20261202c`, taken on
2026-12-02. It covers eight runs, defect seeds 1 to 8, each with a walk of each of the three
institutions of `infra/institutions.json` through the Directory's stand-in, with the CI's walk
(5 customers and 3 companies per institution) (decision 68):

| Institution | Organisation | Profile | Defect seed of run k |
|---|---|---|---|
| `alfa` | `690438fa-faa1-5bc3-9f61-1dcdcf528113` | the catalogue's default rates | k |
| `beta` | `48fcadbf-c018-50b0-aa23-765a845e6eaf` | clean: every class off | 1000 + k |
| `gama` | `380e5705-14d2-51fe-b298-dceddabd8386` | business boosted: the focused campaign's rates | 2000 + k |

The campaign's log is not in git: it is in the
[v4.0.0 evidence](https://github.com/matheusjo83/open-finance-api-readiness/releases/tag/v4.0.0),
with the report.

## Reading

- **13,864 exchanges and 242 payments**, about 580 exchanges per walk, in 32 minutes on a laptop.
- **Precision 100 % in every layer and every institution.** Nothing was flagged without its
  layer's defect, and `beta`, the clean institution, had nothing flagged in any layer in any of
  the eight runs: every unit it served was judged clean by all three layers.
- **Conditional recall 100 % in every class.** Strict recall is 100 % in the contract layer, 97.8 %
  in the business layer (22 inconclusive of 993) and 93.7 % in the reporting layer (7 of 111):
  checks without the evidence they need, mostly because the contract layer left an input out.
- **The profiles show in the figures.** `gama`, with the business classes boosted and the contract
  ones off, has 585 business positives and 54 contract ones (its payment classes, at their
  defaults); `alfa`, at the defaults, has 716 contract positives and 408 business ones.
- **Every class was drawn**, from 1 case (`reason-missing`) to 253 (`broken-pagination`).

## By layer

| Layer | Precision | Recall (strict) | Recall (conditional) | Detected | Inconclusive | Positives |
|---|---|---|---|---|---|---|
| contract | 100% [100%–100%] | 100% [100%–100%] | 100% [100%–100%] | 770 | 0 | 770 |
| business | 100% [100%–100%] | 97.8% [97%–99%] | 100% [100%–100%] | 971 | 22 | 993 |
| reporting | 100% [96%–100%] | 93.7% [88%–97%] | 100% [96%–100%] | 104 | 7 | 111 |

## By institution

| Institution | Layer | Flagged | Precision | Recall (conditional) | Detected | Inconclusive | Positives |
|---|---|---|---|---|---|---|---|
| `alfa` | contract | 716 | 100% [99%–100%] | 100% [99%–100%] | 716 | 0 | 716 |
| `alfa` | business | 400 | 100% [99%–100%] | 100% [99%–100%] | 400 | 8 | 408 |
| `alfa` | reporting | 51 | 100% [93%–100%] | 100% [93%–100%] | 51 | 2 | 53 |
| `beta` | contract | 0 | — | — | 0 | 0 | 0 |
| `beta` | business | 0 | — | — | 0 | 0 | 0 |
| `beta` | reporting | 0 | — | — | 0 | 0 | 0 |
| `gama` | contract | 54 | 100% [93%–100%] | 100% [93%–100%] | 54 | 0 | 54 |
| `gama` | business | 571 | 100% [99%–100%] | 100% [99%–100%] | 571 | 14 | 585 |
| `gama` | reporting | 53 | 100% [93%–100%] | 100% [93%–100%] | 53 | 5 | 58 |

The report names the institutions by organisationId; the slugs are from the table above.

## By defect class (positives, detected, inconclusive)

| Class | Layer | Positives | Detected | Inconclusive |
|---|---|---|---|---|
| `missing-required-field` | contract | 150 | 150 | 0 |
| `invalid-format` | contract | 133 | 133 | 0 |
| `missing-interaction-id` | contract | 218 | 218 | 0 |
| `undeclared-field` | contract | 153 | 153 | 0 |
| `bad-signature` | contract | 46 | 46 | 0 |
| `wrong-claims` | contract | 33 | 33 | 0 |
| `unsigned-response` | contract | 37 | 37 | 0 |
| `inconsistent-balance` | business | 114 | 99 | 15 |
| `broken-pagination` | business | 253 | 253 | 0 |
| `consent-not-enforced` | business | 157 | 154 | 3 |
| `transaction-outside-window` | business | 77 | 77 | 0 |
| `broken-extension-history` | business | 13 | 13 | 0 |
| `extension-not-reflected` | business | 18 | 17 | 1 |
| `permission-rule-ignored` | business | 75 | 75 | 0 |
| `wrong-permission-error` | business | 62 | 62 | 0 |
| `permissions-not-trimmed` | business | 26 | 26 | 0 |
| `pending-resource-served` | business | 38 | 37 | 1 |
| `multiple-approval-ignored` | business | 13 | 13 | 0 |
| `idempotency-ignored` | business | 9 | 9 | 0 |
| `idempotency-conflict-accepted` | business | 8 | 8 | 0 |
| `payment-diverges-accepted` | business | 4 | 4 | 0 |
| `pending-approval-paid` | business | 9 | 9 | 0 |
| `consent-not-consumed` | business | 41 | 41 | 0 |
| `status-regression` | business | 23 | 23 | 0 |
| `cancellation-wrongly-accepted` | business | 19 | 19 | 0 |
| `settlement-not-reflected` | business | 34 | 32 | 2 |
| `status-report-missing` | reporting | 20 | 18 | 2 |
| `payment-type-mismatch` | reporting | 22 | 21 | 1 |
| `final-status-mismatch` | reporting | 17 | 13 | 4 |
| `reason-missing` | reporting | 1 | 1 | 0 |
| `schd-missing` | reporting | 3 | 3 | 0 |
| `status-report-late` | reporting | 17 | 17 | 0 |
| `status-report-discarded` | reporting | 25 | 25 | 0 |
| `invalid-reason-code` | reporting | 6 | 6 | 0 |

## The campaign

Two attempts before this one, the same evening, are not the reference. The first was stopped:
`scripts/campaign.sh` used the campaign's name for an institution's proxy, and the runs were
misnamed. The second ran whole but its first run held 9 payment status labels of another walk:
stopping the first attempt had left its validator Job running in the cluster, and its flush
reached the new run's proxy, which reported the earlier walk's payments, under no organisation
yet (it now learns the transmitter's before reporting). Its gate failed on one of them, which no
receiver could have seen. This third campaign ran with nothing else in the cluster.
