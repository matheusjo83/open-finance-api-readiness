# Telemetry

Both sides of every Open Finance exchange report it as they would to the PCM (Plataforma de
Coleta de Métricas): the contract validator as the client (the receiving institution) and the
defect proxy as the server (the transmitting institution's gateway). The reports are what the
operational metrics are computed from (backlog items 15 and 16): response time, availability,
overload and reporting ([operational.md](operational.md)).

## Where

| Side | Written by | Object |
|---|---|---|
| CLIENT | contract validator, with its results | `s3://lakehouse/pcm/client/run=<run_id>/part-NNNNN-<walk_id>.jsonl` |
| SERVER | defect proxy, with its labels | `s3://lakehouse/pcm/server/run=<run_id>/part-NNNNN-<pod>.jsonl` |
| SERVER, payment status | defect proxy, from the transmitter's record ([below](#payment-status-reports)) | `s3://lakehouse/pcm/payment-status/run=<run_id>/part-NNNNN-<pod>.jsonl` |

Each line is `{"run_id", "sent_at", "report"}` (the client adds `walk_id`). `report` is the body
the PCM would receive, valid against its OpenAPI file but for the cases below; `sent_at` is when
it was handed to the store, for the reporting deadlines (08:00 of the next day, 7 days).

The PCM pairs the two reports of an exchange by `fapiInteractionId` and then compares
`clientOrgId`, `serverOrgId`, `statusCode`, `httpMethod` and `endpoint`: the same five fields
make a report `PAIRED` or `PAIRED_INCONSISTENT`. `make telemetry-smoke` pairs a run's reports in
the cluster. In CI every client report is paired. The server also has reports of calls nobody
reported as a client (`make proxy-smoke`): the PCM would mark them `UNPAIRED`.

## What is measured

- **Client**: from just before the request to the last byte of the response, before any
  processing (Manual de APIs 5.3.2 V). The walk times the call; the HTTP client reads the whole body.
- **Server**: from the request's arrival to the last byte sent (5.3), measured by an ASGI
  middleware around the whole proxy. Its time includes what the proxy does to inject a defect
  (a second call to the transmitter for `consent-not-enforced`, the history for
  `extension-not-reflected`). That is the server's own doing, as a slow gateway would be.

`processTimespan` is in whole milliseconds, rounded up: the portal leaves out reports with 0, and
calls inside the cluster take a few milliseconds. The status is the one the client got, defect
included. A request with an unhandled error is reported as the 500 it answers.

## Fields

Both: `role`, `endpoint` (the template, as the PCM accepts it), `httpMethod`, `statusCode`,
`timestamp` (UTC, milliseconds), `processTimespan`, `clientOrgId`, `serverOrgId`,
`fapiInteractionId` (when it is a UUID: the client's, or the one the server generated) and
`additionalInfo`. The client adds `clientSSId` and `endpointUriPrefix`.

The institutions' ids are UUIDs (`uuid5` of local names), equal on both sides. Through the
transmitter's mTLS gateway (FAPI-BR, decision 50) the receiver is the organisation of the walk's
certificate: the walk reports it as the `clientOrgId`, and the proxy takes it from the
certificate the gateway forwards. On the stand-in path (the tests in process, the limits' k6
load) each validation run is a receiver of its own, `uuid5` of `run-<run_id>.receiver.ofb.svc`,
sent as `x-mock-client-org-id`, and the proxy reports that header (the fixed `receiver.ofb.svc`
id when it is missing). The history keeps the fixed ids.

`additionalInfo` follows the portal's pages for Consents and Accounts:

| Field | Side | Operations | When |
|---|---|---|---|
| `tokenId` | client | all | 2xx and 3xx: the first 72 bits of SHA-256(token + pepper), Base64URL |
| `consentId` | client | Accounts (the bearer), Consents | always; on a refused POST, not |
| `authorisationFlowIntent`, `personType` | client | `POST /consents` | always: `HYBRID_FLOW`; `PJ` when the request has `businessEntity` |
| `journeyIsLinked` | client | `POST /consents`, `GET /consents/{consentId}` | always: `FALSE` unless `journey.isLinked` |
| `expirationDateTime` | client | Consents, POST and GET | 2xx, from the response |
| `status`, `rejectedBy`, `rejectionReasonCode` | client | `GET /consents/{consentId}` | 2xx; the last two for a `REJECTED` consent |
| `dropReason` | server | `POST /consents` | always: `NONE` for a 201 (nothing checks credentials here), `NO_CREDENTIAL` for 4xx, `CREDENTIAL_UNAVAILABLE` for 5xx |

Payments follow "Iniciação de Pagamentos - Regras de Obrigatoriedade (additionalInfo)" (portal
1621622796, version 25 of 2026-11-17), with the fields of the decoded messages; what a
payment's report needs from its consent (the payment type, the instrument) comes from the run's
earlier exchanges:

| Field | Operations | When |
|---|---|---|
| `tokenId` | all | 2xx |
| `errorCodes` | all | 4xx and 5xx but 408: the first error's code |
| `authorisationFlowIntent`, `personType`, `paymentType`, `localInstrument` | `POST /consents` | always (`HYBRID_FLOW`; the type by `purpose`, else by the date or the schedule) |
| `companyProfileInfo`, `naturezaJuridica`, `porteEmpresa` | `POST /consents` | a business consent: synthetic, `2062` and `03` |
| `consentId`, `status` | `POST /consents`, `GET /consents/{consentId}` | 2xx (the GET's consent always) |
| `paymentSchedule` | `POST /consents` | 201 of a scheduled consent: the schedule as JSON |
| `rejectionReasonCode`, `rejectionReasonDetail` | `GET` of a consent or a payment | a `REJECTED` consent, an `RJCT` payment |
| `authorisationFlow`, `consentId` | the payments | always (`HYBRID_FLOW`) |
| `paymentType` | `POST /pix/payments`, `PATCH /pix/payments/{paymentId}` | always |
| `paymentList` | `POST /pix/payments` | 201: each payment's id, consent, status and its time, the rejection (empty) |
| `cancellationReason`, `cancelledFrom` | `GET`, `PATCH /pix/payments/{paymentId}` | a `CANC` payment |

The server reports `dropReason` on the `POST /consents` of both APIs. The server's
`serverOrgId` is the transmitter's organisationId as `GET /mock/seed` lists it (the PKI's in the
cluster), on both sides. Only the client's reports carry the payments (`paymentList`,
`paymentType`): the portal's checks of the payment status reports compare them with the
initiator's reports.

No token, account or customer identifier leaves in a report: the consent id is the PCM's own
field, and the token goes only as its hash.

## Payment status reports

The holder reports its payments' scheduled and final states to the PCM's Payment Status API
(`POST /report-api/v1/payments/status`, PaymentStatusRequest of the pinned PCM file; portal pages
"Dados Relativos aos Estados de Pagamento" 1215954945 and "Campos Obrigatórios e Opcionais"
1211858945, 2026-11-17): one report per change to `SCHD`, `ACSC`, `RJCT` or `CANC`, with the
payment, its consent, the initiator's organisation (`clientOrgId`), the type (`IMMEDIATE`,
`SCHEDULED`), the time of the change in UTC (`eventDateTime`) and, for `RJCT` and `CANC`, the
reason (`statusReasonCode`: the payment's `rejectionReason.code`, the cancellation's reason).

The transmitter keeps the record of the changes (`GET /mock/payment-status-events`, a stand-in);
on `POST /_proxy/flush`, which the walk calls at its end, the defect proxy reads it and writes the
reports of each payment not reported yet, and the changes since of those already reported, with
the reporting classes drawn on them. A payment is drawn once it can no longer change class: at
its final status, or at a final flush (the default; `?final=false` holds back the payments still
pending, decision 63)
([defects.md](defects.md#reporting-classes)). `sent_at` is the simulated moment of sending: the
flush's (never before the event), later for a late report. The deadline is 08:00 in Brasília of
the day after the event's day in Brasília, and a report older than 7 days is discarded.

A payment class of the proxy may answer a payment the transmitter never had (`idempotency-ignored`'s
second payment, the 201s of `idempotency-conflict-accepted`, `payment-diverges-accepted`,
`pending-approval-paid`). The proxy reports those as a holder that accepted them would (`ACSC`, or
`SCHD` for a scheduled consent, at the moment it answered), drawn and labelled like the others:
a business defect is not a reporting one too, as a changed message is signed again (decision 56).

A walk of the CI's five customers has 9 payments and 10 changes: six immediate payments settled
(`ACSC`), one beyond the balance (`RJCT` `SALDO_INSUFICIENTE`), one scheduled and cancelled
(`SCHD`, `CANC` `CANCELADO_AGENDAMENTO`) and one scheduled and left so (`SCHD`).

Found in the sources: the portal's `paymentType` has `AUTOMATIC`, which the pinned PCM file does
not; `statusReasonCode` is "Sim" (required) in the portal's table of fields, but required only for
`RJCT` and `CANC` in its description, the PCM file and the discard rules.

## The PCM's OpenAPI file and the portal

`make specs` downloads the PCM's OpenAPI file, the one the portal links as Telemetria v3.9.3, at
a fixed commit, checked by SHA-256. Its `info.version` is always 1.0.0. The file and the portal's
pages disagree on some domains; the reports follow the pages, which are newer
(`pcm-spec-domains` in the requirements):

| Field | File | Portal |
|---|---|---|
| `rejectedBy` | `INICIADORA`, `USUARIO`, `DETENTORA` | `USER`, `ASPSP`, `TPP` |
| `dropReason` (server) | `'NO_CREDENTIAL, NONE'` as one value, no `CREDENTIAL_UNAVAILABLE` | five values |
| `authorisationFlowIntent` | `CIBA_FLOW` | `CIBA` |
| `companyProfileInfo` | the member `naturezaJurídica` | `naturezaJuridica`, without the accent |
| `companyProfileInfo` | `naturezaJurídica` | `naturezaJuridica` |

The tests validate every report of a walk against the file and accept only the first two
disagreements, the ones the walk meets; anything else fails.

## Limits

- No defect delays responses yet. When one does: a call the client gives up on after 15 seconds
  is kept as a 408 exchange, reported to the PCM with 408 and skipped by the contract layer, and
  the walk goes on; the proxy answers 504 (GatewayTimeout, in the specs' envelope) when the
  transmitter does not answer within its 10 seconds (decision 63).
- The reports are written, not sent: the PCM's statuses (`PAIRED`, ...) are computed by the
  operational job from both sides (item 16).
