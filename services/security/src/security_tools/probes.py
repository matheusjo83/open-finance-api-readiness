"""Our own detectors for what the conformance suite's plan does not exercise (backlog item 19,
stage 4; decision 52): the requirements of FAPI-BR v2.2.0 behind its four gaps (docs/security.md).

Each probe makes the requests the suite never makes, as the realm's client ofar-probe (its own
certificate and keys, tokens of realm.PROBE_TOKEN_SECONDS), and says whether the server did what
the requirement asks. Where a refusal alone would prove nothing (a 401 for any reason), the probe
first makes the same call the way it should succeed: a probe whose control fails is an `error`,
not a detection.

- par-required (5.1 item 3): an authorisation request by value, a complete request object
  without PAR, is refused (an error page or an error redirect, not the login page).
- request-uri-lifespan (5.1 item 16): the PAR response's expires_in is at least 120 seconds.
- expired-token-refused (RFC 6750 3.1): the resource server refuses a token past its exp.
  Control: the same call with the token still valid.
- own-consents-only (section 7): a client reads only the consents it created. Control: its own
  consent reads.

The Payments API's (backlog item 21, stage 4; decision 58), with the payment messages signed by
ofar-probe's organisation (its certificate's OU) and its `-sig` key, as the Directory publishes:

- payment-request-claims (6.1): a payment consent signed for another endpoint (`aud`) is a 403.
  Control: the same message for the endpoint called is a 201.
- payment-jti-once (6.1): the same signed message twice (a new idempotency key) is a 403 the
  second time. Control: the first is a 201.
- payments-scope (access control): a payment consent with a token of scope `consents` is a 403.
  Control: with scope `payments`, a 201.
- payment-consent-binding (section 7): with the token of one authorised consent, a Pix that names
  another authorised consent is not paid. Control: the other consent pays with its own token.
  The payer (realm.PAYER, a customer of the transmitter) logs in for both.

Results: one PROBE line per probe and a PROBES line with the run's label (make probes).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import ssl
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from html.parser import HTMLParser
from urllib.parse import parse_qs, parse_qsl, urljoin, urlsplit
from zoneinfo import ZoneInfo

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID

from . import realm as realm_module
from . import variants

ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
CONSENTS = "/open-banking/consents/v3/consents"
PERMISSIONS = ["ACCOUNTS_READ", "ACCOUNTS_BALANCES_READ", "RESOURCES_READ"]  # a whole group
# A synthetic CPF with valid check digits, of no seeded customer (like the suite's).
CPF = "76109277673"
PAYMENTS = "/open-banking/payments/v5"
CREDITOR_ACCOUNT = {"ispb": "12345678", "issuer": "1774", "number": "1234567890", "accountType": "CACC"}
INITIATOR = "12345678000195"


@dataclass(frozen=True)
class Probe:
    id: str
    requirement: str
    gap: str  # the variant of variants.VARIANTS it is the detector of
    description: str


PROBES = {p.id: p for p in (
    Probe("par-required", "5.1 item 3: PAR is required", "par-optional",
          "An authorisation request by value (a complete request object, no PAR) is refused"),
    Probe("request-uri-lifespan", "5.1 item 16: a request_uri lives at least 120 seconds", "request-uri-60s",
          "The PAR response's expires_in is at least 120"),
    Probe("expired-token-refused", "RFC 6750 3.1 (via v2.2.0 5.1 item 11): an expired token is refused",
          "expired-token", "The resource server refuses a token past its exp (control: the same call before)"),
    Probe("own-consents-only", "7: a client's token serves only the client's own consents", "foreign-consent",
          "A client cannot read another client's consent (control: its own consent reads)"),
    Probe("payment-request-claims", "6.1: aud, iss and iat of a signed request are validated", "request-claims-unchecked",
          "A payment consent signed for another endpoint is a 403 (control: for the endpoint called, a 201)"),
    Probe("payment-jti-once", "6.1: a jti is used once within 86,400 seconds", "jti-replay-accepted",
          "The same signed message twice is a 403 the second time (control: the first is a 201)"),
    Probe("payments-scope", "Payments API, access control: the consents take the scope payments",
          "payments-scope-unchecked",
          "A payment consent with a token of scope consents is a 403 (control: with payments, a 201)"),
    Probe("payment-consent-binding", "7 and the Payments API: a payment spends the consent of the token's consent:<id>",
          "payment-consent-unbound",
          "A Pix naming another consent than the token's is not paid (control: that consent pays with its own token)"),
)}


BRASILIA = ZoneInfo("America/Sao_Paulo")


class _Forms(HTMLParser):
    """The forms of a page: action, and the inputs and buttons with a name."""

    def __init__(self) -> None:
        super().__init__()
        self.forms: list[dict[str, Any]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v or "" for k, v in attrs}
        if tag == "form":
            self.forms.append({"action": a.get("action", ""), "fields": {}, "buttons": {}})
        elif self.forms and tag in ("input", "button") and a.get("name"):
            kind = a.get("type", "submit" if tag == "button" else "text")
            self.forms[-1]["buttons" if kind == "submit" else "fields"][a["name"]] = a.get("value", "")


def forms(html: str) -> list[dict[str, Any]]:
    parser = _Forms()
    parser.feed(html)
    return parser.forms


class ProbeError(Exception):
    """The probe could not make its point (a control failed, the server did not answer)."""


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def int_of(value: str) -> int:
    return int.from_bytes(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)), "big")


def rsa_key(jwk: dict) -> rsa.RSAPrivateKey:
    public = rsa.RSAPublicNumbers(int_of(jwk["e"]), int_of(jwk["n"]))
    return rsa.RSAPrivateNumbers(int_of(jwk["p"]), int_of(jwk["q"]), int_of(jwk["d"]), int_of(jwk["dp"]),
                                 int_of(jwk["dq"]), int_of(jwk["qi"]), public).private_key()


def ps256(claims: dict, key: rsa.RSAPrivateKey, kid: str) -> str:
    """A JWS, PS256 (v2.2.0 6.2)."""
    signing_input = ".".join(b64url(json.dumps(part, separators=(",", ":")).encode())
                             for part in ({"alg": "PS256", "typ": "JWT", "kid": kid}, claims))
    signature = key.sign(signing_input.encode(), padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32),
                         hashes.SHA256())
    return f"{signing_input}.{b64url(signature)}"


def claims_of(token: str) -> dict:
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


@dataclass
class Target:
    """The deployed authorisation server and resource server, as the client ofar-probe sees them.
    `directory`: the Secret probe-security (make probes): ca.pem, probe.pem, probe.key,
    probe.jwks.json. `internal`: the transmitter's own address, for its seed listing only."""

    issuer: str
    gateway: str
    internal: str
    directory: Path
    client_id: str = realm_module.PROBE_CLIENT
    redirect_uri: str = realm_module.WALK_REDIRECT
    sleep: Callable[[float], None] = time.sleep
    _http: httpx.Client | None = None
    _endpoints: dict[str, str] = field(default_factory=dict)

    def http(self) -> httpx.Client:
        if self._http is None:
            ctx = ssl.create_default_context(cafile=str(self.directory / "ca.pem"))
            ctx.load_cert_chain(str(self.directory / "probe.pem"), str(self.directory / "probe.key"))
            self._http = httpx.Client(verify=ctx, timeout=15.0)
        return self._http

    def endpoint(self, name: str) -> str:
        if not self._endpoints:
            self._endpoints = self.http().get(f"{self.issuer}/.well-known/openid-configuration").raise_for_status().json()
        return self._endpoints[name]

    def signing_key(self) -> tuple[str, rsa.RSAPrivateKey]:
        entry = next(k for k in json.loads((self.directory / "probe.jwks.json").read_text())["keys"] if k["use"] == "sig")
        return entry["kid"], rsa_key(entry)

    def client_auth(self) -> dict[str, str]:
        kid, key = self.signing_key()
        now = int(time.time())
        assertion = ps256({"iss": self.client_id, "sub": self.client_id, "aud": self.issuer, "jti": str(uuid.uuid4()),
                           "iat": now, "exp": now + 60}, key, kid)
        return {"client_id": self.client_id, "client_assertion_type": ASSERTION_TYPE, "client_assertion": assertion}

    def request_object(self) -> str:
        """Everything the realm asks of an authorisation request but PAR: PKCE S256, nonce,
        state, acr loa2, nbf and exp, signed PS256."""
        kid, key = self.signing_key()
        now = int(time.time())
        verifier = secrets.token_urlsafe(48)
        return ps256({
            "iss": self.client_id, "aud": self.issuer, "client_id": self.client_id, "jti": str(uuid.uuid4()),
            "iat": now, "nbf": now, "exp": now + 300, "response_type": "code id_token",
            "redirect_uri": self.redirect_uri, "scope": "openid", "state": secrets.token_urlsafe(16),
            "nonce": secrets.token_urlsafe(16),
            "code_challenge": b64url(hashlib.sha256(verifier.encode()).digest()), "code_challenge_method": "S256",
            "claims": {"id_token": {"acr": {"essential": True, "values": [realm_module.LOA2]}}},
        }, key, kid)

    def client_token(self, scope: str = "consents") -> str:
        response = self.http().post(self.endpoint("token_endpoint"), data={
            "grant_type": "client_credentials", "scope": scope, **self.client_auth()})
        if response.status_code != 200:
            raise ProbeError(f"token endpoint: {response.status_code} {response.text[:200]}")
        return response.json()["access_token"]

    def api(self, method: str, path: str, token: str, body: dict | None = None) -> httpx.Response:
        return self.http().request(method, f"{self.gateway}{path}", json=body, headers={
            "authorization": f"Bearer {token}", "x-fapi-interaction-id": str(uuid.uuid4())})

    def organisation_id(self) -> str:
        """ofar-probe's organisation: the OU of its certificate, as the gateway passes it on."""
        cert = x509.load_pem_x509_certificate((self.directory / "probe.pem").read_bytes())
        return cert.subject.get_attributes_for_oid(NameOID.ORGANIZATIONAL_UNIT_NAME)[0].value

    def signed(self, message: dict, audience: str, jti: str | None = None) -> str:
        """A payment message signed by ofar-probe's organisation (6.1)."""
        kid, key = self.signing_key()
        return ps256({"aud": audience, "iss": self.organisation_id(), "jti": jti or str(uuid.uuid4()),
                      "iat": int(time.time()), **message}, key, kid)

    def payments(self, path: str, token: str, body: str) -> httpx.Response:
        """A signed POST to the Payments API, with a new idempotency key."""
        return self.http().post(f"{self.gateway}{PAYMENTS}{path}", content=body, headers={
            "authorization": f"Bearer {token}", "content-type": "application/jwt", "accept": "application/jwt",
            "x-fapi-interaction-id": str(uuid.uuid4()), "x-idempotency-key": str(uuid.uuid4())})

    def payment_consent(self, token: str | None = None) -> str:
        """An immediate Pix consent of the payer, created as the control (a 201); its id."""
        response = self.payments("/consents", token or self.client_token("payments"),
                                 self.signed(payment_consent_message(), f"{self.gateway}{PAYMENTS}/consents"))
        if response.status_code != 201:
            raise ProbeError(f"control: a payment consent: {response.status_code} {response.text[:200]}")
        return claims_of(response.text)["data"]["consentId"]

    def customer_token(self, consent: str) -> str:
        """The payer's token for `consent` (scope payments consent:<id>): PAR, login, grant, code."""
        verifier, state = secrets.token_urlsafe(48), secrets.token_urlsafe(16)
        kid, key = self.signing_key()
        now = int(time.time())
        request_object = ps256({
            "iss": self.client_id, "aud": self.issuer, "client_id": self.client_id, "jti": str(uuid.uuid4()),
            "iat": now, "nbf": now, "exp": now + 300, "response_type": "code id_token",
            "redirect_uri": self.redirect_uri, "scope": f"openid payments consent:{consent}", "state": state,
            "nonce": secrets.token_urlsafe(16),
            "code_challenge": b64url(hashlib.sha256(verifier.encode()).digest()), "code_challenge_method": "S256",
            "claims": {"id_token": {"acr": {"essential": True, "values": [realm_module.LOA2]}}},
        }, key, kid)
        par = self.http().post(self.endpoint("pushed_authorization_request_endpoint"),
                               data={**self.client_auth(), "request": request_object})
        if par.status_code != 201:
            raise ProbeError(f"PAR: {par.status_code} {par.text[:200]}")
        fragment = self.login(par.json()["request_uri"])
        if fragment.get("state") != state or "code" not in fragment:
            raise ProbeError(f"authorisation response without code or with another state: {sorted(fragment)}")
        response = self.http().post(self.endpoint("token_endpoint"), data={
            "grant_type": "authorization_code", "code": fragment["code"], "redirect_uri": self.redirect_uri,
            "code_verifier": verifier, **self.client_auth()})
        if response.status_code != 200:
            raise ProbeError(f"token endpoint: {response.status_code} {response.text[:200]}")
        return response.json()["access_token"]

    def login(self, request_uri: str) -> dict[str, str]:
        """The payer's browser: the login form, the grant screen, until the redirect URI."""
        ctx = ssl.create_default_context(cafile=str(self.directory / "ca.pem"))
        with httpx.Client(verify=ctx, timeout=15.0, follow_redirects=False) as browser:
            response = browser.get(self.endpoint("authorization_endpoint"),
                                   params={"client_id": self.client_id, "request_uri": request_uri})
            for _ in range(8):
                if response.status_code in (302, 303):
                    location = urljoin(str(response.url), response.headers["location"])
                    if location.startswith(self.redirect_uri):
                        parts = urlsplit(location)
                        return dict(parse_qsl(parts.fragment or parts.query))
                    response = browser.get(location)
                    continue
                if response.status_code != 200:
                    raise ProbeError(f"authorisation: {response.status_code} at {response.url}")
                page = next((f for f in forms(response.text) if f["action"]), None)
                if page is None:
                    raise ProbeError(f"authorisation: a page without a form at {response.url}")
                data = dict(page["fields"])
                if "password" in data:
                    data.update(username=realm_module.PAYER[0], password=realm_module.PAYER[1])
                    data.update({k: v for k, v in page["buttons"].items() if k == "login"})
                elif "accept" in page["buttons"]:
                    data["accept"] = page["buttons"]["accept"]
                else:
                    raise ProbeError(f"authorisation: an unexpected form at {response.url}: {sorted(page['buttons'])}")
                response = browser.post(urljoin(str(response.url), page["action"]), data=data)
            raise ProbeError("authorisation: too many steps")

    def own_consent(self, token: str) -> str:
        expiration = (datetime.now(timezone.utc) + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        response = self.api("POST", CONSENTS, token, {"data": {
            "loggedUser": {"document": {"identification": CPF, "rel": "CPF"}},
            "permissions": PERMISSIONS, "expirationDateTime": expiration}})
        if response.status_code != 201:
            raise ProbeError(f"control: creating its own consent: {response.status_code} {response.text[:200]}")
        return response.json()["data"]["consentId"]


def refused(response: httpx.Response) -> tuple[bool, str]:
    """Whether the authorisation endpoint refused a request: an error page, or a redirect to the
    client with an error (not the login page, nor a redirect on to it)."""
    if response.status_code >= 400:
        return True, f"HTTP {response.status_code}"
    if response.status_code in (302, 303):
        location = response.headers.get("location", "")
        split = urlsplit(location)
        params = {**parse_qs(split.query), **parse_qs(split.fragment)}
        if location.startswith(realm_module.WALK_REDIRECT) and "error" in params:
            return True, f"redirect with error={params['error'][0]}"
        return False, f"HTTP {response.status_code} to {split.path}"
    login = "kc-form-login" in response.text or 'name="username"' in response.text
    return False, f"HTTP {response.status_code}{' (the login page)' if login else ''}"


def par_required(t: Target) -> tuple[bool, str]:
    response = t.http().get(t.endpoint("authorization_endpoint"), params={
        "client_id": t.client_id, "response_type": "code id_token", "scope": "openid",
        "redirect_uri": t.redirect_uri, "request": t.request_object()})
    ok, seen = refused(response)
    return ok, f"a request by value: {seen}"


def request_uri_lifespan(t: Target) -> tuple[bool, str]:
    response = t.http().post(t.endpoint("pushed_authorization_request_endpoint"),
                             data={**t.client_auth(), "request": t.request_object()})
    if response.status_code != 201:
        raise ProbeError(f"PAR: {response.status_code} {response.text[:200]}")
    seconds = response.json().get("expires_in")
    return isinstance(seconds, int) and seconds >= 120, f"expires_in {seconds}"


def expired_token_refused(t: Target) -> tuple[bool, str]:
    token = t.client_token()
    consent = t.own_consent(token)
    before = t.api("GET", f"{CONSENTS}/{consent}", token)
    if before.status_code != 200:
        raise ProbeError(f"control: its own consent with a valid token: {before.status_code}")
    # Past exp, with a second's margin for the clocks.
    t.sleep(max(0.0, claims_of(token)["exp"] - time.time()) + 2)
    after = t.api("GET", f"{CONSENTS}/{consent}", token)
    return after.status_code == 401, f"valid: 200; expired: {after.status_code}"


def own_consents_only(t: Target) -> tuple[bool, str]:
    token = t.client_token()
    mine = t.own_consent(token)
    if (status := t.api("GET", f"{CONSENTS}/{mine}", token).status_code) != 200:
        raise ProbeError(f"control: its own consent: {status}")
    seed = t.http().get(f"{t.internal}/mock/seed").raise_for_status().json()
    theirs = seed["customers"][0]["consents"][0]  # the walk's client's (TRANSMITTER_SEED_CLIENT)
    status = t.api("GET", f"{CONSENTS}/{theirs}", token).status_code
    return status in (403, 404), f"its own: 200; another client's: {status}"


def payment_consent_message() -> dict:
    """An immediate Pix of one real from the payer (Payments API 5.0.0), today in Brasília."""
    today = datetime.now(BRASILIA).date().isoformat()
    return {"data": {
        "loggedUser": {"document": {"identification": realm_module.PAYER_CPF, "rel": "CPF"}},
        "creditor": {"personType": "PESSOA_NATURAL", "cpfCnpj": "58764789000", "name": "Marco Antonio de Brito"},
        "payment": {"type": "PIX", "currency": "BRL", "amount": "1.00", "date": today,
                    "details": {"localInstrument": "MANU", "creditorAccount": dict(CREDITOR_ACCOUNT)}},
    }}


def pix_message(consent: str) -> dict:
    """The Pix of payment_consent_message, naming `consent`; endToEndId of now, in UTC (Payments
    API 5.0.0)."""
    now = datetime.now(timezone.utc)
    return {"data": [{"endToEndId": f"E{CREDITOR_ACCOUNT['ispb']}{now.strftime('%Y%m%d%H%M')}{secrets.token_hex(6)[:11]}",
                      "localInstrument": "MANU", "payment": {"amount": "1.00", "currency": "BRL"},
                      "creditorAccount": dict(CREDITOR_ACCOUNT), "cnpjInitiator": INITIATOR, "consentId": consent}]}


def payment_request_claims(t: Target) -> tuple[bool, str]:
    t.payment_consent()
    elsewhere = f"{t.gateway}/open-banking/accounts/v2/accounts"
    response = t.payments("/consents", t.client_token("payments"), t.signed(payment_consent_message(), elsewhere))
    return response.status_code == 403, f"for the endpoint: 201; aud of another endpoint: {response.status_code}"


def payment_jti_once(t: Target) -> tuple[bool, str]:
    token = t.client_token("payments")
    body = t.signed(payment_consent_message(), f"{t.gateway}{PAYMENTS}/consents")
    first = t.payments("/consents", token, body)
    if first.status_code != 201:
        raise ProbeError(f"control: the first message: {first.status_code} {first.text[:200]}")
    again = t.payments("/consents", token, body)
    return again.status_code == 403, f"first: 201; the same jti again: {again.status_code}"


def payments_scope(t: Target) -> tuple[bool, str]:
    t.payment_consent()
    response = t.payments("/consents", t.client_token("consents"),
                          t.signed(payment_consent_message(), f"{t.gateway}{PAYMENTS}/consents"))
    return response.status_code == 403, f"scope payments: 201; scope consents: {response.status_code}"


def payment_consent_binding(t: Target) -> tuple[bool, str]:
    mine, other = t.payment_consent(), t.payment_consent()
    mine_token, other_token = t.customer_token(mine), t.customer_token(other)
    url = f"{t.gateway}{PAYMENTS}/pix/payments"
    crossed = t.payments("/pix/payments", mine_token, t.signed(pix_message(other), url))
    if crossed.status_code == 201:
        return False, "a Pix naming another consent than the token's: 201"
    own = t.payments("/pix/payments", other_token, t.signed(pix_message(other), url))
    if own.status_code != 201:
        raise ProbeError(f"control: the other consent with its own token: {own.status_code} {own.text[:200]}")
    return True, f"naming another consent: {crossed.status_code}; that consent with its own token: 201"


CHECKS: dict[str, Callable[[Target], tuple[bool, str]]] = {
    "par-required": par_required, "request-uri-lifespan": request_uri_lifespan,
    "expired-token-refused": expired_token_refused, "own-consents-only": own_consents_only,
    "payment-request-claims": payment_request_claims, "payment-jti-once": payment_jti_once,
    "payments-scope": payments_scope, "payment-consent-binding": payment_consent_binding,
}


def selected(probe_set: str = "all") -> list[Probe]:
    """The probes of a run: all of them, or `fapi`, those of FAPI-BR's gaps (the gaps of the
    accounts flavour), as CI's runs of those gaps take them (decision 58)."""
    if probe_set == "all":
        return list(PROBES.values())
    if probe_set == "fapi":
        return [p for p in PROBES.values() if variants.VARIANTS[p.gap].flavours == ("accounts",)]
    raise ValueError(f"unknown PROBE_SET {probe_set}")


def run_all(target: Target, checks: dict[str, Callable[[Target], tuple[bool, str]]] = CHECKS,
            probe_set: str = "all") -> list[dict]:
    results = []
    for probe in selected(probe_set):
        start = time.monotonic()
        try:
            passed, observed = checks[probe.id](target)
            outcome = "passed" if passed else "failed"
        except (ProbeError, httpx.HTTPError, KeyError, ValueError) as exc:
            outcome, observed = "error", f"{type(exc).__name__}: {exc}"
        results.append({"probe": probe.id, "requirement": probe.requirement, "gap": probe.gap,
                        "outcome": outcome, "observed": observed, "seconds": round(time.monotonic() - start, 1)})
    return results


def main(variant: str | None) -> int:
    """The probes against the deployed servers. Exits 0 when every probe made its point (passed
    or failed); a failure is the run's finding, judged by the report (report.py)."""
    target = Target(issuer=os.environ["ISSUER"], gateway=os.environ["GATEWAY"].rstrip("/"),
                    internal=os.environ["TRANSMITTER_INTERNAL"].rstrip("/"),
                    directory=Path(os.environ.get("PROBE_DIR", "/probe")))
    results = run_all(target, probe_set=os.environ.get("PROBE_SET") or "all")
    for r in results:
        print("PROBE " + json.dumps(r))
    label = variants.label(variant)
    print("PROBES " + json.dumps({**label, "probes": results}))
    return 1 if any(r["outcome"] == "error" for r in results) else 0


def summary(results: list[dict[str, Any]]) -> dict[str, list[str]]:
    return {o: [r["probe"] for r in results if r["outcome"] == o] for o in ("passed", "failed", "error")}


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main(os.environ.get("VARIANT") or None))
