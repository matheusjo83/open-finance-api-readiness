# Payment status report (2026-12-01)

A snapshot of `make status-campaign SEEDS=20 CUSTOMERS=5 COMPANIES=3 REPORT_NAME=payment-status-20261201b`,
taken on 2026-12-01. It covers twenty runs, defect seeds 1 to 20, with the CI's walk (5
customers, 3 companies) and the status rates: every response class off, `reason-missing`,
`invalid-reason-code` and `schd-missing` at 0.25, the other five payment status classes at 0.05,
where each applies ([report.md](report.md#campaigns-and-reproducibility), decisions 61 and 62).
The campaign's log is not in git: it is in the
[v3.1.0 evidence](https://github.com/matheusjo83/open-finance-api-readiness/releases/tag/v3.1.0),
with the report.

The mix is artificial. These figures say how well each payment status rule finds its class when
it sees it many times, not how the pipeline does on realistic traffic.

## Reading

- **The unit is the payment.** 20 walks made 180 payments (9 per walk, among them one `RJCT`, one
  `SCHD` then `CANC` and one `SCHD` left so), 11,960 exchanges in all.
- **Precision 100 %.** The reporting layer flagged 61 payments, all of them carrying a defect, and
  none of the 119 clean ones. No response class was on, so the contract and business layers have
  nothing to measure.
- **Recall 100 %, nothing inconclusive.** Every class was found every time, by its own rule and
  by no other: each class makes one rule fire (decision 61).
- **The rare classes have 5 to 9 cases.** `reason-missing` and `invalid-reason-code` apply to the
  two payments of a walk with a reason (`RJCT`, `CANC`): 9 each. `schd-missing` applies to the
  one scheduled payment left `SCHD`: 5 of 20.
- **Nothing inconclusive** because no contract class was on: a creation the contract layer fails
  makes `status-report-missing`, `payment-type-mismatch` and `schd-missing` inconclusive, and a
  walk that reads no final status makes `final-status-mismatch` so.

## By layer

| Layer | Precision | Recall (strict) | Recall (conditional) | Detected | Inconclusive | Positives |
|---|---|---|---|---|---|---|
| reporting | 100% [94%–100%] | 100% [94%–100%] | 100% [94%–100%] | 61 | 0 | 61 |

## By defect class

| Class | Positives | Detected | Recall | Rule |
|---|---|---|---|---|
| `status-report-missing` | 6 | 6 | 100% [61%–100%] | `reporting.status-report-missing` |
| `payment-type-mismatch` | 10 | 10 | 100% [72%–100%] | `reporting.payment-type-mismatch` |
| `final-status-mismatch` | 5 | 5 | 100% [57%–100%] | `reporting.final-status-mismatch` |
| `reason-missing` | 9 | 9 | 100% [70%–100%] | `reporting.reason-missing` |
| `schd-missing` | 5 | 5 | 100% [57%–100%] | `reporting.schd-missing` |
| `status-report-late` | 8 | 8 | 100% [68%–100%] | `reporting.status-report-late` |
| `status-report-discarded` | 9 | 9 | 100% [70%–100%] | `reporting.status-report-discarded` |
| `invalid-reason-code` | 9 | 9 | 100% [70%–100%] | `reporting.invalid-reason-code` |

Each rule's precision is 100 %: it flagged only payments of its class.

## The campaign

About 2 minutes per seed in kind on a laptop: 41 minutes for the twenty runs and the report. A
first attempt the same evening stopped at its seventh seed: the business-rules job's driver was
OOMKilled, its container at 1682 MiB of 1792 with the payment status rules. Its overhead went from
768m to 1g (decision 62) and the campaign ran again under another name, as a run id used twice
would mix two walks.
