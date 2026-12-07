# Specification findings

What `make lint-specs` reports on the pinned official specifications
(Consents and Accounts: commit `9116cf0` of [OpenBanking-Brasil/openapi](https://github.com/OpenBanking-Brasil/openapi);
Payments: commit `a703a91` of [OpenBanking-Brasil/all-services-repo](https://github.com/OpenBanking-Brasil/all-services-repo),
the file the portal links for download, same bytes). Errors fail the lint; the warnings below
are known and accepted.

## Consents 3.3.1

No lint findings.

The `x-fapi-interaction-id` response header is declared on every 2xx response but without
`required: true`, while Accounts 2.4.2 marks it required. Its description says the transmitter
must echo it, so a response without it breaks the standard and still passes schema validation.
The contract validator has an explicit echo rule (`interaction-id.echo` in
[validator.md](validator.md); see `missing-interaction-id` in [defects.md](defects.md)).

## Both specifications: error responses

No error response (4xx, 5xx, `default`) in either spec declares the `x-fapi-interaction-id`
header, although the description of the request header says the transmitter must echo it, and
must return a generated one with the 400. On Accounts, the header is required only on the 200
responses. Schema validation therefore never notices a missing echo on an error. The echo rule
covers it.

The file starts with a UTF-8 byte order mark. Spectral accepts it; tools that read the specs
later (mock, contract tests) must decode with `utf-8-sig` or equivalent.

## Accounts 2.4.2

12 warnings, `oas3-operation-security-defined`: each of the six operations requires the scopes
`openid` (scheme `OpenId`) and `consent:consentId` (scheme `OAuth2Security`), but neither is
declared in `components.securitySchemes`. The `OAuth2Security` flow declares only `accounts`.

| Operation | Undeclared scopes |
|---|---|
| `GET /accounts` | `openid`, `consent:consentId` |
| `GET /accounts/{accountId}` | `openid`, `consent:consentId` |
| `GET /accounts/{accountId}/balances` | `openid`, `consent:consentId` |
| `GET /accounts/{accountId}/transactions` | `openid`, `consent:consentId` |
| `GET /accounts/{accountId}/transactions-current` | `openid`, `consent:consentId` |
| `GET /accounts/{accountId}/overdraft-limits` | `openid`, `consent:consentId` |

`consent:{consentId}` is a dynamic scope in Open Finance Brasil (one per consent), so it cannot be
listed as a fixed scope; `openid` is an OpenID Connect scope that `openIdConnect` schemes do not
enumerate. The warnings reflect a limit of OpenAPI 3.0 more than a defect in the API, and are
kept visible rather than silenced in the ruleset.

## Payments 5.0.0

7 warnings, `ofb-traffic-limit-status`: no operation declares a 429, while every operation of
Consents and Accounts does and the Manual de APIs (IN 615, 5.1) applies the traffic limits to
every API. A 429 still validates, against the `default` response. The rule is an error for the
other specs and a warning for this file only (an override in `specs/ruleset.yaml`), so the
finding stays visible without failing the lint.

The other `ofb-*` rules pass: the bodies are `application/jwt` (signed messages), and the
conventions are checked on the decoded messages by the transmitter's tests (and, from item 21's
stage 2, by the contract validator).

Found by the transmitter's tests against the schemas (decision 54):

- **`Schedule` requires `additionalInformation`** (a free text for the approver) next to its
  `oneOf`, so every schedule needs it, the `single` one too, although the description says a
  single payment "must use exclusively the object `single`". The transmitter follows the schema:
  a scheduled consent without it is a 422 `PARAMETRO_NAO_INFORMADO`.
- **The items of `GET /consents/{consentId}/pix/payments`** require eleven fields
  (`localInstrument`, `payment`, `creditorAccount`, `cnpjInitiator`, `debtorAccount` among them)
  but declare the properties of only four (`paymentId`, `endToEndId`, `status`,
  `statusUpdateDateTime`). The transmitter sends all eleven and nothing more; a strict rule for
  undeclared fields would have to treat the seven as declared. It sent a rejected payment's
  `rejectionReason` there too, until a walk of 1,000 customers met one (decision 72).

