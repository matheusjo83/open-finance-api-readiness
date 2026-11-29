# Reference detection report (2026-11-28)

A snapshot of `make campaign SEEDS=3 CUSTOMERS=50 COMPANIES=15 REPORT_NAME=reference-20261128`,
taken on 2026-11-28. It covers three runs, defect seeds 1 to 3, with the default rates, 50
synthetic customers and 15 companies (5 with a single approval, 10 with multiple approvers).
The numbers hold for that day only ([report.md](report.md#campaigns-and-reproducibility)).
The campaign's log is not in git: it is in the [v2.1.0 evidence](https://github.com/matheusjo83/open-finance-api-readiness/releases/tag/v2.1.0), with the report. How
to read them: [report.md](report.md). The earlier snapshots (v1.0.0 of 2026-11-18, v1.1.0 of
2026-11-19, v1.2.0 of 2026-11-23, v1.3.0 of 2026-11-24) are in the history of this file. The
focused campaign of the same day is in [focused-report.md](focused-report.md).

## Reading

- **Precision.** The contract and business layers flagged nothing clean, and nothing from the
  other layer. Every rule's precision is 100 %.
- **Contract layer.** It found all 1,889 contract defects.
- **Business layer.** Conditional recall is 100 % (942 of 942 conclusive). Strict recall is
  97.2 %, because 27 defects were inconclusive.
- **The walk since the last snapshot.** It reaches the transmitter with the real FAPI-BR flows
  (v2.0.0: about 380 logins a run) and walks the consent rules (decision 53): the catalogue of
  ten creation requests once per company, and per company its business consent used, renewed
  and, with multiple approvers, approved a second time. About 3,700 exchanges a run, against
  3,394 on 2026-11-24. `consent-not-enforced` has fewer cases (453 against 661): with the real
  flows the consent still awaiting is only read, since no token can be had for it.
- **The consent rules (decision 53).** The five classes were found every time they were
  conclusive:
  - `permission-rule-ignored` (53) and `wrong-permission-error` (56): `consent.permission-groups`,
    our own reading of the groups, apart from the transmitter's;
  - `permissions-not-trimmed` (20): `consent.permissions-granted`;
  - `pending-resource-served` (34): `accounts.listed` 31 times, and `balance.matches-transactions`
    11 times when the account's history was read later (its made-up balance does not add up);
    2 inconclusive, the consent's last list not usable;
  - `multiple-approval-ignored` (3): `consent.renewal-approvals`, each after a refusal pending
    multiple approvals in the same walk. One renewal per company with multiple approvers is few
    cases (interval 44–100 %); the focused campaign has 11.
- **Inconclusive by design.** The renewals of the companies with a single approval answer 201
  and the walk sees no refusal pending approvals before them: `consent.renewal-approvals` is
  inconclusive there, on clean exchanges, since nothing a receiver sees tells a single approval
  from approvals all given.
- **Where the inconclusive checks are:** `consent-not-enforced` 8 of 453 (both reads of the
  consent failed the contract layer), `inconsistent-balance` 7 of 47 (no usable history),
  `broken-extension-history` 5 of 19, `extension-not-reflected` 3 of 14 (the last renewal's 201
  failed the contract layer), `broken-pagination` 2 of 150, `pending-resource-served` 2 of 34.

## Report

Runs: `reference-20261128-seed1`, `reference-20261128-seed2`, `reference-20261128-seed3`. Exchanges: 11150. Intervals: 95 % Wilson.

### By layer

| Layer | Precision | Recall (strict) | Recall (conditional) | Detected | Inconclusive | Positives |
|---|---|---|---|---|---|---|
| contract | 100% [100%–100%] | 100% [100%–100%] | 100% [100%–100%] | 1889 | 0 | 1889 |
| business | 100% [100%–100%] | 97.2% [96%–98%] | 100% [100%–100%] | 942 | 27 | 969 |

### By defect class

| Class | Layer | Positives | Detected | Inconclusive | Missed | Recall (strict) | Recall (conditional) |
|---|---|---|---|---|---|---|---|
| `missing-required-field` | contract | 433 | 433 | 0 | 0 | 100% [99%–100%] | 100% [99%–100%] |
| `invalid-format` | contract | 424 | 424 | 0 | 0 | 100% [99%–100%] | 100% [99%–100%] |
| `missing-interaction-id` | contract | 596 | 596 | 0 | 0 | 100% [99%–100%] | 100% [99%–100%] |
| `undeclared-field` | contract | 436 | 436 | 0 | 0 | 100% [99%–100%] | 100% [99%–100%] |
| `inconsistent-balance` | business | 47 | 40 | 7 | 0 | 85.1% [72%–93%] | 100% [91%–100%] |
| `broken-pagination` | business | 150 | 148 | 2 | 0 | 98.7% [95%–100%] | 100% [97%–100%] |
| `consent-not-enforced` | business | 453 | 445 | 8 | 0 | 98.2% [97%–99%] | 100% [99%–100%] |
| `transaction-outside-window` | business | 120 | 120 | 0 | 0 | 100% [97%–100%] | 100% [97%–100%] |
| `broken-extension-history` | business | 19 | 14 | 5 | 0 | 73.7% [51%–88%] | 100% [78%–100%] |
| `extension-not-reflected` | business | 14 | 11 | 3 | 0 | 78.6% [52%–92%] | 100% [74%–100%] |
| `permission-rule-ignored` | business | 53 | 53 | 0 | 0 | 100% [93%–100%] | 100% [93%–100%] |
| `wrong-permission-error` | business | 56 | 56 | 0 | 0 | 100% [94%–100%] | 100% [94%–100%] |
| `permissions-not-trimmed` | business | 20 | 20 | 0 | 0 | 100% [84%–100%] | 100% [84%–100%] |
| `pending-resource-served` | business | 34 | 32 | 2 | 0 | 94.1% [81%–98%] | 100% [89%–100%] |
| `multiple-approval-ignored` | business | 3 | 3 | 0 | 0 | 100% [44%–100%] | 100% [44%–100%] |

### By rule

| Rule | Layer | Flagged | Hits on its targets | Precision |
|---|---|---|---|---|
| `schema.body` | contract | 857 | 857 | 100% [100%–100%] |
| `schema.header` | contract | 271 | 271 | 100% [99%–100%] |
| `interaction-id.echo` | contract | 596 | 596 | 100% [99%–100%] |
| `strict.undeclared-field` | contract | 436 | 436 | 100% [99%–100%] |
| `balance.matches-transactions` | business | 51 | 51 | 100% [93%–100%] |
| `pagination.duplicate-item` | business | 95 | 95 | 100% [96%–100%] |
| `pagination.missing-next` | business | 38 | 38 | 100% [91%–100%] |
| `pagination.total-records` | business | 15 | 15 | 100% [80%–100%] |
| `consent.enforced` | business | 445 | 445 | 100% [99%–100%] |
| `transactions.within-window` | business | 120 | 120 | 100% [97%–100%] |
| `extensions.history-consistent` | business | 14 | 14 | 100% [78%–100%] |
| `consent.extension-reflected` | business | 11 | 11 | 100% [74%–100%] |
| `consent.permission-groups` | business | 109 | 109 | 100% [97%–100%] |
| `consent.permissions-granted` | business | 20 | 20 | 100% [84%–100%] |
| `accounts.listed` | business | 31 | 31 | 100% [89%–100%] |
| `consent.renewal-approvals` | business | 3 | 3 | 100% [44%–100%] |

### Who found what

Exchanges per label (rows) and rule that fired (columns).

| Label | `accounts.listed` | `balance.matches-transactions` | `consent.enforced` | `consent.extension-reflected` | `consent.permission-groups` | `consent.permissions-granted` | `consent.renewal-approvals` | `extensions.history-consistent` | `interaction-id.echo` | `pagination.duplicate-item` | `pagination.missing-next` | `pagination.total-records` | `schema.body` | `schema.header` | `strict.undeclared-field` | `transactions.within-window` |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| `clean` |  |  |  |  |  |  |  |  |  |  |  |  |  |  |  |  |
| `missing-required-field` |  |  |  |  |  |  |  |  |  |  |  |  | 433 |  |  |  |
| `invalid-format` |  |  |  |  |  |  |  |  |  |  |  |  | 424 |  |  |  |
| `missing-interaction-id` |  |  |  |  |  |  |  |  | 596 |  |  |  |  | 271 |  |  |
| `undeclared-field` |  |  |  |  |  |  |  |  |  |  |  |  |  |  | 436 |  |
| `inconsistent-balance` |  | 40 |  |  |  |  |  |  |  |  |  |  |  |  |  |  |
| `broken-pagination` |  |  |  |  |  |  |  |  |  | 95 | 38 | 15 |  |  |  |  |
| `consent-not-enforced` |  |  | 445 |  |  |  |  |  |  |  |  |  |  |  |  |  |
| `transaction-outside-window` |  |  |  |  |  |  |  |  |  |  |  |  |  |  |  | 120 |
| `broken-extension-history` |  |  |  |  |  |  |  | 14 |  |  |  |  |  |  |  |  |
| `extension-not-reflected` |  |  |  | 11 |  |  |  |  |  |  |  |  |  |  |  |  |
| `permission-rule-ignored` |  |  |  |  | 53 |  |  |  |  |  |  |  |  |  |  |  |
| `wrong-permission-error` |  |  |  |  | 56 |  |  |  |  |  |  |  |  |  |  |  |
| `permissions-not-trimmed` |  |  |  |  |  | 20 |  |  |  |  |  |  |  |  |  |  |
| `pending-resource-served` | 31 | 11 |  |  |  |  |  |  |  |  |  |  |  |  |  |  |
| `multiple-approval-ignored` |  |  |  |  |  |  | 3 |  |  |  |  |  |  |  |  |  |

### Gate

All invariants hold: precision 1 in both layers, conditional recall 1 in every class, no inconclusive contract check.
