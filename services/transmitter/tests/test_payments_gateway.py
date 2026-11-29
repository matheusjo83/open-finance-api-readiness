"""The Payments API through the gateway (decision 54): the client's organisation is its
certificate's, which signs its messages and receives the responses; client_credentials with
scope `payments` for the consents and the queries, the customer's token with `consent:<id>` for
the payment; a client sees only its own payment consents."""

from __future__ import annotations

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
