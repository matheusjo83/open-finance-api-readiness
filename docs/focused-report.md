# Focused detection report (2026-11-28)

A snapshot of `make focused-campaign SEEDS=3 CUSTOMERS=50 COMPANIES=15 REPORT_NAME=focused-20261128`,
taken on 2026-11-28, the same day and walk as the [reference campaign](detection-report.md). It
covers three runs, defect seeds 1 to 3, with 50 synthetic customers, 15 companies and the
focused rates: the contract classes off, `inconsistent-balance` 0.3, `broken-pagination` 0.25,
`consent-not-enforced` 0.1, `transaction-outside-window` 0.05, `broken-extension-history` and
`extension-not-reflected` 0.15, `permission-rule-ignored`, `wrong-permission-error` and
`permissions-not-trimmed` 0.3, `pending-resource-served` 0.4 and `multiple-approval-ignored`
0.5, where each applies ([report.md](report.md#campaigns-and-reproducibility), decisions 37, 38
and 53). The snapshot of 2026-11-24, before the consent rules, is in the history of this file. The
campaign's log is not in git: it is in the [v2.1.0 evidence](https://github.com/matheusjo83/open-finance-api-readiness/releases/tag/v2.1.0), with the report.

The mix is artificial. These figures say how well each business rule finds its class when it
sees it many times, not how the pipeline does on realistic traffic: that is the reference
campaign.

## Reading

- **Precision.** The business layer flagged 1,657 exchanges, all of them its own defects, and
  nothing clean. No contract defect was injected, so the contract layer has nothing to measure.
- **Conditional recall is 100 % in every class.** Strict recall is 100 % in every class but
  `inconsistent-balance`.
- **The consent rules have from 11 to 88 cases each:** `permission-rule-ignored` 80,
  `wrong-permission-error` 88, `permissions-not-trimmed` 20, `pending-resource-served` 75,
  `multiple-approval-ignored` 11, all found.
  - `permissions-not-trimmed` applies to two creations of the catalogue (the one with credit
    cards, the one with a grouped product), once per company: 90 over the three runs. It was
    drawn 20 times in each campaign.
  - `multiple-approval-ignored` applies to one renewal per company with multiple approvers: 10
    a run, 30 over three, of which 11 were drawn. More would need more renewals in the walk.
- **Where the inconclusive checks are:** `inconsistent-balance`, 39 of 324 (12 %). Nothing is
  left out by the contract layer here; the balance needs a complete history of the account
  without repeated items, and at 0.25 `broken-pagination` breaks many of them. Strict recall
  (88.0 %) measures that interaction, not the rule.

## Report

Runs: `focused-20261128-seed1`, `focused-20261128-seed2`, `focused-20261128-seed3`. Exchanges: 11211. Intervals: 95 % Wilson.

### By layer

| Layer | Precision | Recall (strict) | Recall (conditional) | Detected | Inconclusive | Positives |
|---|---|---|---|---|---|---|
| contract | — | — | — | 0 | 0 | 0 |
| business | 100% [100%–100%] | 97.7% [97%–98%] | 100% [100%–100%] | 1657 | 39 | 1696 |

### By defect class

| Class | Layer | Positives | Detected | Inconclusive | Missed | Recall (strict) | Recall (conditional) |
|---|---|---|---|---|---|---|---|
| `missing-required-field` | contract | 0 | 0 | 0 | 0 | — | — |
| `invalid-format` | contract | 0 | 0 | 0 | 0 | — | — |
| `missing-interaction-id` | contract | 0 | 0 | 0 | 0 | — | — |
| `undeclared-field` | contract | 0 | 0 | 0 | 0 | — | — |
| `inconsistent-balance` | business | 324 | 285 | 39 | 0 | 88.0% [84%–91%] | 100% [99%–100%] |
| `broken-pagination` | business | 789 | 789 | 0 | 0 | 100% [100%–100%] | 100% [100%–100%] |
| `consent-not-enforced` | business | 107 | 107 | 0 | 0 | 100% [97%–100%] | 100% [97%–100%] |
| `transaction-outside-window` | business | 124 | 124 | 0 | 0 | 100% [97%–100%] | 100% [97%–100%] |
| `broken-extension-history` | business | 36 | 36 | 0 | 0 | 100% [90%–100%] | 100% [90%–100%] |
| `extension-not-reflected` | business | 42 | 42 | 0 | 0 | 100% [92%–100%] | 100% [92%–100%] |
| `permission-rule-ignored` | business | 80 | 80 | 0 | 0 | 100% [95%–100%] | 100% [95%–100%] |
| `wrong-permission-error` | business | 88 | 88 | 0 | 0 | 100% [96%–100%] | 100% [96%–100%] |
| `permissions-not-trimmed` | business | 20 | 20 | 0 | 0 | 100% [84%–100%] | 100% [84%–100%] |
| `pending-resource-served` | business | 75 | 75 | 0 | 0 | 100% [95%–100%] | 100% [95%–100%] |
| `multiple-approval-ignored` | business | 11 | 11 | 0 | 0 | 100% [74%–100%] | 100% [74%–100%] |

### By rule

| Rule | Layer | Flagged | Hits on its targets | Precision |
|---|---|---|---|---|
| `balance.matches-transactions` | business | 312 | 312 | 100% [99%–100%] |
| `pagination.duplicate-item` | business | 499 | 499 | 100% [99%–100%] |
| `pagination.missing-next` | business | 219 | 219 | 100% [98%–100%] |
| `pagination.total-records` | business | 71 | 71 | 100% [95%–100%] |
| `consent.enforced` | business | 107 | 107 | 100% [97%–100%] |
| `transactions.within-window` | business | 124 | 124 | 100% [97%–100%] |
| `extensions.history-consistent` | business | 36 | 36 | 100% [90%–100%] |
| `consent.extension-reflected` | business | 42 | 42 | 100% [92%–100%] |
| `consent.permission-groups` | business | 168 | 168 | 100% [98%–100%] |
| `consent.permissions-granted` | business | 20 | 20 | 100% [84%–100%] |
| `accounts.listed` | business | 75 | 75 | 100% [95%–100%] |
| `consent.renewal-approvals` | business | 11 | 11 | 100% [74%–100%] |

### Who found what

Exchanges per label (rows) and rule that fired (columns).

| Label | `accounts.listed` | `balance.matches-transactions` | `consent.enforced` | `consent.extension-reflected` | `consent.permission-groups` | `consent.permissions-granted` | `consent.renewal-approvals` | `extensions.history-consistent` | `pagination.duplicate-item` | `pagination.missing-next` | `pagination.total-records` | `transactions.within-window` |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| `clean` |  |  |  |  |  |  |  |  |  |  |  |  |
| `inconsistent-balance` |  | 285 |  |  |  |  |  |  |  |  |  |  |
| `broken-pagination` |  |  |  |  |  |  |  |  | 499 | 219 | 71 |  |
| `consent-not-enforced` |  |  | 107 |  |  |  |  |  |  |  |  |  |
| `transaction-outside-window` |  |  |  |  |  |  |  |  |  |  |  | 124 |
| `broken-extension-history` |  |  |  |  |  |  |  | 36 |  |  |  |  |
| `extension-not-reflected` |  |  |  | 42 |  |  |  |  |  |  |  |  |
| `permission-rule-ignored` |  |  |  |  | 80 |  |  |  |  |  |  |  |
| `wrong-permission-error` |  |  |  |  | 88 |  |  |  |  |  |  |  |
| `permissions-not-trimmed` |  |  |  |  |  | 20 |  |  |  |  |  |  |
| `pending-resource-served` | 75 | 27 |  |  |  |  |  |  |  |  |  |  |
| `multiple-approval-ignored` |  |  |  |  |  |  | 11 |  |  |  |  |  |

### Gate

All invariants hold: precision 1 in both layers, conditional recall 1 in every class, no inconclusive contract check.
