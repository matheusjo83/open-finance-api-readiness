"""The walk's payments over the clean transmitter (decision 54) and the signature rules: each
scenario gets the answer it was made for, the exchange log keeps the decoded messages, and each
signature rule notices what it names."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta

import pytest

from contract_validator.rules import Exchange, check
from contract_validator.signatures import Messages, Signer
from contract_validator.spec import spec_for
from contract_validator.telemetry import run_receiver

from .conftest import NOW, RUN_ID, zero_rates

PAYMENTS = "/open-banking/payments/v5"


def messages_of(e: dict, field: str) -> dict | None:
    return json.loads(e[field]) if e[field] else None


@pytest.fixture(scope="module")
def clean(validate_module):
    return validate_module(zero_rates())


@pytest.fixture(scope="module")
def validate_module(specs, signing):
    """validate() once for the module (the walk takes a few seconds)."""
    import httpx2
    from starlette.testclient import TestClient

    from contract_validator.results import MemoryStore
    from contract_validator.validate import run
    from defect_proxy.app import create_app as create_proxy
    from defect_proxy.labels import LabelSink
    from defect_proxy.labels import MemoryStore as LabelStore

    from .conftest import RUN_ID, Run, make_transmitter, make_walker, proxy_signer

    clients = []

    def make(rates):
        labels = LabelStore()
        proxy = create_proxy(httpx2.ASGITransport(app=make_transmitter(signing)), seed=42, rates=rates,
                             sink=LabelSink(labels, run_id=RUN_ID), flush_seconds=3600, signer=proxy_signer(signing))
        client = TestClient(proxy)
        client.__enter__()
        clients.append(client)
        store = MemoryStore()
        summary = run(client, specs, store, walker=make_walker(client, signing))
        client.post("/_proxy/flush")
        return Run(summary, store.records("contract/"), store.records("exchanges/"), labels.records(),
                   store.records("pcm/client/"), labels.records("pcm/server/"), labels.records("pcm/payment-status/"))

    yield make
    for client in clients:
        client.__exit__(None, None, None)


def payments(run) -> list[dict]:
    return [e for e in sorted(run.exchanges, key=lambda e: e["seq"]) if e["path"].startswith(PAYMENTS)]


def answers(run, operation: str) -> list[tuple[int, str | None]]:
    """(status, the message's status or first error code) of each exchange of the operation."""
    out = []
    for e in payments(run):
        if e["operation"] != operation:
            continue
        message = messages_of(e, "response_message") or {}
        data = message.get("data")
        if isinstance(data, list):
            data = data[0] if data else {}
        errors = message.get("errors") or (json.loads(e["response_body"]).get("errors") if e["status"] >= 400 and not e["response_message"] else None)
        out.append((e["status"], errors[0]["code"] if errors else (data or {}).get("status")))
    return out


def test_every_scenario_gets_its_answer(clean):
    created = answers(clean, "paymentsPostConsents")
    refusals = [a for a in created if a[0] == 422]
    assert [code for _, code in refusals] == ["FORMA_PAGAMENTO_INVALIDA", "DATA_PAGAMENTO_INVALIDA", "FORMA_PAGAMENTO_INVALIDA",
                                              "DETALHE_PAGAMENTO_INVALIDO", "PROPOSITO_INVALIDO", "PARAMETRO_NAO_INFORMADO"]
    assert all(a == (201, "AWAITING_AUTHORISATION") for a in created if a[0] != 422)
    paid = answers(clean, "paymentsPostPixPayments")
    # Five settled (one per customer), the first's repeat (the same payment) and its other body,
    # the divergent, beyond the balance, the scheduled, the company's pending then approved, and
    # last the scheduled one left SCHD.
    assert [s for s, _ in paid] == [201, 201, 422, 201, 201, 201, 201, 422, 201, 201, 422, 201, 201]
    assert {code for s, code in paid if s == 422} == {"ERRO_IDEMPOTENCIA", "PAGAMENTO_DIVERGENTE_CONSENTIMENTO",
                                                       "CONSENTIMENTO_PENDENTE_AUTORIZACAO"}
    finals = [code for _, code in answers(clean, "paymentsGetPixPaymentsPaymentId")]
    assert finals.count("ACSC") == 6 and "RJCT" in finals and "SCHD" in finals and "CANC" in finals
    cancels = answers(clean, "paymentsPatchPixPaymentsPaymentId")
    assert cancels == [(422, "PAGAMENTO_NAO_PERMITE_CANCELAMENTO"), (200, "CANC")]
    assert answers(clean, "paymentsPatchPixPaymentsConsentId") == [(422, "PAGAMENTO_NAO_PERMITE_CANCELAMENTO")]
    reads = [code for _, code in answers(clean, "paymentsGetConsentsConsentId")]
    assert {"AWAITING_AUTHORISATION", "AUTHORISED", "CONSUMED", "PARTIALLY_ACCEPTED"} <= set(reads)


def test_the_repeat_is_the_same_payment(clean):
    created = [e for e in payments(clean) if e["operation"] == "paymentsPostPixPayments" and e["status"] == 201]
    ids = [messages_of(e, "response_message")["data"][0]["paymentId"] for e in created]
    assert ids[0] == ids[1] and len(set(ids)) == len(ids) - 1


def test_the_settlement_is_read_after_it(clean):
    """Every customer's accounts read again under a new data consent, after the payment: the
    balance of the account it came from is lower by the payment's amount."""
    ordered = sorted(clean.exchanges, key=lambda e: e["seq"])
    first_payment = next(e["seq"] for e in ordered if e["path"].startswith(PAYMENTS))
    balances = [e for e in ordered if e["operation"] == "accountsGetAccountsAccountIdBalances" and e["status"] == 200]
    before = {e["path"]: json.loads(e["response_body"])["data"]["availableAmount"]["amount"]
              for e in balances if e["seq"] < first_payment}
    after = {e["path"]: json.loads(e["response_body"])["data"]["availableAmount"]["amount"]
             for e in balances if e["seq"] > first_payment}
    assert after and set(after) <= set(before)  # the customers' accounts (not the companies')
    lowered = {p for p in after if float(after[p]) < float(before[p])}
    assert len(lowered) == 5  # one checking account per customer, 1.00 each (the first customer: once)
    assert all(round(float(before[p]) - float(after[p]), 2) == 1.00 for p in lowered)


def test_the_log_keeps_the_decoded_messages(clean):
    e = next(e for e in payments(clean) if e["operation"] == "paymentsPostConsents" and e["status"] == 201)
    request, response = messages_of(e, "request_message"), messages_of(e, "response_message")
    assert set(request) >= {"aud", "iss", "jti", "iat", "data"} and request["aud"].endswith(f"{PAYMENTS}/consents")
    assert response["data"]["consentId"] and response["iss"]
    assert e["request_headers"]["x-idempotency-key"]
    assert all(r["verdict"] == "pass" for r in clean.results if r["path"].startswith(PAYMENTS))


# --- the signature rules ----------------------------------------------------------------------


@pytest.fixture
def parties(signing):
    transmitter = signing["transmitter"]
    receiver = Signer.from_jwk(run_receiver(RUN_ID), signing["receiver_jwk"])
    directory = {transmitter.organisation_id: transmitter.public_jwks()}
    return transmitter, receiver, directory


def response(token: str | bytes, status: int = 200, content_type: str = "application/jwt") -> Exchange:
    body = token.encode() if isinstance(token, str) else token
    return Exchange(method="GET", path=f"{PAYMENTS}/consents/urn:transmitter:x", query="",
                    request_headers={"x-fapi-interaction-id": "8c3c6c2a-0e4b-4f8e-9f65-6d1bdbb7a3f1"},
                    request_body=None, status=status,
                    headers={"content-type": content_type, "x-fapi-interaction-id": "8c3c6c2a-0e4b-4f8e-9f65-6d1bdbb7a3f1",
                             "x-v": "5.0.0"}, body=body)


def consent_message() -> dict:
    return {"data": {"consentId": "urn:transmitter:x", "creationDateTime": "2026-11-16T12:00:00Z",
                     "expirationDateTime": "2026-11-16T12:05:00Z", "statusUpdateDateTime": "2026-11-16T12:00:00Z",
                     "status": "AWAITING_AUTHORISATION", "loggedUser": {"document": {"identification": "12345678901", "rel": "CPF"}},
                     "creditor": {"personType": "PESSOA_NATURAL", "cpfCnpj": "58764789000", "name": "Recebedor"},
                     "payment": {"type": "PIX", "date": "2026-11-16", "currency": "BRL", "amount": "1.00",
                                 "details": {"localInstrument": "MANU", "creditorAccount": {
                                     "ispb": "12345678", "number": "1234567890", "accountType": "CACC"}}}},
            "links": {"self": "https://transmitter.ofb.svc/open-banking/payments/v5/consents/urn:transmitter:x"},
            "meta": {"requestDateTime": "2026-11-16T12:00:00Z"}}


def rules_of(specs, parties, ex: Exchange) -> set[str]:
    transmitter, receiver, directory = parties
    messages = Messages(receiver, directory, lambda: NOW, transmitter.organisation_id)
    _, findings = check(spec_for(specs, ex.path), ex, messages)
    return {f.rule for f in findings}


def test_a_well_signed_response_passes(specs, parties):
    transmitter, receiver, _ = parties
    assert rules_of(specs, parties, response(transmitter.sign(consent_message(), receiver.organisation_id, NOW))) == set()


@pytest.mark.parametrize("break_it, rule", [
    ("unsigned", "signature.present"),
    ("other key", "signature.valid"),
    ("tampered", "signature.valid"),
    ("aud", "signature.claims"),
    ("iss", "signature.claims"),
    ("iat", "signature.claims"),
    ("jti", "signature.claims"),
])
def test_each_signature_rule(specs, parties, break_it, rule):
    from transmitter import jws

    transmitter, receiver, _ = parties
    body = consent_message()
    if break_it == "unsigned":
        ex = response(json.dumps(body), content_type="application/json; charset=utf-8")
    else:
        token = {
            "other key": lambda: jws.Signer.generate(transmitter.organisation_id, transmitter.kid).sign(body, receiver.organisation_id, NOW),
            "tampered": lambda: (lambda t: t[:-8] + ("A" * 8 if not t.endswith("A" * 8) else "B" * 8))(
                transmitter.sign(body, receiver.organisation_id, NOW)),
            "aud": lambda: transmitter.sign(body, str(uuid.uuid4()), NOW),
            # The transmitter's key, another organisation in iss.
            "iss": lambda: transmitter.sign({**body, "iss": str(uuid.uuid4())}, receiver.organisation_id, NOW),
            "iat": lambda: transmitter.sign(body, receiver.organisation_id, NOW - timedelta(seconds=61)),
            "jti": lambda: transmitter.sign(body, receiver.organisation_id, NOW, jti="not-a-uuid"),
        }[break_it]()
        ex = response(token)
    assert rule in rules_of(specs, parties, ex)


def test_a_jti_seen_twice_is_a_finding(specs, parties):
    transmitter, receiver, directory = parties
    token = transmitter.sign(consent_message(), receiver.organisation_id, NOW)
    messages = Messages(receiver, directory, lambda: NOW, transmitter.organisation_id)
    spec = spec_for(specs, f"{PAYMENTS}/consents/x")
    assert {f.rule for f in check(spec, response(token), messages)[1]} == set()
    assert {f.rule for f in check(spec, response(token), messages)[1]} == {"signature.claims"}


def test_the_holder_reports_each_payments_states(clean):
    """The proxy writes the payment status reports from the transmitter's record at the walk's
    flush (v3.1.0): one label per payment, every change reported when no class is drawn."""
    assert len(clean.status_labels) == 9 and all(l["defect_class"] is None for l in clean.status_labels)
    reported = [(r["report"]["paymentType"], r["report"]["paymentStatus"]) for r in clean.status_reports]
    assert sorted(reported) == sorted([("IMMEDIATE", "ACSC")] * 6 + [("IMMEDIATE", "RJCT")]
                                      + [("SCHEDULED", "SCHD"), ("SCHEDULED", "CANC"), ("SCHEDULED", "SCHD")])
    paid = {e["paymentId"] for r in clean.client_reports for e in (r["report"]["additionalInfo"].get("paymentList") or [])}
    assert {r["report"]["paymentId"] for r in clean.status_reports} == paid
    assert {r["report"]["clientOrgId"] for r in clean.status_reports} == {r["report"]["clientOrgId"] for r in clean.client_reports}


def test_the_payments_the_proxy_made_up_are_reported_too(validate_module):
    """With the payment classes on, the proxy answers some payments the transmitter never had
    (idempotency-ignored, payment-diverges-accepted, ...): it reports them as a holder that
    accepted them would, so every payment of the client's reports has its status reports, and a
    business defect is not a reporting one too."""
    classes = ["idempotency-ignored", "idempotency-conflict-accepted", "payment-diverges-accepted", "pending-approval-paid"]
    run = validate_module({**zero_rates(), **{c: 1.0 for c in classes}})
    paid = {e["paymentId"] for r in run.client_reports for e in (r["report"]["additionalInfo"].get("paymentList") or [])}
    reported = {r["report"]["paymentId"] for r in run.status_reports}
    labelled = {l["interaction_id"].split(":", 1)[1] for l in run.status_labels}
    made_up = {l["defect_detail"].split(" -> ")[1].split(" ")[0] for l in run.labels
               if l["defect_class"] == "idempotency-ignored" and l["defect_detail"]}
    assert made_up and made_up <= paid
    assert paid == reported == labelled
