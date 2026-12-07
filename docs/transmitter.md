# Synthetic transmitter

`services/transmitter` plays an Open Finance Brasil data transmitter (the institution that
holds the customer's accounts) for Consents 3.3.1, Accounts 2.4.2 and Payments 5.0.0 (Pix). It is the clean baseline:
the defect proxy (item 2b) sits in front of it and breaks responses on purpose, and the
validators must tell the two apart. Decision 13 in [decisions.md](decisions.md) explains why it
replaces openapi-mock.

## Endpoints

| API | Endpoint | Status |
|---|---|---|
| Consents 3.3.1 | `POST /open-banking/consents/v3/consents` | implemented |
| | `GET /open-banking/consents/v3/consents/{consentId}` | implemented |
| | `DELETE /open-banking/consents/v3/consents/{consentId}` | implemented |
| | `POST .../consents/{consentId}/extends` | implemented (renewal) |
| | `GET .../consents/{consentId}/extensions` | implemented (renewal history) |
| Accounts 2.4.2 | `GET /open-banking/accounts/v2/accounts` | implemented (`accountType`, pagination) |
| | `GET .../accounts/{accountId}` | implemented |
| | `GET .../accounts/{accountId}/balances` | implemented |
| | `GET .../accounts/{accountId}/transactions` | implemented (12 months back, 12 ahead) |
| | `GET .../accounts/{accountId}/transactions-current` | implemented (7 days back, D-6) |
| | `GET .../accounts/{accountId}/overdraft-limits` | implemented (`{}` when the account has none) |
| Payments 5.0.0 | `POST /open-banking/payments/v5/consents` | implemented (Pix immediate and single scheduled, MANU and DICT) |
| | `GET .../consents/{consentId}` | implemented |
| | `GET .../consents/{consentId}/pix/payments` | implemented (`startDate`, `endDate`; each item the eleven fields its schema requires, nothing more, decision 72) |
| | `PATCH .../consents/{consentId}/pix/payments` | implemented (cancels the consent's scheduled payments) |
| | `POST .../pix/payments` | implemented (one payment per consent) |
| | `GET .../pix/payments/{paymentId}` | implemented |
| | `PATCH .../pix/payments/{paymentId}` | implemented (cancellation of a scheduled payment) |

Every response carries the caller's `x-fapi-interaction-id`; a missing or invalid one is a 400
with a freshly generated id, as the specs require. Responses also carry `x-v` with the API
version. Errors use the `errors[]` / `meta` envelope with `application/json; charset=utf-8`;
the Payments API signs its messages instead ([Payments](#payments)).

## Mock-only stand-ins

These are outside the specifications and replace parts that belong to later layers. Through the
mTLS gateway (`https://gateway.security.svc`) the transmitter is a FAPI-BR resource server
instead, and the first, second and last rows do not apply there ([security.md](security.md#the-transmitter-as-resource-server));
the contract validator's walk goes through the gateway with the real flows (stage 2b); the
stand-ins stay for the tests in process, the proxy's own calls and the limits' k6 load:

| Stand-in | Real Open Finance | Why |
|---|---|---|
| Accounts endpoints and the renewal (`POST .../extends`) take `Authorization: Bearer <consentId>` | A FAPI-BR access token (`authorization_code`) bound to the consent | The tests in process and the limits' k6 load, which measure the contract and the counting, not authentication (decision 50). |
| Consents endpoints accept any bearer token | A `client_credentials` token | Same. |
| `POST /mock/consents/{consentId}/authorise` (optional body `{"cpf": ...}`: the customer's, 403 if not the consent's; for a business consent, a representative of the company, and another representative's approval of an `AUTHORISED` one adds to its approvals) | The customer authenticates and approves at the transmitter | Keycloak calls it as it issues a customer's token for `consent:<id>`; the walk calls it directly. |
| `GET /mock/seed` | — | Lists the seeded customers and companies (representatives, approvers), consents and accounts so validators know what to call. |
| `GET /mock/payment-status-events` | The holder's own record of its payments | The changes of each payment to `SCHD`, `ACSC`, `RJCT` or `CANC` (type, reason, initiator's organisation, time in UTC), from which the defect proxy writes the PCM's payment status reports ([telemetry.md](telemetry.md#payment-status-reports)). |
| `GET /mock/keystore/{organisationId}/application.jwks` | The Directory's keystore | An organisation's public signing keys from `directory.json` (404 for an unknown one): where the conformance suite's payments flavour fetches the transmitter's keys ([security.md](security.md#payments-backlog-item-21-stage-4)). |
| `GET /healthz` | — | Readiness probe, with an id of the instance (a fresh pod tells itself apart). |
| `x-mock-client-org-id` request header | The `organizationId` of the caller's certificate | The origin and receiver of the [limits](#limits), and the organisation that signs a Payments request and receives the response; without it, the fixed receiver id the telemetry uses. |
| `POST .../pix/payments` takes `Authorization: Bearer <consentId>` (the payment consent) | The customer's `authorization_code` token with `consent:<id>` | As for the accounts endpoints. |
| `directory.json`: organisationId to its public signing keys | The Directory's JWKS of each organisation | Made by the PKI of `services/security`; no Directory in the cluster (decision 54). |

A consent covers every account of its customer, or of its company for a business consent (no
account selection at authorisation).

## Consent lifecycle

| From | Event | To | `rejection` |
|---|---|---|---|
| — | `POST /consents` | `AWAITING_AUTHORISATION` | |
| `AWAITING_AUTHORISATION` | mock authorise | `AUTHORISED` | |
| `AWAITING_AUTHORISATION` | 60 minutes without approval | `REJECTED` | `ASPSP`, `CONSENT_EXPIRED` |
| `AWAITING_AUTHORISATION` | `DELETE` | `REJECTED` | `USER`, `CUSTOMER_MANUALLY_REJECTED` |
| `AUTHORISED` | `DELETE` | `REJECTED` | `USER`, `CUSTOMER_MANUALLY_REVOKED` |
| `AUTHORISED` | `expirationDateTime` passes | `REJECTED` | `ASPSP`, `CONSENT_MAX_DATE_REACHED` |
| `REJECTED` | `DELETE` | 422 `CONSENTIMENTO_EM_STATUS_REJEITADO` | |
| `AUTHORISED` | `POST .../extends` | `AUTHORISED`, with the new `expirationDateTime` (or none: indeterminate) | |
| `AWAITING_AUTHORISATION`, `REJECTED` | `POST .../extends` | 422 `ESTADO_CONSENTIMENTO_INVALIDO` | |

The time-based transitions are applied when the consent is read. `expirationDateTime` must be
in the future and at most 12 months ahead (422 `DATA_EXPIRACAO_INVALIDA`); it may be omitted.
Permissions must be known and not repeated (otherwise 400).

### Permission groups

A consent request asks for whole groups of permissions (`transmitter/permissions.py`; Consents
3.3.1 and the portal page "Orientações - [DC] Consentimento", 219480491, version 31 of
2026-11-26; decision 53). Every 422 that applies is returned, in this order:

| Code | When |
|---|---|
| `PERMISSAO_PF_PJ_EM_CONJUNTO` | PF registration permissions (`CUSTOMERS_PERSONAL_*`) with PJ ones (`CUSTOMERS_BUSINESS_*`) |
| `INFORMACOES_PJ_NAO_INFORMADAS` | PJ registration permissions without `businessEntity` |
| `PERMISSOES_PJ_INCORRETAS` | `businessEntity` with PF registration permissions |
| `COMBINACAO_PERMISSOES_INCORRETA` | permissions that are not exactly a union of the table's groups (`ACCOUNTS_READ` with `RESOURCES_READ` alone, for example) |
| `SEM_PERMISSOES_FUNCIONAIS_RESTANTES` | (only when none of the above applies) nothing but `RESOURCES_READ` left once the groups not offered are removed |
| `DATA_EXPIRACAO_INVALIDA` | the expiration, as above |

The transmitter offers accounts and registration data (PF and PJ) among the products whose
resources are chosen one by one; credit cards it does not, so their groups are removed from the
permissions it grants (a request of cards alone is the 422 above). Credit operations,
investments and exchange are chosen by grouping, so their groups are kept, though the
transmitter offers none of them. Our readings where the sources are silent: every applicable
error is returned (the spec allows up to 13), a missing permission of the credit operations or
investments group makes the combination incorrect, and the seeded consents stand for consents
of before the rules (`-no-balances` is not a whole group).

### Business customers and multiple approvers

A consent with `businessEntity` (a CNPJ) covers the accounts of that company. It is approved by
a representative of the company (the mock authorise with another CPF is 403, and so is any CPF
for a company the transmitter does not hold) and is `AUTHORISED` with the first approval. An
account of a company with multiple approvers needs a second representative's approval (portal,
"Orientações - [DC] Contas", 1739096252): until then it is left out of `GET /accounts` and its
endpoints answer 403 `STATUS_RESOURCE_PENDING_AUTHORISATION`, while the company's other
accounts are shared at once. The API Resources, where a receiver would see the account as
`PENDING_AUTHORISATION`, is not implemented.

A renewal (`POST .../extends`) needs the customer's `authorization_code` token for the consent
(on the stand-in path the consent itself as the bearer; otherwise 401), the `x-fapi-customer-ip-address` and
`x-customer-user-agent` headers (otherwise 400), and the customer who created the consent as
`loggedUser` (otherwise 403). The new `expirationDateTime` must be later than the current one
and at most 12 months ahead (422 `DATA_EXPIRACAO_INVALIDA`); without it, the consent becomes
indeterminate. Each renewal is recorded: `GET .../extensions` lists them newest first, each
with its `expirationDateTime`, the `previousExpirationDateTime` it replaced, `requestDateTime`,
the logged user and the two headers.

A business consent may be renewed by any representative of the company (otherwise 403), and a
`businessEntity` in the renewal must be the consent's (otherwise 403). The consent of a company
with multiple approvers cannot be renewed without a redirect: 422 `DEPENDE_MULTIPLA_ALCADA`,
checked after the state (`ESTADO_CONSENTIMENTO_INVALIDO`) and before the date.

The accounts endpoints answer only for an `AUTHORISED` consent (otherwise 401), with the
permission the endpoint needs (otherwise 403), for accounts of the consent's customer or company
(otherwise 404) and not pending approvals (otherwise 403 `STATUS_RESOURCE_PENDING_AUTHORISATION`).

## Payments

`transmitter/payments_api.py` serves the Payments API 5.0.0 (decision 54) over the state machines
of `transmitter/payments.py`, whose docstring has every rule; the sources are the specification
and the portal's pages of v5.0.0 ("Máquina de Estados", "Escopo", "Validação de informações no
DICT") and the common ones ("[SV] Como Assinar o Payload", "[SV] Idempotência", "[SV]
Assinatura de Mensagem vs Idempotência").

**Signed messages** (`transmitter/jws.py`). Every request body and every successful or 422
response is a JWS (`application/jwt`): PS256, `kid`, `typ` JWT, with the claims `aud`, `iss`,
`jti` and `iat` around `data`. A request is signed by the caller's organisation (its
certificate's OU through the gateway, else `x-mock-client-org-id`) for the URL it calls: the
host it reached or one of `TRANSMITTER_PAYMENT_AUDIENCES` (the gateway's two doors). A signature
that does not verify with a key of that organisation in the directory is a 400 `BAD_SIGNATURE`;
claims that do not hold are a 403 `INVALID_CLIENT`: `iss` not the caller's, `aud` not the
endpoint, `iat` more than 60 seconds off, `jti` not a version 4 UUID or used again by the client
within 24 hours. The responses are signed by the transmitter's own key (`transmitter-msg`, of its
organisationId) for the caller's organisation. The other errors are the JSON `ResponseError`.

**Idempotency.** `x-idempotency-key` is required on the POSTs and PATCHes (400 without it). Per
endpoint and client, for 24 hours: the same key with the same `data` gets the first answer again,
with the resource as it is now; with other `data`, 422 `ERRO_IDEMPOTENCIA`. A consent keeps its
key on the 201; a payment and a cancellation on the 201 or 200 and on the 422.

**The consent.** `POST /consents` takes a client_credentials token with scope `payments`. It
checks the message only, never the customer or the account (the specification's validations,
1.1): the formats (422 `PARAMETRO_NAO_INFORMADO` or `PARAMETRO_INVALIDO`), the instrument (QR
codes, `INIC` and the automatic ones are 422 `FORMA_PAGAMENTO_INVALIDA`, and so is any schedule
but `single`), `proxy` with `DICT` and only then (`DETALHE_PAGAMENTO_INVALIDO`), the date (today
in Brasília for an immediate payment, tomorrow to 730 days for a scheduled one,
`DATA_PAGAMENTO_INVALIDA`) and `purpose` (`PROPOSITO_INVALIDO`). It is created
`AWAITING_AUTHORISATION` for 5 minutes, then `REJECTED` `TEMPO_EXPIRADO_AUTORIZACAO`.

The customer's approval (the mock authorise, as Keycloak's mapper calls it for `consent:<id>`)
chooses the debtor account: the one the consent names, else the customer's (or company's) first
checking account. It is then `AUTHORISED` for 60 minutes (`REJECTED` `TEMPO_EXPIRADO_CONSUMO`
past them); another customer's approval rejects it `AUTENTICACAO_DIVERGENTE`, a debtor account not
the holder's `CONTA_NAO_PERMITE_PAGAMENTO`, the creditor's own account
`CONTAS_ORIGEM_DESTINO_IGUAIS`. A company with multiple approvers: the first representative's
approval makes it `PARTIALLY_ACCEPTED`, the second's `AUTHORISED`; the approvals must be in by
23:59 Brasília of the payment's day (of the day before for a scheduled one), else `REJECTED`
`NAO_INFORMADO`.

**The payment.** `POST /pix/payments` takes the customer's token for the consent. Under a
`PARTIALLY_ACCEPTED` consent it is 422 `CONSENTIMENTO_PENDENTE_AUTORIZACAO`, the consent left as
it was; under any other state but `AUTHORISED`, `CONSENTIMENTO_INVALIDO`. Its amount, currency,
instrument, creditor account and `proxy` must be the consent's (`PAGAMENTO_DIVERGENTE_CONSENTIMENTO`),
and its `endToEndId`, whose `yyyyMMddHHmm` is UTC, the payment's moment (`PARAMETRO_INVALIDO`):
within 12 hours of the processing for an immediate Pix, the scheduled date (at 15:00 UTC, the
holder's window being that day in Brasília) for a scheduled one, and never a day that does not
exist ("Data de liquidação inválida"). Until v3.1.0 the transmitter compared the date with the day
in Brasília, so from 21:00 to midnight in Brasília it refused an immediate Pix stamped with its
submission, as the spec asks. A 201 or one of these 422s consumes the consent (`CONSUMED`).

It is settled by the clock in steps of `TRANSMITTER_SETTLEMENT_SECONDS` (2 by default): `RCVD`
on creation; a step later `ACCP` if the debtor account's available balance, less the payments it
has accepted and not settled, covers it, else `RJCT` `SALDO_INSUFICIENTE`; another step later
`ACSC`, when a `TRANSACAO_EFETIVADA` `PIX` debit is added to the account, with the creditor as
the counterparty (`partie*`). The Accounts API then shows the payment: the balance is lower by its
amount and the debit is among the transactions, so the dataset's invariants still hold. A
scheduled payment is `SCHD` a step after creation and is settled the same way on its date; until
22:00 Brasília of the day before, `PATCH /pix/payments/{id}` (or the consent's PATCH, for all of
them) cancels it: `CANC`, `CANCELADO_AGENDAMENTO`. A payment in any other state cannot be
cancelled (422 `PAGAMENTO_NAO_PERMITE_CANCELAMENTO`). The queries and the cancellations take a
client_credentials token with `payments`; through the gateway a client sees only the payment
consents it created (403).

## Limits

The transmitter applies both limits of the Manual de APIs (IN 615, 5.1.1 and 5.2) at the
minimums of [operational.md](operational.md), in `transmitter/limits.py`:

| Limit | Counted per | Past it | Not counted |
|---|---|---|---|
| Traffic (TPM) | endpoint, origin, calendar minute (UTC) | 429 `LIMITE_TRAFEGO_EXCEDIDO` | the 429s themselves |
| Monthly | month (Brasília), endpoint, object (the consent for `GET /accounts`, the account below it), customer, receiver | 423 `LIMITE_OPERACIONAL_EXCEDIDO` | non-2XX; pages after the first (never refused either) |

The traffic limit is checked first; Consents have neither. Only an `AUTHORISED` consent is
counted for the month (the others get 401 anyway). `TRANSMITTER_LIMITS` raises limits, as JSON
such as `{"GET /accounts": {"tpm": 1200, "monthly": 10}}`; a value below the minimum, or a
limit on Consents, stops the transmitter at start. Two requests of the same key that pass the
check together may both be served: a limit may let more through, never fewer. The counters
live in memory, like the consents. The alta TPM by active consents (`alta_tpm`) is there and
tested, but every run stays in its first band (2500).

## Dataset

`TRANSMITTER_SEED` (default 42), `TRANSMITTER_CUSTOMERS` (default 5) and `TRANSMITTER_COMPANIES`
(default 3) fix the dataset; the dates are relative to the day the transmitter starts. The same seed and day always give the
same customers, accounts and transactions. Consents created at run time live in memory, so the
Deployment has one replica and a restart forgets them.

Each customer has one to three accounts (always one `CONTA_DEPOSITO_A_VISTA`). Seeded consents
(listed by `/mock/seed`):

| Consent | Customer | State |
|---|---|---|
| `urn:transmitter:seed-<n>-authorised` | each customer *n* | `AUTHORISED`, all accounts permissions, about a year left |
| `urn:transmitter:seed-<n>-expired` | each customer *n* | `AUTHORISED` until 35 days ago, so read as `REJECTED` (`CONSENT_MAX_DATE_REACHED`) |
| `urn:transmitter:seed-<n>-revoked` | each customer *n* | `REJECTED` (`CUSTOMER_MANUALLY_REVOKED`) |
| `urn:transmitter:seed-<n>-no-balances` | each customer *n* | `AUTHORISED` with `ACCOUNTS_READ` and `RESOURCES_READ` only |
| `urn:transmitter:seed-<n>-awaiting` | each customer *n* | `AWAITING_AUTHORISATION` (rejected 60 minutes after start) |

`/mock/seed` lists each customer's consents in this order, the authorised one first.

The companies come from a random stream of their own, so the customers' dataset is the same with
or without them. Each company has two representatives (people who are not personal customers,
with valid CPFs) and two or three accounts held by its CNPJ. Every third company, the first
among them, has a single approval; the others have multiple approvers, and their accounts but
the first need two approvals (`approvals` in `/mock/seed`).

| Consent | Company | State |
|---|---|---|
| `urn:transmitter:seed-pj-<n>-authorised` | each company *n* | `AUTHORISED` by its first representative, all accounts permissions, about a year left; with multiple approvers, the accounts but the first are pending |
| `urn:transmitter:seed-pj-<n>-awaiting` | each company *n* | `AWAITING_AUTHORISATION` |

### Invariants

The business-rule layer (item 4) can rely on these, and the defect proxy breaks them on purpose.
`services/transmitter/tests/test_baseline.py` checks them through the API:

- Every account was opened within the last 12 months, so its whole history fits the
  `/transactions` window, starting with the opening deposit.
- `balances.availableAmount` equals the signed sum (credits minus debits) of the account's
  `TRANSACAO_EFETIVADA` transactions. The running balance never goes below zero.
- `LANCAMENTO_FUTURO` transactions are dated in the future and do not count in the balance.
- `transactionId` is unique and stable; `/transactions-current` returns a subset of `/transactions`.
- `GET /accounts` lists exactly the customer's accounts, and each one answers on `/accounts/{accountId}`.
- `blockedAmount` and `automaticallyInvestedAmount` are zero; overdraft limits exist only for
  `CONTA_DEPOSITO_A_VISTA` and are unused.
- CPFs and CNPJs carry valid check digits; amounts are in `BRL` with two decimals.
- A renewed consent reads with the expiration its last renewal set. Its renewal history is newest
  first, each renewal's `previousExpirationDateTime` is the `expirationDateTime` of the one
  before it, and the newest one's `expirationDateTime` is the consent's.

## Tests

`make transmitter-test` runs the transmitter in process and validates every request and response
against the pinned specs with openapi-core (status, headers, content type, body). It covers the
seeded resources (all pages), the consent lifecycle, the error paths (400, 401, 403, 404, 422)
and the invariants above. One test lowers the currency to `brl` and expects the validation to
fail, so the harness is known to catch an out-of-spec response.

`tests/test_consent_rules.py` checks the permission groups (each code, the order, what is
granted, the conformance suite's own request), the companies, the pending accounts until a second
approval and the business renewals.

`tests/test_payments.py` checks the Payments API: the signatures and each claim, the jti used
once, idempotency, every refusal of a consent, the consent's expirations and approvals, the
settlement into the account's balance and transactions, the rejection for balance, the divergent
payment, the cancellations and the business customers with multiple approvers.
`tests/test_payments_gateway.py` runs the flow through the gateway: the certificate's
organisation signs, the scopes, a client's own consents only. The client of the tests signs the
requests and verifies the responses' signature, `iss` and `aud` before validating their messages
against the specification, read with `application/jwt` as JSON (openapi-core does not decode
JWTs).

`tests/test_limits.py` checks the limits: the table against the requirements, the minute, the
month and its turn at midnight in Brasília, what is not counted, and the overrides.

openapi-core does not check the `openIdConnect` security scheme; security is a later layer.
None of the pinned schemas sets `additionalProperties: false`, so an undeclared extra field
passes schema validation: the defect catalogue has to account for that.
