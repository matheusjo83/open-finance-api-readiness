# Contract validator

`services/validator` is the contract layer. It plays the receiving institution: it walks the
seeded resources through the [defect proxy](defects.md) (`http://proxy.ofb.svc`), checks every
Open Finance response against the pinned specifications, and writes one result per exchange to
the object store, next to the proxy's labels. It never reads the labels; the join is done after
the run (`make validator-smoke` now, the detection report in item 5).

Decision 19 in [decisions.md](decisions.md) explains why it is built on openapi-core instead of
Schemathesis.

## The walk

A fixed sequence over `GET /mock/seed`, the same for every run:

- per customer: its authorised consent (`GET /consents/{consentId}`), the accounts list (every
  page), and per account the detail, balances, overdraft limits, transactions over the last 12
  months (every page, following `links.next`, then again in one page of 1000 for the balance
  reconciliation) and the current transactions (every page);
- per customer, each of its other seeded consents (expired, revoked, without balances,
  awaiting) is read, then used on the accounts list and on every balance. That gives a 401 when
  the consent is not authorised, and a 403 for the balances of the consent without the
  permission. With the real flows the consent still awaiting is only read: no token can be had
  for a consent nobody approved (logging in for it would approve it);
- per customer, `BALANCE_CONSENTS` (default 2) new consents are created (201), authorised
  by the customer and read, and each reads every balance again. A request of its own means a draw of
  its own, so the balance rule gets more independent cases;
- per customer, a consent is created, authorised and read, renewed twice (201: 180 and 300 days
  ahead, with the consent's own token and the logged user's address and agent), its renewal
  history read with each client token (a draw each), the consent read again, and two renewals
  that must be refused (422): the revoked seeded consent, and this consent to an earlier date;
- for the first customer: an unknown account (404), and a consent lifecycle: create, authorise,
  read, use, revoke (204), read again;
- the consent rules (decision 53), last, so the requests before keep their draws: the catalogue
  of creation requests (`CREATION_CASES` in `walk.py`: four valid ones, among them credit cards
  the transmitter does not offer, a grouped product and a business consent, and one per refusal
  of the groups: an incomplete group, an incomplete grouped product, PF and PJ together, PJ
  without `businessEntity`, PF with it, cards alone), once per company, the personal requests by
  the customers in turn: the proxy counts the repeats, so each round is a draw of its own. The
  consents created are left awaiting;
- per company: its authorised consent read, then used by its first representative on the list
  and on every account's detail, balances and history in one page (403 for the accounts pending a second
  approval),
  and renewed by its second representative with the `businessEntity` (201 with a single
  approval, 422 `DEPENDE_MULTIPLA_ALCADA` with multiple approvers); for a company with multiple
  approvers, a new business consent created, approved by the first representative, read, used,
  approved by the second representative, and used again (every account served, and only now its
  history: a consent reads each history once; its list asks
  for `page-size=50`, a listing of its own: the business rules take a listing as the pages of
  one walk, consent, path and page size, so the same consent's two lists would be one).

Then the payments (`payments_walk.py`, decision 54), last so the requests before keep their
draws. Every body is signed with the walk's key, every POST and PATCH carries an
`x-idempotency-key`, and a payment consent is read twice before it is used:

- per customer, an immediate Pix that settles: the consent created (client credentials, scope
  `payments`), read, approved by the customer (the real login, scope `payments consent:<id>`),
  read; the payment created with the customer's token and read until it is final (every
  `poll_seconds`, at most `poll_times`); the consent read again and its payments listed. Then a
  new data consent reads every account's balances and whole history: the settlement as the
  Accounts API shows it, read after it;
- for the first customer besides: one creation per refusal of the consent (a QR code, an
  immediate payment not for today, a recurring schedule, `DICT` without a key, a purpose that
  does not fit, a schedule without `additionalInformation`); the settled payment sent again with
  its key (the same payment) and with its key and another amount (`ERRO_IDEMPOTENCIA`), and its
  cancellation (not allowed); a payment diverging from its consent; one beyond the balance
  (`RJCT`); a scheduled one, cancelled, then the consent's cancellation of what is left; last,
  another scheduled one left `SCHD` (the payment status reports owe its `SCHD`; at the end, so the
  draws of the payment routes before it are unchanged);
- for the first company with multiple approvers: a consent approved by its first representative
  (`PARTIALLY_ACCEPTED`), a payment refused while it is pending, the second representative's
  approval (a login of its own) and the payment.

What each answer should be is for the business rules (stage 3), not the walk.

A consent is always read before it is used, so the business rules know its state
([business-rules.md](business-rules.md)). It is read twice, the second time with a renewed
client-credentials token: the proxy counts a repeated request, so this second read gets a draw
of its own, and the state is still known when one of the two reads fails the contract layer
(decision 33). The read after the revocation, in the lifecycle, is made once: nothing uses the
consent after it. When a full page comes without `links.next`, the walk
asks for the next page number anyway, a careful client's probe. A dropped next link then
shows up as a later page with items.

It covers the 18 implemented operations. Every call carries a fresh `x-fapi-interaction-id`. That
id joins the result with the proxy's label. With 5 customers and 3 companies it makes 577 calls
and 57 logins (the payments: 144 calls, 15 logins).

### Tokens and the way in (FAPI-BR, decision 50)

In the cluster (`AUTH=keycloak`) the walk is a receiving institution with a client of its own,
`ofar-walker`, and calls the APIs through the transmitter's mTLS gateway, on its door through
the defect proxy (`https://gateway.security.svc:8443`), with its certificate
(`contract_validator/auth.py`):

- the Consents API with a client credentials token (private_key_jwt, PS256, scope `consents`),
  renewed for the second read of a consent;
- each consent the customer authorises with the real flow: a signed request object pushed (PAR)
  with PKCE, the authorisation endpoint, Keycloak's login and grant screen (scripted, as the
  suite's browser does), the code of the hybrid response exchanged with the code verifier, and
  both id_tokens decrypted (RSA-OAEP, A256GCM) and checked (PS256 by the issuer, audience,
  nonce, acr loa2). Keycloak approves the consent at the transmitter as it issues the token. The
  seeded consents, already approved or ended, get their token the same way;
- each seeded customer and each representative of a seeded company is a user of the realm
  (`customer-<cpf>`), created from `GET /mock/seed` with Keycloak's admin API before the walk. A
  second representative's login for an approved business consent is its second approval;
- tokens are kept per consent and refreshed 30 seconds before they expire.

The receiver is the organisation of the walk's certificate, the same in every run, so
`make validate` restarts the transmitter first: its monthly limits count per receiver and start
from zero. `GET /mock/seed` and the proxy's own endpoints are called on the proxy directly. The
tests in process keep the stand-ins (`auth.StandIn`: the consent id as the token, `/mock`
authorisation, the run's receiver in `x-mock-client-org-id`), so the walk itself is the same.

The defects the proxy draws depend on the requests (decision 17), and the walk is fixed, so two
runs over the same seed see the same defects. A defect can also change the walk. For example,
a removed `links.next` ends the pagination early.

The revocation scenario (`python -m contract_validator.revocation`, decision 73) reuses the
walk's client, flows and contract rules for another question: how long each endpoint takes to
refuse a revoked consent ([revocation.md](revocation.md)).

## Rules

| Rule | Severity | What it checks |
|---|---|---|
| `schema.operation` | error | The method and path are an operation of the spec |
| `schema.status` | error | The status is declared for the operation (or `default`) |
| `schema.content-type` | error | The content type is declared for that status |
| `schema.header` | error | Required response headers are present and valid |
| `schema.body` | error | The body is valid against the response schema (one finding per schema error, with its JSON pointer) |
| `interaction-id.echo` | error | The `x-fapi-interaction-id` sent comes back unchanged |
| `strict.undeclared-field` | warning | Every body member is declared by the response schema |
| `signature.present` | error | A response the spec declares as `application/jwt` is a signed message |
| `signature.valid` | error | A compact JWS, PS256, `typ` JWT, signed by a key (`kid`) of the transmitter's organisation in the directory |
| `signature.claims` | error | `iss` the transmitter's organisationId, `aud` the walk's, `iat` within 60 seconds, `jti` a version 4 UUID not seen before in the walk |

The `schema.*` rules come from openapi-core (`iter_response_errors`) on the pinned files. The
other two cover what the specs leave out:

- **Echo.** Both specs say the transmitter must echo `x-fapi-interaction-id`, but the schemas
  require the header only on Accounts success responses. Consents never marks it as required, and
  Accounts error responses do not declare it ([spec-findings.md](spec-findings.md)). Without
  this rule, the proxy's `missing-interaction-id` would go unnoticed on those responses.
- **Strict.** No success schema sets `additionalProperties: false`, so schema validation accepts
  an extra field. The strict rule walks the body with the response schema and reports every member
  the schema does not declare. `allOf`/`oneOf`/`anyOf` declare the union of their branches. A
  schema that sets `additionalProperties` (false, true or a schema) decides for itself, and a
  free-form object (no `properties`) accepts anything. It is a warning: an extra field is not
  forbidden by the specs, only undocumented. A member the schema requires counts as declared even
  without a property: the listing of Payments 5.0.0 requires seven it does not declare
  ([spec-findings.md](spec-findings.md)).
- **Signatures** (`signatures.py`). The Payments API signs its messages: the walk checks each
  signed response against the Directory's stand-in (`directory.json`, the walk's Secret) and the
  transmitter's organisationId (the seed's), then the `schema.*` and strict rules validate the
  message without its claims, the spec read with `application/jwt` as JSON. A body that is not
  a JWS at all gets only `signature.valid`.

A result's `verdict` is `fail` with at least one error, `warn` with warnings only, `pass` otherwise,
and `skip` for a call the client gave up on (15 seconds): a 408 with no response to judge, kept
in the exchange log and reported to the PCM, the walk going on (decision 63).

Over the proxy's catalogue the contract layer is exact by construction. Every contract defect
trips the rule meant for it. Business defects keep the response valid and trip nothing. Clean
responses trip nothing. `make validator-test` and `make validator-smoke` both check this.

## Output

Three JSONL streams per run, under the proxy's run id (from `GET /_proxy/run`), so labels, results
and exchanges share `run=<id>`:

- `s3://lakehouse/contract/run=<run_id>/part-NNNNN-<walk_id>.jsonl`: one result per exchange;
- `s3://lakehouse/exchanges/run=<run_id>/part-NNNNN-<walk_id>.jsonl`: the exchange itself, the
  input of the business-rules job (item 4);
- `s3://lakehouse/pcm/client/run=<run_id>/part-NNNNN-<walk_id>.jsonl`: the client's PCM report of
  each exchange, timed by the walk ([telemetry.md](telemetry.md)).

The walk id (8 hex characters) keeps two walks over the same proxy run apart. Without a proxy
(`TARGET` pointing straight at the transmitter), the run id is `RUN_ID`, or a generated one.

Results:

| Field | Meaning |
|---|---|
| `run_id`, `walk_id`, `ts` | The run, the walk, when the result was written (UTC, milliseconds) |
| `seq` | The call's position in the walk (1, 2, ...): the order the business rules rely on |
| `interaction_id` | The `x-fapi-interaction-id` sent: the join key with the labels |
| `method`, `path`, `query` | The request |
| `api`, `operation` | The spec (`accounts-2.4.2`) and its `operationId`, or null outside the spec |
| `status` | What the validator got |
| `verdict` | `pass`, `warn`, `fail`, or `skip` (a client timeout, 408) |
| `rules` | The distinct rules that fired |
| `findings` | `{rule, severity, pointer, message}`; `pointer` is a JSON pointer into the body, `header:<name>`, `status`, `content-type` or `operation` |

Exchanges carry `run_id`, `walk_id`, `seq`, `ts`, `interaction_id`, `method`, `path`, `query`,
`operation`, `consent` (the consent of the token's `consent:<id>`, none for a client credentials
token; on the stand-in path the bearer), `request_headers` (without `authorization`),
`request_body`, `status`, `response_headers` and `response_body`. The bodies are kept as text,
so each route can be parsed with its own schema. For the Payments API's signed bodies,
`request_message` and `response_message` keep their payloads as JSON, claims included, decoded
but not checked (the results say whether they check): what the business rules read.

## Settings

| Variable | Default | |
|---|---|---|
| `TARGET` | `http://proxy.ofb.svc` | What to walk |
| `BALANCE_CONSENTS` | `2` | New consents per customer that read every balance again |
| `SPECS_DIR` | `/app/specs` | The pinned specs (baked into the local image by `make validator-image`) |
| `RUN_ID` | the proxy's, else generated | Prefix when the target is not the proxy |
| `S3_ENDPOINT`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, `RESULTS_BUCKET`, `AWS_REGION` | SeaweedFS, `lakehouse` | Result store (`validator-credentials` Secret) |

The specs are not committed (decision 10). `make validator-image` passes `specs/upstream` to
`docker build` as a named context, and they are baked into the local image only.

## Running it

```bash
make validator-test    # in process, over the proxy and the real transmitter
make validate          # one run as a Job in the cluster (infra/k8s/validator.yaml)
make validator-smoke   # joins that run's results with the labels, prints the outcome per class
```

`make validate` deletes the previous Job and starts a new one. It prints the summary
(`CONTRACT {...}`: exchanges, verdicts, findings per rule) and fails only if the run itself
fails, whatever it finds. After the run, the validator asks the proxy to write its buffered
labels (`POST /_proxy/flush`).
