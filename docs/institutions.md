# Several institutions

Backlog item 22 (v4.0.0, decision 65): the receiver against several transmitting institutions,
found through a stand-in of the Open Finance Brasil Directory. Stage 1: the institutions, their
realms and deployments, and the Directory. Stage 2 ([below](#the-walk-through-the-directory)):
the walk reads the Directory and walks every institution in one run.

## The institutions

`infra/institutions.json` lists them, all synthetic:

| Slug | Profile | Defect seed | Dataset seed | In CI |
|---|---|---|---|---|
| `alfa` | `default`: the catalogue's rates | 218 | 42 | yes |
| `beta` | `clean`: every class off | 219 | 43 | yes |
| `gama` | `business-boosted`: the focused campaign's rates | 220 | 44 | no (the campaign) |

`profiles` holds each profile's `DEFECT_RATES` (a proxy test checks that `clean` turns off every
class). Each institution has a CNPJ with valid check digits from its `cnpj_root` and an
organisationId (uuid5 of its transmitter's name).

The first keeps v3's names and organisationId: realm `ofb`, Services `transmitter`, `proxy` and
`gateway`. The security layer (the conformance suite and our probes) runs against it, unchanged.
The others add `-<slug>`: realm `ofb-beta`, `transmitter-beta`, `proxy-beta`, `gateway-beta`.

## What each has

- **Keys** (`services/security` pki.py): its resource server's mTLS certificate and signing key
  (token introspection), its signing key of the Payments API's messages, and its gateway's TLS
  certificate.
- **A realm** in the one Keycloak (realm.py): the first's has the suite's clients, our probes' and
  the test users; the others' have the walk's client (its tokens for that institution's
  transmitter) and the transmitter's introspection client, under the same FAPI-BR policy. The
  consent mapper approves at the transmitter of its realm (`ofb` → `transmitter`,
  `ofb-<slug>` → `transmitter-<slug>`).
- **A transmitter, a defect proxy and an mTLS gateway** (k8s.py, `make institutions-apply`):
  rendered from the first's manifests (`infra/k8s/transmitter.yaml`, `proxy.yaml`, the gateway of
  `auth.yaml` and `infra/security/gateway.conf`) with the names changed, its realm and client,
  its gateway as the payments' audience, its seeds and its profile's rates, and Secrets with its
  keys under the names the images read. About 115 MiB per institution in kind.

## The Directory's stand-in

`http://directory.ofb.svc` (nginx, `directory.py`), in the shape of the Directory's participants
listing (https://data.directory.openbankingbrasil.org.br/participants, read on 2026-12-01):

- `GET /participants`: an array of organisations (`OrganisationId`, `Status`,
  `OrganisationName`, `RegistrationNumber` (the CNPJ), `RegistrationId` (its root),
  `AuthorisationServers`, `OrgDomainClaims`, `OrgDomainRoleClaims` with `DADOS` and `PAGTO`), a
  subset of the real fields. Each institution has one authorisation server: `Issuer` (its realm),
  `OpenIDDiscoveryDocument`, `PayloadSigningCertLocationUri` (the realm's JWKS),
  `SupportsDCR: false`, and `ApiResources` for `consents` 3.3.1, `accounts` 2.4.2,
  `payments-consents` and `payments-pix` 5.0.0, each with its `ApiDiscoveryEndpoints`: one URL
  per path of the pinned specification at the institution's gateway door to its proxy (port
  8443), 15 in all. The receiver is listed too, with no authorisation server.
- `GET /<organisationId>/application.jwks`: the organisation's public signing keys, as the real
  keystore serves them.

It lists the institutions deployed (`INSTITUTIONS=ci`: `alfa` and `beta`; `all`: the three).
No software statements and no dynamic client registration: the walk's client is made in each
realm beforehand.

## The walk through the Directory

With `DIRECTORY` set (the validator's Job: `http://directory.ofb.svc`), the walk reads
`/participants` and, for each organisation with an active authorisation server, walks that
institution (decision 66):

- it logs in to the institution's realm (its `Issuer`), with the same client `ofar-walker` and
  certificate, and makes the customers' users there;
- it calls the APIs at the base of the institution's `ApiDiscoveryEndpoints` (its gateway's door
  to its proxy), and checks the signed messages against the Directory's keys;
- it reads the run, the seed listing and the flush from the institution's defect proxy, given by
  the stand-in's own field `OfarStandIn` (not the real Directory's).

One run, a walk per institution (each with its `walk_id`). The run id is the first proxy's:
`make validate` (`ofar_ops validate`, decision 69) restarts every institution's transmitter and
gives the other proxies that run id when theirs differs; the walk stops if a proxy writes to
another run. Every exchange, contract result and label carries the institution's organisation
(`server_org_id`), and the PCM reports carry it as `serverOrgId`. Without `DIRECTORY`, the walk
is v3's: one institution at `TARGET`, `ISSUER` and `INTERNAL` (the jobs' tests export runs so).

## Reports per institution

The detection report measures each layer per institution as well as in all (decision 67): every
exchange carries its institution, and every payment of the status reports through its label.
The gate holds in each institution, and one without any defect, `beta` in CI, must have nothing
flagged in any layer: a false positive there names the institution. The operational job was
already per institution: `serverOrgId` is in the PCM's pairing and in the key of every verdict
(endpoint-day, institution-day, month), and the live reports of both institutions pair in
`make telemetry-smoke`. The generated 90-day history keeps one institution (one synthetic
organisation); a history of several is left out.

## The reference campaign

`make institutions-campaign SEEDS=8 REPORT_NAME=<name>` (decision 68) deploys the three
institutions, lists them in the Directory, and runs the `campaign` DAG (decision 70) with the CI's walk: a
run per defect seed, a walk per institution in each, one report over all; the other
institutions' defect seeds are the run's plus 1000 times their place. CI's two institutions are
put back at the end. The reference of 2026-12-02 (8 seeds, 32 minutes, 13,864 exchanges, 242
payments): precision 100 % in every layer and every institution, conditional recall 100 % in
every class, `beta` with nothing flagged in any run ([institutions-report.md](institutions-report.md)).

## Running it

```bash
make institutions-deploy                  # Keycloak and the first institution, then the others and the Directory
make institutions-apply INSTITUTIONS=all  # the others and the Directory only (CI's step), every institution
make institutions-smoke                   # through the Directory: each keystore, realm and gateway
```

`make institutions-smoke` reads the Directory in the first proxy's pod and checks, for each
institution listed, its keystore, its realm's discovery document (the issuer it lists) and its
gateway answering an Accounts call through its proxy and transmitter (401 without a token, or
any JSON answer below 500 when the proxy drew a defect on it). In CI the platform job deploys
`alfa` and `beta`: about 10 seconds more after the authorisation server (measured in kind).
