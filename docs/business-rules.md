# Business rules job

`jobs/business` is the business layer: a PySpark job that reads one validation run from the
object store and checks the responses against the domain rules the
[transmitter guarantees](transmitter.md#invariants), which the proxy's business defects break.
It writes bronze, silver and gold Iceberg tables (`lake.ofb.*`). It never reads the labels: the
comparison with the ground truth is the [detection report](report.md)'s.

## Input and gating

The job reads four inputs, all under `s3a://lakehouse/`:

- the exchange log, `exchanges/run=<run_id>/`, and the contract results, `contract/run=<run_id>/`,
  written by the [contract validator](validator.md);
- the client's PCM reports, `pcm/client/run=<run_id>/` (the validator's), and the holder's payment
  status reports, `pcm/payment-status/run=<run_id>/` (the proxy's), for the
  [payment status rules](#payment-status-reports).

Spark reads them through the S3A connector (decision 22).

The business layer only looks at 2xx exchanges the contract layer did not fail (verdict `pass`
or `warn`). A response that breaks the spec is the contract layer's to report. Parsing it for
business rules would mix the two layers (decision 24). When a rule's input was left out this
way, or is incomplete, the rule reports `inconclusive` instead of guessing.

## Rules

| Rule | Evaluated on | Finding when | Inconclusive when |
|---|---|---|---|
| `balance.matches-transactions` | each balances response | `availableAmount` ≠ the signed sum (credits minus debits) of the account's `TRANSACAO_EFETIVADA` transactions, over a history of the balance's own consent if it read one, else the one with the largest pages read first (a payment settled during the walk changes the account: decision 54) | no complete transaction history for the account in the same walk (from any consent: the balance belongs to the account): a page missing, excluded, or with a repeated item |
| `pagination.duplicate-item` | each page of a listing | an item id (`transactionId`, `accountId`) already appeared earlier in the listing | — |
| `pagination.missing-next` | each page | no `links.next`, although `meta.totalPages` is larger or a later page of the listing has items | a full page without `links.next` whose later pages were all left out by the contract layer |
| `pagination.total-records` | each page with `meta.totalRecords` | it differs from the items of the whole listing | the listing is incomplete |
| `consent.enforced` | each 200 from Accounts | the consent's last read before the call (`GET /consents/{id}`) that passed the contract layer is not `AUTHORISED`, or its `expirationDateTime` has passed | no earlier read of the consent passed the contract layer |
| `transactions.within-window` | each transactions page | a `transactionDateTime` falls outside `fromBookingDate..toBookingDate` | the query has no window |
| `extensions.history-consistent` | each renewal history page with items | `requestDateTime` increases down the list, a `previousExpirationDateTime` is not the next renewal's `expirationDateTime`, or the newest renewal's `expirationDateTime` is not what the consent's last 201 renewal asked for | no finding, and that last renewal's response was left out by the contract layer |
| `consent.extension-reflected` | each consent read after a 201 renewal of the consent | `expirationDateTime` is not what the last renewal asked for (the walk's own request body) | that renewal's response was left out by the contract layer: the renewal may not have taken effect |
| `consent.permission-groups` | each consent creation (201 or 422, passed by the contract layer) whose permissions the groups refuse | not a 422, or its group codes are not exactly those the request breaks | — |
| `consent.permissions-granted` | each such creation the groups accept | not a 201, or the permissions granted are not those asked for without the groups of products not offered | — |
| `accounts.listed` | each 200 from an account's endpoint, under a consent that listed its accounts before | the account is not in that consent's last list | that list is not usable: not a 200 the contract layer passed, a page left out, incomplete or with a repeated item |
| `consent.renewal-approvals` | each 201 renewal of a business consent (with `businessEntity`) | earlier in the walk an account of the consent was refused with 403 `STATUS_RESOURCE_PENDING_AUTHORISATION` (passed by the contract layer): a consent with multiple approvers cannot be renewed without a redirect | no such refusal: nothing a receiver sees tells a single approval from multiple approvers whose data were all approved |

The defect classes map to these rules:

- `inconsistent-balance`: `balance.matches-transactions`;
- `broken-pagination`: `duplicate-item`, `missing-next` and `wrong-total` each map to their
  `pagination.*` rule;
- `consent-not-enforced`: `consent.enforced`;
- `transaction-outside-window`: `transactions.within-window`;
- `broken-extension-history`: `extensions.history-consistent`;
- `extension-not-reflected`: `consent.extension-reflected`;
- `permission-rule-ignored` and `wrong-permission-error`: `consent.permission-groups`;
- `permissions-not-trimmed`: `consent.permissions-granted`;
- `pending-resource-served`: `accounts.listed`, and `balance.matches-transactions` when the
  account's history is read later (its made-up balance does not add up);
- `multiple-approval-ignored`: `consent.renewal-approvals`.

The consent rules (decision 53) judge the creations by our own reading of the permission
groups: the table of the portal page "Orientações - [DC] Consentimento" (219480491, version 31)
is written again in `rules.py` as Spark expressions, apart from the transmitter's code, so that
a transmitter mistake and the rule cannot agree by construction. A request must be exactly a
union of whole groups; PF and PJ registration permissions together, PJ ones without
`businessEntity` and PF ones with it each have their code; what the transmitter does not offer
among the products chosen one by one (credit cards) is left out of the grant, and nothing
functional left is `SEM_PERMISSOES_FUNCIONAIS_RESTANTES`. Codes are compared as sets: the
sources give no order between them. A clean run has one kind of inconclusive check by design:
the renewal of a company with a single approval (`consent.renewal-approvals`).

### Payments

The payment rules (`payment_rules.py`, decision 57) judge the Payments API's exchanges the
contract layer did not fail, 2xx and 4xx alike: a 422 is an answer of the domain there. Their
evidence is every Payments exchange with a message, whatever the contract layer said of it: the
validator logs the signed payload decoded (unchecked, `response_message`), or the body when it
came as plain JSON, and a message that failed the signature rules still tells what the
transmitter answered (a bad signature breaks the contract, not the payment).

| Rule | Evaluated on | Finding when | Inconclusive when |
|---|---|---|---|
| `payment.idempotent-repeat` | each `POST /pix/payments` with the `x-idempotency-key` and the `data` of an earlier one answered 201 | not a 201 with that payment's `paymentId` | that earlier answer has no `paymentId` |
| `payment.idempotency-conflict` | each `POST /pix/payments` with the key of an earlier one answered (201, or a 422 but `ERRO_IDEMPOTENCIA`), and other `data` | not a 422 `ERRO_IDEMPOTENCIA` | — |
| `payment.matches-consent` | each `POST /pix/payments` answered 201 | its amount or creditor account (ispb, issuer, number, type) differs from the consent's as last served before it | the consent was not served before |
| `payment.consent-authorised` | each `POST /pix/payments` answered 201 whose key was not sent before | the consent was last read before it in another status than `AUTHORISED` (`PARTIALLY_ACCEPTED`: a second approval missing) | the consent was not served before |
| `payment.consent-consumed` | each read of a payment consent after a payment of it was answered (201, or a 422 but `ERRO_IDEMPOTENCIA` and `CONSENTIMENTO_PENDENTE_AUTORIZACAO`) while it was last read `AUTHORISED` | not `CONSUMED` | — |
| `payment.status-order` | each `GET /pix/payments/{id}` | its status comes before one served earlier for the payment (`RCVD`, then `PDNG`/`ACCP`/`SCHD`, then the final `ACSC`/`RJCT`/`CANC`), or it differs from a final one | — |
| `payment.cancellation-allowed` | each `PATCH /pix/payments/{id}`; each `PATCH /consents/{id}/pix/payments` | a 200 for a payment last served other than `SCHD` or `PDNG`, or served final before; a 202 for a consent none of whose served payments is | the payment, or any payment of the consent, was not served before |
| `payment.settlement-reflected` | each page of a whole history and each balance of the debtor account, read after a payment of it was first served `ACSC` | the history has fewer PIX debits of the amount, the day and the creditor than the settlements before it; the balance is not the last balance before the first settlement that agreed with its history (`balance.matches-transactions` passed) less the amounts settled since | the history is not whole (a page missing or excluded, a repeated item); no such balance before |

The debtor account is found by the accounts listing (`branchCode` and `number` with
`checkDigit` as the payment's `debtorAccount` writes them). The proxy's settlement class keeps
the balance and the history agreeing with each other, so `balance.matches-transactions` passes
on them: only the payment tells. A history page is judged as a whole; the walk reads the history
after the settlement in one page of 1000.

The payment classes map to these rules:

- `idempotency-ignored`: `payment.idempotent-repeat`;
- `idempotency-conflict-accepted`: `payment.idempotency-conflict`, and
  `payment.matches-consent` (the payment accepted is the conflicting one, of another amount);
- `payment-diverges-accepted`: `payment.matches-consent`;
- `pending-approval-paid`: `payment.consent-authorised`;
- `consent-not-consumed`: `payment.consent-consumed`;
- `status-regression`: `payment.status-order`;
- `cancellation-wrongly-accepted`: `payment.cancellation-allowed`;
- `settlement-not-reflected`: `payment.settlement-reflected`, on the balance and on the history.

The three contract classes (`bad-signature`, `wrong-claims`, `unsigned-response`) are the
signature rules' ([validator.md](validator.md)). The rules know no more of the transmitter than
the walk sees: a status served after a final one is not believed (a regressed `SCHD` does not
make a cancelled payment cancellable again), and a payment answered 201 on a consent last read
`PARTIALLY_ACCEPTED` does not consume it.

A *listing* is the set of pages of one request. Its pages share the walk, the consent, the path,
the page size and the query apart from `page`. A listing is complete when it has pages 1..n and
the last one has no next link. The walk orders the calls with `seq` and reads every consent
before using it. It also probes the next page after a full page with no next link
([validator.md](validator.md#the-walk)).

### Payment status reports

The payment status rules (`status_rules.py`, decision 61) judge the holder's reports to the PCM's
Payment Status API ([telemetry.md](telemetry.md#payment-status-reports)) against what the
receiver saw of the same payments. The unit is the payment, `payment-status:<paymentId>`, as the
proxy labels it. The receiver's side is the client's PCM reports of the payments it created (the
`paymentList` and `paymentType` of `POST /pix/payments` answered 201) and the first final status
the walk was served (exchanges the contract layer did not fail); the holder's side is each report
with the moment it was sent (`sent_at`). The silver table `payment_status` holds both, one row
per payment.

| Rule | Evaluated on | Finding when | Inconclusive when |
|---|---|---|---|
| `reporting.status-report-missing` | each payment the client reported, but a scheduled one neither rejected nor cancelled | no status report of it | its creation was failed by the contract layer (the `paymentId` may be the broken field) |
| `reporting.payment-type-mismatch` | each reported payment the client knows | a report's `paymentType` is not the one the client reported | as above |
| `reporting.final-status-mismatch` | each payment with a final status reported | it is not the first final status the walk was served | the walk read no final status |
| `reporting.reason-missing` | each payment with an `RJCT` or `CANC` reported | its `statusReasonCode` absent or empty | — |
| `reporting.schd-missing` | each scheduled payment the client reported, neither rejected nor cancelled (by its reports and by what the walk was served) | no `SCHD` report (for one left `SCHD`, no report at all: this rule, the more specific, takes it) | its creation failed the contract layer |
| `reporting.status-report-late` | each reported payment | a report not discarded sent after 08:00 in Brasília of the day after its event's day there | — |
| `reporting.status-report-discarded` | each reported payment | a report the PCM discards: `eventDateTime` more than 7 days before its sending or more than 5 minutes after it, or a property outside the pinned PaymentStatusRequest | — |
| `reporting.invalid-reason-code` | each payment with an `RJCT` or `CANC` reported | a reason outside its status's codes (portal page 2084667477: 33 for `RJCT`, 3 for `CANC`) | — |

The rules judge every report sent, the discarded ones too, so each class makes one rule fire; the
one exception is lateness, which only a report the PCM keeps can have. The portal's list of
rejection codes is longer than the Pix API's (`EnumRejectionReasonType`, 19 in 5.0.0); the PCM's
is the one judged. The properties of PaymentStatusRequest are copied in the job, and a test
compares them with the pinned `pcm.yml`.

### What the default rates show

With the default catalogue (about 25 % of the responses broken), some checks are inconclusive:

- **Balances.** A balance needs the account's whole history. The walk also asks for it in one
  page of 1000, and the rule uses the usable history with the largest pages. So one broken
  response, not one of five, makes it inconclusive. That brought inconclusive balances from 7 of
  9 to 3 of 9 on the default-rate test run.
- **Consents.** When the one read of a customer's consent fails the contract layer, every
  Accounts call with that consent is inconclusive.

These are limits of a layered pipeline, not errors. The [report](report.md) counts them apart
from detections and misses (strict and conditional recall).

## Tables

All in the Iceberg catalog `lake`, namespace `ofb`, partitioned by `run_id`. Each run replaces
its own partition (`overwritePartitions`), so a rerun does not duplicate rows. A column the
job adds to a table (the messages of `exchanges`, decision 57) is added to the existing table
first, null in its older partitions.

| Layer | Table | One row per |
|---|---|---|
| bronze | `exchanges` | exchange, as the validator logged it (`ts` as a timestamp) |
| bronze | `contract_results` | contract result |
| silver | `consent_reads` | consent read that passed the contract layer: `consent_id`, `consent_status`, `expiration_ts` |
| silver | `balances` | balances response: `account_id`, `available_amount` (decimal) |
| silver | `listing_pages` | page: `listing`, `page`, `page_size`, `has_next`, `total_records`, `total_pages`, `item_count`, booking window |
| silver | `listing_items` | item of a page: `item_id`, `credit_debit_type`, `payment_type`, `amount`, `transaction_date_time`, `tx_type`, `partie` (a transaction's counterpart), `branch_code`, `account_number` (an account's) |
| silver | `extension_items` | renewal in a history page that passed the contract layer: `consent_id`, `item_index`, `expiration_ts`, `previous_ts`, `request_ts` |
| silver | `renewals` | renewal answered 201: `consent_id`, `requested_ts` (from the walk's request body), `usable` (its response passed the contract layer) |
| bronze | `status_reports` | payment status report as sent: `sent_at`, `payment_id`, `payment_status`, `payment_type`, `status_reason_code`, `event_date_time`, `properties` |
| silver | `payment_status` | payment, either side: `client_type`, `creation_judged`, `reports`, `reported_types`, `reported_finals`, `observed_final`, `has_schd`, and the reports found late, discarded or with a missing or invalid reason |
| gold | `business_checks` | rule evaluated on an exchange, or on a payment for the `reporting.` rules: `rule`, `outcome` (`pass`, `finding`, `inconclusive`), `pointer`, `detail` |

Every table carries `run_id`, `walk_id`, `interaction_id` (the join key with the labels and the
contract results) and, where it applies, `seq` and `operation`. A finding's `pointer` is a JSON
pointer into the body, or `status` (consent not enforced). Amounts are `decimal(20,4)`.

## Running it

```bash
make jobs-test        # local Spark over runs exported in process (no cluster)
make business-rules   # the job over the proxy's current run (or RUN_ID=...), as a SparkApplication
```

`make jobs-test` first exports fifteen runs with the validator's test harness
(`services/validator/tests/export_runs.py`):

- `clean`;
- `default`;
- one per business class at rate 1;
- `payments`, the payment classes;
- `payment-status`, the eight payment status classes at 1/8 each over a walk of 12 customers
  (16 payments), with a seed that draws all eight (167).

It writes them to `jobs/tests/.runs/` with the object store's layout. The tests then run the
job's transformations with a local Spark on Python 3.10, the Spark image's Python. They need
Java 17. The fifteen runs go through one `build()` per session and each test takes its run's
rows (decision 60): Spark's cost here is planning, not rows.
