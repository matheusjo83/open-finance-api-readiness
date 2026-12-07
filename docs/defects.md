# Defect proxy and catalogue

`services/proxy` sits between the validators and the [synthetic transmitter](transmitter.md):
`http://proxy.ofb.svc` forwards every request to `http://transmitter.ofb.svc` and may break the
response with one catalogued defect. It writes a label for every Open Finance exchange, clean or
not, so precision and recall can be computed per class and per layer (item 5).

## Catalogue

Contract defects break the pinned specification. Business defects keep the response valid
against the specification and break one of the transmitter's
[invariants](transmitter.md#invariants), so each layer is measured on its own.
`services/proxy/tests/test_proxy.py` checks both halves for every class.

| Class | Layer | Applies to | What changes | Default rate |
|---|---|---|---|---|
| `missing-required-field` | contract | 2xx with a body (not overdraft-limits) | A required field of `data` (or of one list item) is removed | 0.05 |
| `invalid-format` | contract | 2xx with an amount or a `*DateTime` under `data` | `"123.45"` becomes `"123,45"` or `"123.4"`; `2026-11-16T10:00:00Z` becomes `2026-11-16 10:00:00` | 0.05 |
| `missing-interaction-id` | contract | every response of the data APIs (Consents, Accounts) | The `x-fapi-interaction-id` response header is dropped | 0.05 |
| `undeclared-field` | contract | 2xx with a body | `internalReference` is added to `data` or to one item | 0.05 |
| `inconsistent-balance` | business | balances | `availableAmount` shifted by ±0.01 to ±499.99 | 0.05 |
| `broken-pagination` | business | accounts list, transactions | One of: last item replaced by a copy of the first; `links.next` removed while more pages exist; `meta.totalRecords` increased | 0.05 |
| `consent-not-enforced` | business | accounts endpoints answering 401 for a seeded expired, revoked or awaiting consent | The 401 is replaced by the 200 the customer's authorised consent gets (through the gateway, with the last token the proxy saw served for that consent: the walk uses it first) | 0.5 |
| `transaction-outside-window` | business | transactions with at least one item | One `transactionDateTime` moved 1 to 30 days before or after the requested window | 0.05 |
| `broken-extension-history` | business | renewal histories with at least two renewals | One of: the list reversed (oldest first); a `previousExpirationDateTime` other than the oldest one's moved 1 to 30 days | 0.05 |
| `extension-not-reflected` | business | consent reads of a renewed consent (the proxy asks the transmitter for its history) | `expirationDateTime` set back to the one before the last renewal | 0.05 |
| `permission-rule-ignored` | business | consent creations refused (422) by a permission group or business-customer rule | Replaced by a 201 of a consent awaiting authorisation with the permissions asked for | 0.2 |
| `wrong-permission-error` | business | the same refusals | One group code replaced by another one the request does not break (`other-code`) or by `ERRO_NAO_MAPEADO` (`unmapped`) | 0.2 |
| `permissions-not-trimmed` | business | consent creations (201) | The permissions of a product not offered granted anyway (`kept-not-offered`: the credit cards asked for), or a grouped product removed (`dropped-grouped`: credit operations, investments, exchange) | 0.2 |
| `pending-resource-served` | business | an account's detail or balances refused with 403 `STATUS_RESOURCE_PENDING_AUTHORISATION` | Replaced by a 200 with made-up data of the account | 0.2 |
| `multiple-approval-ignored` | business | renewals refused with 422 `DEPENDE_MULTIPLA_ALCADA` | Replaced by a 201 of the consent (the transmitter's read) with the expiration asked for | 0.2 |

Two of the contract defects are not caught by validating against the schema alone, and the
measurement should show it:

- `undeclared-field`: no schema in the pinned specs sets `additionalProperties: false`, so an
  extra field is valid. Only a stricter contract check (fields not in the schema) finds it.
- `missing-interaction-id` on Consents: the Consents 3.3.1 spec does not mark the response
  header as required (Accounts 2.4.2 does), although its description says the transmitter must
  echo it. On Consents, and on Accounts error responses, only an explicit echo rule finds it
  ([spec-findings.md](spec-findings.md)).

The contract validator ([validator.md](validator.md)) has both rules.

`consent-not-enforced` has a higher rate because it only applies to the few calls made with a
non-authorised consent. The two renewal classes come last in the catalogue, so adding them left
the other classes' bands of the draw, and so their decisions, as they were.

The five classes of the consent rules (decision 53) come after them and apply only to responses
the walk had none of before (a refusal of the groups, a trimmed grant, a pending account, a
renewal refused for multiple approvers), so the earlier draws stay as they were too. Their
rate is 0.2: they apply to few exchanges of the walk (a few dozen creations, the pending
accounts, a renewal per company), and the rates of the classes that can apply to one route
still add up to at most 1 (the balances: 0.2 of the contract classes, `inconsistent-balance`,
`consent-not-enforced` and this, 0.95). They need the request's body (the permissions asked
for) and, for the renewal, the consent as the transmitter has it, which the proxy reads on the
stand-in path.

## Payment classes

The Payments API's responses are signed messages (decision 54): a JWS whose payload carries
the claims `aud`, `iss`, `jti` and `iat` around the message. The proxy reads the payload without
checking it, and a class that changes the message signs it again with the transmitter's own key
(`TRANSMITTER_SIGNING_KEY`, the PKI's `transmitter-signing.jwks.json`, in the Secret
`proxy-security` that `make auth-deploy` writes). So a business class is a well-signed message
valid against the specification, and only the three contract classes break the signature.
Without the key, no payment class applies (`services/proxy/src/defect_proxy/payment_defects.py`,
decision 56). Their business rules are the [payment rules](business-rules.md#payments)
(decision 57).

| Class | Layer | Applies to | What changes | Variants |
|---|---|---|---|---|
| `bad-signature` | contract | every signed response | The signature does not verify: rule `signature.valid` | `corrupted` (a character of the signature changed), `other-key` (another key, same `kid`), `unknown-kid`, `alg-none` (no signature) |
| `wrong-claims` | contract | every signed response | One claim does not hold: rule `signature.claims` | `aud`, `iss` (another organisation), `iat` (an hour earlier), `jti` (one the proxy already served) |
| `unsigned-response` | contract | every signed response | The message as plain JSON, `application/json`: rule `signature.present` | `json` |
| `idempotency-ignored` | business | a `POST /pix/payments` sent again with a key the proxy answered 201 | Answered as a new payment: another `paymentId`, `RCVD`, now | `new-payment` |
| `idempotency-conflict-accepted` | business | 422 `ERRO_IDEMPOTENCIA` of a payment | A 201 of a payment received, built from the request's message and the consent the proxy saw served (its `debtorAccount`) | `accepted` |
| `payment-diverges-accepted` | business | 422 `PAGAMENTO_DIVERGENTE_CONSENTIMENTO` | The same 201 (with the request's diverging amount) | `accepted` |
| `pending-approval-paid` | business | 422 `CONSENTIMENTO_PENDENTE_AUTORIZACAO` (a consent `PARTIALLY_ACCEPTED`) | The same 201 | `accepted` |
| `consent-not-consumed` | business | a payment consent read `CONSUMED` | Read as `AUTHORISED` | `authorised` |
| `status-regression` | business | a payment read after a later status was served | A status before the last one served | `poll-back` (`RCVD` after `ACCP`, `ACCP` after `ACSC`), `after-cancel` (`SCHD` after the cancellation's `CANC`) |
| `cancellation-wrongly-accepted` | business | 422 `PAGAMENTO_NAO_PERMITE_CANCELAMENTO` | The payment's last read with `CANC` and its `cancellation` (200), or the consent's 202 | `payment`, `consent` |
| `settlement-not-reflected` | business | the Accounts responses of a settled payment's debtor account | Balances: `availableAmount` plus the payment's amount. Transactions: the payment's `PIX` debit left out. The two agree, so it is not an `inconsistent-balance` | `balance`, `history` |

`settlement-not-reflected` is not drawn on an exchange of its own. It is drawn when a payment is
first served as settled (`ACSC`), with the key of that read and the class name, and from then on
every balances or transactions response of the debtor's account is changed and labelled. The
proxy finds the account by the branch and number the accounts listing served earlier in the
walk; one it never saw listed is left alone.

Default rates (decision 57). The contract classes apply to every signed response, about a
hundred per walk: 0.02 each. Five business classes apply to one or two exchanges of the walk's
catalogue: 0.5 each (`idempotency-ignored`, `idempotency-conflict-accepted`,
`payment-diverges-accepted`, `pending-approval-paid`, `cancellation-wrongly-accepted`; the
consent-level and the payment-level cancellation are one class). Three apply once per customer
or more: `consent-not-consumed`, `status-regression` and `settlement-not-reflected`, 0.2 each.
The four classes of `POST /pix/payments` never apply to the same response (the repeat of a key
answered 201, and three refusals by their code): they are one exclusive group (`Defect.exclusive`),
which the check of the rates counts once, at its highest rate, so `payments.create` adds up to
0.06 + 0.5.

What the classes need, the proxy remembers as it serves, in its run: the statuses served per
payment, the last payment and payment consent served, the idempotency keys answered 201, the
`jti` served, the accounts listed and the hidden settlements. It asks the transmitter for
nothing: an extra call would count against the Accounts limits (decision 45).

## Reporting classes

Eight classes of the payment status reports the transmitter owes as the holder
([telemetry.md](telemetry.md#payment-status-reports); v3.1.0), drawn by the proxy when it writes
them (`status_reports.py`), one draw per payment, keyed on the seed and the payment's order in the
run (the time of its first event, and at the same instant the order the payments were created:
their ids are random). The unit is the payment: its label has `route` `payment-status`,
`interaction_id` `payment-status:<paymentId>` and `defect_layer` `reporting`. Default rate 0.12
each, 0.96 in all (decision 61); the [business-rules job](business-rules.md#payment-status-reports)
judges them.

| Class | Applies to | What it does | Portal |
|---|---|---|---|
| `status-report-missing` | every payment but those `schd-missing` applies to | sends none of its reports | 2084667493: paymentId not found |
| `payment-type-mismatch` | every payment | another `paymentType` in its reports | 2084667493: paymentType different |
| `final-status-mismatch` | a payment with a final state | `ACSC` becomes `RJCT` (with a valid reason), `RJCT` or `CANC` becomes `ACSC` (without one) | 2084667493: last state inconsistent |
| `reason-missing` | an `RJCT` or a `CANC` | its `statusReasonCode` absent or empty | 2084667493: no reason |
| `schd-missing` | a scheduled payment neither rejected nor cancelled | its `SCHD` not sent (for one left `SCHD`, its only report: nothing is sent, and this class, the more specific, takes it) | 2084667493: no SCHD |
| `status-report-late` | every payment | one report sent 1 to 240 minutes after 08:00 in Brasília of the day after its event | 1215954945: deadline |
| `status-report-discarded` | every payment | one report with an `eventDateTime` 8 days before the sending or 10 minutes after it, or a property outside the contract (`_storageId`) | 2253488217: discard |
| `invalid-reason-code` | an `RJCT` or a `CANC` | its reason a code of the other status, or of none | 2084667477: reason invalid |

Each keeps the other checks true, so one class makes one check fail. The classes add up to at
most 1 (`DEFECT_RATES`, checked apart from the response classes).

## Limit classes

The operational layer's live defects, off in the walk's proxy and on in a proxy of their own,
`proxy-limits` (`http://proxy-limits.ofb.svc`, every other class at 0), which the load tool calls ([limits.md](limits.md))
(`services/proxy/src/defect_proxy/limits.py`). A transmitter may apply the
[limits](transmitter.md#limits) or not, never below the minimums: these classes refuse too early,
or where no limit applies.

| Class | Applies to | From which request on | Status |
|---|---|---|---|
| `early-traffic-limit` | Accounts endpoints | `random`: the k-th of a minute, k below the TPM; `off-by-one`: the TPM-th (it must be the one after) | 429 |
| `early-operational-limit` | Accounts endpoints | Successes of first pages: `random`, the k-th, k below the monthly minimum; `off-by-one`, the minimum-th; `counts-pagination`, once the 2XX counted with the later pages reach the minimum; `counts-errors`, once the first pages counted whatever their status reach it | 423 |
| `limit-not-applicable` | Consents endpoints | The k-th of a minute, k from 1 to 20 | `429` or `423` |

They are drawn per **test case**, one origin (`x-mock-client-org-id`) on one endpoint, not per
response: the load tool repeats the same request, so a draw per request would be all or nothing.
One uniform draw from the seed, the origin and the route walks the applicable limit classes in
this order; a second one with the class picks the variant and k. A drawn case keeps counters in
the proxy (one replica) and refuses every request from the one named on (the rest of the minute,
or of the month), with the error envelope the transmitter uses. A `counts-*` case refuses nothing
unless the traffic paginates or fails before the transmitter's own limit; then no exchange carries
the class and the case is not a positive. The refusals are valid against the specs, Consents
included (429 is declared there, 423 falls under `default`): only the operational layer can
notice them. The two groups (response classes, limit classes) are separate draws, so each adds up
to at most 1; an exchange refused by a limit class gets no response defect.

## Selection

The decision depends only on the seed (`DEFECT_SEED`) and the request: method, path, sorted query,
the consent (of the bearer token's `consent:<id>`; on the stand-in path the bearer itself) and,
from the second time the same request comes in the proxy's run, its occurrence. The token itself
and the interaction id are left out: a JWT is new on every login, so the same walk draws the same
in every run, and the validators cannot influence it. The occurrence keeps a repeated request a
draw of its own (the walk's second read of a consent, decision 33; decision 50). One uniform draw from a SHA-256 of that key walks the applicable
classes in catalogue order, adding up their rates. At most one defect per response, and each
class is picked with probability equal to its rate where it applies. The rates of the classes
that can apply to the same route must add up to at most 1 (each class names its routes; the
contract classes apply to all). A second hash, with the class name added, picks the field or variant.

On the Payments API the key is the method, the route and the route's occurrence in the run
instead (decision 56): its consents and payments get new ids in every run, so a key with the
path would draw differently each time, while the walk calls the routes in the same order.

`DEFECT_RATES` overrides rates as JSON, for example `{"invalid-format": 0.1, "consent-not-enforced": 0}`.

## Labels

Each Open Finance exchange (`/open-banking/*`), and each payment of the payment status
reports ([reporting classes](#reporting-classes)), becomes one JSON line in
`s3://lakehouse/labels/run=<run_id>/part-NNNNN-<pod>.jsonl`. The `/mock/*` calls pass through
unlabelled. The proxy writes a part every 5 seconds (`LABELS_FLUSH_SECONDS`), every 500 records,
on `POST /_proxy/flush` and at shutdown. A failed write keeps the records for the next one.

| Field | Meaning |
|---|---|
| `run_id` | `RUN_ID`, or `<UTC start time>-<8 hex>` when not set; `GET /_proxy/run` returns it |
| `ts` | When the proxy answered (UTC, milliseconds) |
| `interaction_id` | The `x-fapi-interaction-id` the client sent: the join key with the validators' results |
| `method`, `path`, `route`, `query`, `consent` | The request (`route` such as `accounts.balances`; `consent` is the token's consent, none for a client credentials token) |
| `origin` | The organisation of the caller's certificate (through the gateway), else its `x-mock-client-org-id`, else the fixed receiver id |
| `upstream_status`, `status` | What the transmitter answered and what the client got |
| `seed` | `DEFECT_SEED` |
| `defect_class`, `defect_layer` | The class and its layer, or null for a clean response |
| `defect_variant`, `defect_target`, `defect_detail` | How it was broken: the variant, a JSON pointer (or `header:<name>`, `status`) and a before/after note |

## The revocation scenario's mode and `revocation-lag`

For the revocation scenario (decision 73, [revocation.md](revocation.md)), `POST /_proxy/scenario`
puts the proxy in the scenario's mode, and `DELETE` puts it back to the run and settings it had,
with no restart:

- every drawn class is off (`consent-not-enforced` would serve the revoked consent at its rate);
- the labels and PCM reports go to `<run>-revocation`;
- the body's `revocation_lag` sets the timed class `revocation-lag`. It is business, not drawn,
  and off unless set. For `lag` seconds after a `DELETE /consents/{id}` answered 204, a refused
  (401) Accounts request with that consent's token is answered with the last 2XX the proxy served
  for the same method, path, query and consent, with the request's own interaction id (variant
  `lagging`). With `reopen_at` and `reopen_for`, it does the same again in that window after the
  204 (variant `reopened`). The value is seconds (`7`) or JSON
  (`{"lag": 1, "reopen_at": 7, "reopen_for": 1}`).

`GET /_proxy/run` shows `scenario` (its run and the run it interrupted) and `revocation_lag`.

## Settings

| Variable | Default | |
|---|---|---|
| `UPSTREAM` | `http://transmitter.ofb.svc` | The transmitter |
| `DEFECT_SEED` | `218` | Seed of the selection (the CI run's; decision 57) |
| `DEFECT_RATES` | the defaults above | JSON overrides; `off`: every class at 0 |
| `RUN_ID` | generated | Label prefix |
| `S3_ENDPOINT`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, `LABELS_BUCKET`, `AWS_REGION` | SeaweedFS, `lakehouse` | Label store (`labels-credentials` Secret) |
| `LABELS_FLUSH_SECONDS` | `5` | Write interval |
| `TRANSMITTER_SIGNING_KEY` | `/security/transmitter-signing.jwks.json` | The transmitter's signing key (Secret `proxy-security`), for the payment classes |

The proxy also writes the server's PCM report of every exchange, next to the labels
(`s3://lakehouse/pcm/server/run=<run_id>/`, [telemetry.md](telemetry.md)).

The proxy forwards the caller's `Host`, so the links the transmitter builds (`self`, `next`, …)
point back at the proxy and pagination stays behind it.

## Tests and checks

- `make proxy-test` runs the proxy over the real transmitter, in process, with an in-memory label
  store. It checks that:
  - the proxy is byte-for-byte transparent with all rates at zero;
  - every class does what the table says;
  - decisions repeat for the same seed and change with another one;
  - the rates hold over 20,000 draws;
  - each limit class and variant refuses from the request it names, per test case, and its
    refusals keep the specs (`tests/test_limits.py`);
  - the label sink survives a failed write;
  - the payment classes' draw key, rates, memory and the cases the walk in process does not
    reach (`tests/test_payment_defects.py`). The validator's tests run each payment class over
    the whole walk: each contract class found by its signature rule, each business class
    passing the contract.
- `make proxy-smoke` walks the seeded resources through the proxy in the cluster and reads the
  labels back from SeaweedFS. Every call must have its label (by interaction id), and at least
  one call must carry a defect.
