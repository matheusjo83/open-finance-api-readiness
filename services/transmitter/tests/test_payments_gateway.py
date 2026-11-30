"""The Payments API through the gateway (decision 54): the client's organisation is its
certificate's, which signs its messages and receives the responses; client_credentials with
scope `payments` for the consents and the queries, the customer's token with `consent:<id>` for
the payment; a client sees only its own payment consents."""

from __future__ import annotations

import uuid

import jwt
import pytest
from fastapi.testclient import TestClient

from transmitter import jws
from transmitter.app import PAYMENTS, create_app
from transmitter.security import Verifier

from .conftest import CheckedClient
from .test_payments import consent_data, key, payment_data
from .test_security import AUDIENCE, ISSUER, Issuer, gateway


@pytest.fixture
def issuer(clock) -> Issuer:
    return Issuer(clock)


@pytest.fixture
def clients(issuer) -> dict:
    """name -> (client id, certificate, signer of its organisation)."""
    return {name: (f"ofar-{name}", issuer.certificate(f"org-{name}"), jws.Signer.generate(f"org-{name}", f"{name}-sig"))
            for name in ("client1", "client2")}


@pytest.fixture
def app(clock, issuer, clients, keys):
    verifier = Verifier(issuer=ISSUER, audience=AUDIENCE, jwks=issuer.jwks, introspect=issuer.introspect, clock=clock)
    directory = jws.Directory.from_jwks({signer.organisation_id: signer.public_jwks() for _, _, signer in clients.values()})
    return create_app(seed=42, customers=5, clock=clock, verifier=verifier, signer=keys["transmitter"], directory=directory)


def client_api(app, specs, clock, keys, clients, name: str) -> CheckedClient:
    return CheckedClient(TestClient(app), specs, clock, clients[name][2], keys["transmitter"])


@pytest.fixture
def today(clock):
    from transmitter.payments import brasilia_day
    return brasilia_day(clock())


def test_the_payment_flow(app, specs, clock, keys, clients, issuer, seed, today):
    api = client_api(app, specs, clock, keys, clients, "client1")
    client_id, cert, _ = clients["client1"]
    cpf = seed["customers"][0]["cpf"]
    cc = issuer.token(client_id, cert, "payments")
    created = api.post(f"{PAYMENTS}/consents", token=cc, signed=consent_data(cpf, day=today),
                       headers={**gateway(cert), **key()})
    assert created.status_code == 201
    consent_id = api.last_message["data"]["consentId"]
    assert api.client.post(f"/mock/consents/{consent_id}/authorise", json={"cpf": cpf}).status_code == 200
    customer = issuer.token(client_id, cert, f"openid payments consent:{consent_id}")
    paid = api.post(f"{PAYMENTS}/pix/payments", token=customer, signed=payment_data(today), headers={**gateway(cert), **key()})
    assert paid.status_code == 201
    payment_id = api.last_message["data"][0]["paymentId"]
    read = api.get(f"{PAYMENTS}/pix/payments/{payment_id}", token=cc, headers=gateway(cert))
    assert read.status_code == 200 and api.last_message["data"]["paymentId"] == payment_id


def test_a_client_sees_only_its_own_consents(app, specs, clock, keys, clients, issuer, seed, today):
    api1 = client_api(app, specs, clock, keys, clients, "client1")
    api2 = client_api(app, specs, clock, keys, clients, "client2")
    (id1, cert1, _), (id2, cert2, _) = clients["client1"], clients["client2"]
    cpf = seed["customers"][0]["cpf"]
    assert api1.post(f"{PAYMENTS}/consents", token=issuer.token(id1, cert1, "payments"), signed=consent_data(cpf, day=today),
                     headers={**gateway(cert1), **key()}).status_code == 201
    consent_id = api1.last_message["data"]["consentId"]
    other = api2.get(f"{PAYMENTS}/consents/{consent_id}", token=issuer.token(id2, cert2, "payments"), headers=gateway(cert2))
    assert other.status_code == 403
    assert api1.client.post(f"/mock/consents/{consent_id}/authorise", json={"cpf": cpf}).status_code == 200
    stolen = api2.post(f"{PAYMENTS}/pix/payments", token=issuer.token(id2, cert2, f"openid payments consent:{consent_id}"),
                       signed=payment_data(today), headers={**gateway(cert2), **key()})
    assert stolen.status_code == 401


def test_the_message_is_the_certificates_organisations(app, specs, clock, keys, clients, issuer, seed, today):
    """client2's key under client1's certificate: not a key of the caller's organisation."""
    api = client_api(app, specs, clock, keys, clients, "client2")
    client_id, cert, _ = clients["client1"]
    response = api.post(f"{PAYMENTS}/consents", token=issuer.token(client_id, cert, "payments"),
                        signed=consent_data(seed["customers"][0]["cpf"], day=today),
                        headers={**gateway(cert), **key()}, check_request=False)
    assert response.status_code == 400 and response.json()["errors"][0]["code"] == "BAD_SIGNATURE"


def test_the_consents_need_the_payments_scope(app, specs, clock, keys, clients, issuer, seed, today):
    api = client_api(app, specs, clock, keys, clients, "client1")
    client_id, cert, _ = clients["client1"]
    response = api.post(f"{PAYMENTS}/consents", token=issuer.token(client_id, cert, "consents"),
                        signed=consent_data(seed["customers"][0]["cpf"], day=today), headers={**gateway(cert), **key()})
    assert response.status_code == 403


PAYMENT_DEFECTS = ["request-signature-unchecked", "request-claims-unchecked", "jti-replay-accepted",
                   "response-wrong-key", "response-claims-wrong", "payments-scope-unchecked", "payment-consent-unbound"]


@pytest.mark.parametrize("defect", [None, *PAYMENT_DEFECTS])
def test_each_payment_defect_skips_its_check_only(defect, clock, issuer, clients, keys, seed, today):
    """The security layer's payment variants (TRANSMITTER_DEFECTS, stage 4 of item 21): each one
    lets through what its check refuses, and still refuses the others."""
    verifier = Verifier(issuer=ISSUER, audience=AUDIENCE, jwks=issuer.jwks, introspect=issuer.introspect, clock=clock,
                        defects=frozenset({defect} if defect else ()))
    directory = jws.Directory.from_jwks({signer.organisation_id: signer.public_jwks() for _, _, signer in clients.values()})
    http = TestClient(create_app(seed=42, customers=5, clock=clock, verifier=verifier, signer=keys["transmitter"],
                                 directory=directory))
    client_id, cert, signer = clients["client1"]
    cpf = seed["customers"][0]["cpf"]
    url = f"http://testserver{PAYMENTS}/consents"

    def send(path: str, scope: str, raw: str):
        return http.post(path, content=raw, headers={"Authorization": f"Bearer {issuer.token(client_id, cert, scope)}",
                                                     "Content-Type": "application/jwt",
                                                     "x-fapi-interaction-id": str(uuid.uuid4()),
                                                     **gateway(cert), **key()})

    def consent(raw: str | None = None, scope: str = "payments"):
        return send(f"{PAYMENTS}/consents", scope, raw or signer.sign(consent_data(cpf, day=today), url, clock()))

    def authorised() -> str:
        consent_id = jws.strip(jwt_payload(consent().text))["data"]["consentId"]
        assert http.post(f"/mock/consents/{consent_id}/authorise", json={"cpf": cpf}).status_code == 200
        return consent_id

    def published_key(response) -> dict | None:
        """The response's claims if it verifies with the transmitter's published key."""
        published = jws.Directory.from_jwks({keys["transmitter"].organisation_id: keys["transmitter"].public_jwks()})
        try:
            return jwt.decode(response.text, published.key(keys["transmitter"].organisation_id, jws.header(response.text)["kid"]),
                              algorithms=["PS256"], options={"verify_aud": False})
        except jwt.PyJWTError:
            return None

    stranger = jws.Signer.generate(signer.organisation_id, signer.kid)
    jti = str(uuid.uuid4())
    repeated = [consent(signer.sign(consent_data(cpf, day=today), url, clock(), jti=jti)) for _ in range(2)]
    first, second = authorised(), authorised()
    unbound = send(f"{PAYMENTS}/pix/payments", f"openid payments consent:{first}",
                   signer.sign(payment_data(today, consentId=second), f"http://testserver{PAYMENTS}/pix/payments", clock()))
    clean = consent()
    cases = {
        "request-signature-unchecked": consent(stranger.sign(consent_data(cpf, day=today), url, clock())).status_code == 201,
        "request-claims-unchecked": consent(signer.sign(consent_data(cpf, day=today), "https://elsewhere/x", clock())).status_code == 201,
        "jti-replay-accepted": [r.status_code for r in repeated] == [201, 201],
        "response-wrong-key": clean.status_code == 201 and published_key(clean) is None,
        "response-claims-wrong": clean.status_code == 201 and (published_key(clean) or {}).get("iss") not in (
            None, keys["transmitter"].organisation_id),
        "payments-scope-unchecked": consent(scope="consents").status_code == 201,
        "payment-consent-unbound": unbound.status_code == 201,
    }
    assert cases == {k: k == defect for k in cases}


def jwt_payload(token: str) -> dict:
    return jwt.decode(token, options={"verify_signature": False})


def test_the_keystore_publishes_the_directory(clock, issuer, clients, keys):
    directory = jws.Directory.from_jwks({signer.organisation_id: signer.public_jwks() for _, _, signer in clients.values()})
    http = TestClient(create_app(seed=42, customers=5, clock=clock, signer=keys["transmitter"], directory=directory))
    organisation = clients["client1"][2].organisation_id
    published = http.get(f"/mock/keystore/{organisation}/application.jwks")
    assert published.status_code == 200
    assert [k["kid"] for k in published.json()["keys"]] == ["client1-sig"]
    assert "d" not in published.json()["keys"][0]
    assert http.get("/mock/keystore/nobody/application.jwks").status_code == 404
