"""The Payments API's classes on their own (decision 56): the draw key, the rates, what the proxy
remembers and the cases the walk in process does not reach (its payments settle at once). The
classes over the whole walk, each found by its rule or passing the contract, are the validator's
tests."""

import asyncio
import json
import random
from decimal import Decimal

import jwt
import pytest

from defect_proxy.catalogue import BY_ID, Exchange
from defect_proxy.jws import Signer, decode, unsigned
from defect_proxy.payment_defects import PAYMENT_CATALOGUE, Hidden, Memory, settlement_follow_up
from defect_proxy.selection import parse_rates, request_key, route_total

PAYMENTS = "/open-banking/payments/v5"
ACCOUNTS = "/open-banking/accounts/v2"


def exchange(route: str, path: str, status: int = 200, message: dict | None = None, body=None,
             memory: Memory | None = None, method: str = "GET", headers: dict | None = None) -> Exchange:
    return Exchange(method=method, path=path, route=route, query=[], request_headers=headers or {}, status=status,
                    headers={"content-type": "application/jwt", "x-fapi-interaction-id": "i"}, body=body,
                    upstream_status=status, message=message, memory=memory)


@pytest.fixture(scope="module")
def signer() -> Signer:
    return Signer("transmitter-msg", Signer.other_key())


def claims(**data) -> dict:
    return {"aud": "receiver", "iss": "transmitter", "jti": "3f0b1c1e-6f43-4c56-9a0e-2b8f3b9d1a11", "iat": 1_800_000_000, **data}


def test_a_payment_route_draws_by_its_occurrence_not_its_ids():
    first = exchange("payments.read", f"{PAYMENTS}/pix/payments/PAY-aaa")
    other = exchange("payments.read", f"{PAYMENTS}/pix/payments/PAY-bbb")
    assert request_key(42, first) == request_key(42, other) == "42|GET|payments.read"
    assert request_key(42, first, 2) == "42|GET|payments.read|2"
    data = exchange("accounts.balances", f"{ACCOUNTS}/accounts/a1/balances")
    assert request_key(42, data) == f"42|GET|{ACCOUNTS}/accounts/a1/balances||"


def test_the_rates_of_a_payment_route_add_up_to_one():
    off = {c: 0 for c in ("unsigned-response", "idempotency-ignored", "idempotency-conflict-accepted",
                          "payment-diverges-accepted", "pending-approval-paid", "consent-not-consumed",
                          "status-regression", "cancellation-wrongly-accepted")}
    assert parse_rates(json.dumps({**off, "bad-signature": 0.5, "wrong-claims": 0.5}))["bad-signature"] == 0.5
    with pytest.raises(ValueError, match="payments"):
        parse_rates(json.dumps({**off, "bad-signature": 0.6, "wrong-claims": 0.5}))


def test_the_classes_of_a_payment_request_count_once(signer):
    """The four classes of POST /pix/payments never apply to one response: their rates count once,
    at the highest (stage 3's defaults: 0.5 each)."""
    rates = parse_rates(None)
    assert route_total(rates, "payments.create") == pytest.approx(0.06 + 0.5)
    assert all(rates[c] == 0.5 for c in ("idempotency-ignored", "idempotency-conflict-accepted",
                                         "payment-diverges-accepted", "pending-approval-paid"))
    with pytest.raises(ValueError, match="payments.create"):
        parse_rates('{"pending-approval-paid": 0.95}')
    examples = {"payments.create": [exchange("payments.create", f"{PAYMENTS}/pix/payments", status=s, message=m,
                                             memory=Memory(signer=signer), method="POST")
                                    for s, m in ((201, claims(data=[{"paymentId": "P"}])),
                                                 (422, claims(errors=[{"code": "ERRO_IDEMPOTENCIA"}])),
                                                 (422, claims(errors=[{"code": "PAGAMENTO_DIVERGENTE_CONSENTIMENTO"}])),
                                                 (422, claims(errors=[{"code": "CONSENTIMENTO_PENDENTE_AUTORIZACAO"}])))]}
    group = [d for d in PAYMENT_CATALOGUE if d.exclusive == "payments.create"]
    assert len(group) == 4
    for ex in examples["payments.create"]:
        ex.memory.keys["k"] = "P"
        ex.request_headers["x-idempotency-key"] = "k"
        assert sum(d.applies(ex) for d in group) <= 1


def test_without_the_transmitters_key_no_message_is_changed():
    ex = exchange("payments.read", f"{PAYMENTS}/pix/payments/P", message=claims(data={"status": "ACSC"}),
                  memory=Memory(signer=None))
    assert not any(BY_ID[c].applies(ex) for c in ("bad-signature", "wrong-claims", "unsigned-response"))


def test_a_message_signed_again_verifies_and_alg_none_does_not(signer):
    token = signer.sign(claims(data={"status": "ACSC"}))
    assert jwt.decode(token, signer.key.public_key(), algorithms=["PS256"], options={"verify_aud": False, "verify_iat": False})["data"]
    assert jwt.get_unverified_header(token) == {"alg": "PS256", "kid": "transmitter-msg", "typ": "JWT"}
    none = unsigned(claims(data={}))
    assert none.endswith(".") and decode(none)["iss"] == "transmitter"


def test_the_poll_goes_back(signer):
    memory = Memory(signer=signer)
    memory.payment_seen({"paymentId": "P", "status": "RCVD"})
    memory.payment_seen({"paymentId": "P", "status": "ACCP"})
    ex = exchange("payments.read", f"{PAYMENTS}/pix/payments/P",
                  message=claims(data={"paymentId": "P", "status": "ACSC"}), memory=memory)
    defect = BY_ID["status-regression"]
    assert defect.applies(ex)
    injection = asyncio.run(defect.inject(ex, random.Random(1), None))
    assert injection.variant == "poll-back" and ex.message["data"]["status"] == "RCVD"
    # The first read after the creation has nothing to go back from.
    fresh = Memory(signer=signer)
    fresh.payment_seen({"paymentId": "Q", "status": "RCVD"})
    assert not defect.applies(exchange("payments.read", f"{PAYMENTS}/pix/payments/Q",
                                       message=claims(data={"paymentId": "Q", "status": "ACCP"}), memory=fresh))


def test_a_repeated_jti_is_one_already_served(signer):
    memory = Memory(signer=signer, jtis=["11111111-1111-4111-8111-111111111111"])
    ex = exchange("payments.read", f"{PAYMENTS}/pix/payments/P", message=claims(data={}), memory=memory)
    seen = set()
    for seed in range(40):
        ex.message = claims(data={})
        seen.add(asyncio.run(BY_ID["wrong-claims"].inject(ex, random.Random(seed), None)).variant)
        if ex.message["jti"] != claims()["jti"]:
            assert ex.message["jti"] == memory.jtis[0]
    assert seen == {"aud", "iss", "iat", "jti"}


def test_a_jti_served_as_json_is_not_one_to_repeat():
    """unsigned-response serves the message as JSON: the receiver never saw its jti."""
    memory = Memory()
    signed = exchange("payments.read", f"{PAYMENTS}/pix/payments/P", message=claims(data={}))
    memory.observe(signed, "k1", 0.0)
    plain = exchange("payments.read", f"{PAYMENTS}/pix/payments/P",
                     message=claims(jti="22222222-2222-4222-8222-222222222222", data={}))
    plain.headers["content-type"] = "application/json"
    memory.observe(plain, "k2", 0.0)
    assert memory.jtis == [claims()["jti"]]


def test_the_settlement_is_drawn_once_when_first_served_settled():
    memory = Memory()
    settled = {"paymentId": "P", "status": "ACSC", "consentId": "C", "statusUpdateDateTime": "2026-11-16T12:00:00Z",
               "payment": {"amount": "1.00", "currency": "BRL"},
               "debtorAccount": {"ispb": "1", "issuer": "0001", "number": "123456", "accountType": "CACC"}}
    ex = exchange("payments.read", f"{PAYMENTS}/pix/payments/P", message=claims(data=settled))
    memory.observe(ex, "42|GET|payments.read|3", 1.0)
    memory.observe(ex, "42|GET|payments.read|4", 1.0)
    assert [h.payment_id for h in memory.hidden] == ["P"]
    never = Memory()
    never.observe(ex, "42|GET|payments.read|3", 0.0)
    assert never.hidden == [] and never.settled == {"P"}


def test_the_hidden_settlement_leaves_balance_and_history_in_agreement():
    memory = Memory(accounts={"a1": ("0001", "123456"), "a2": ("0001", "999999")},
                    hidden=[Hidden("P", "0001", "123456", Decimal("1.00"), "58764789000", "2026-11-16")])
    balance = exchange("accounts.balances", f"{ACCOUNTS}/accounts/a1/balances", memory=memory,
                       body={"data": {"availableAmount": {"amount": "10.00", "currency": "BRL"}}})
    assert settlement_follow_up(balance).variant == "balance"
    assert balance.body["data"]["availableAmount"]["amount"] == "11.00"
    debit = {"transactionId": "a1-P00001", "type": "PIX", "creditDebitType": "DEBITO", "partieCnpjCpf": "58764789000",
             "transactionAmount": {"amount": "1.00", "currency": "BRL"}, "transactionDateTime": "2026-11-16T12:00:00.000Z"}
    other = {**debit, "transactionId": "a1-0002", "transactionDateTime": "2026-11-15T09:00:00.000Z"}
    history = exchange("accounts.transactions", f"{ACCOUNTS}/accounts/a1/transactions", memory=memory,
                       body={"data": [other, debit]})
    assert settlement_follow_up(history).variant == "history"
    assert history.body["data"] == [other]
    # Another account of the same branch, or one the proxy never saw listed, is left alone.
    for account in ("a2", "a3"):
        assert settlement_follow_up(exchange("accounts.balances", f"{ACCOUNTS}/accounts/{account}/balances", memory=memory,
                                             body={"data": {"availableAmount": {"amount": "1", "currency": "BRL"}}})) is None
