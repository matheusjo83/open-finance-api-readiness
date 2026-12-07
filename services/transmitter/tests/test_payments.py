"""The Payments API 5.0.0 (decision 54): signed messages, idempotency, the consent's and the
payment's state machines, the settlement against the Accounts data and multiple approvers. Every
request and response is validated against the pinned specification (conftest)."""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest

from transmitter import jws
from transmitter.app import ACCOUNTS, PAYMENTS
from transmitter.payments import brasilia_day, debtor_account

CREDITOR_ACCOUNT = {"ispb": "12345678", "issuer": "1774", "number": "1234567890", "accountType": "CACC"}
INITIATOR = "12345678000195"


def consent_data(cpf: str, amount: str = "100.00", day=None, schedule=None, cnpj: str | None = None, **details) -> dict:
    payment = {"type": "PIX", "currency": "BRL", "amount": amount,
               "details": {"localInstrument": "MANU", "creditorAccount": dict(CREDITOR_ACCOUNT), **details}}
    if schedule is not None:
        payment["schedule"] = {"single": {"date": schedule.isoformat()}, "additionalInformation": "Pagamento único agendado"}
    else:
        payment["date"] = day.isoformat()
    data = {"loggedUser": {"document": {"identification": cpf, "rel": "CPF"}},
            "creditor": {"personType": "PESSOA_NATURAL", "cpfCnpj": "58764789000", "name": "Marco Antonio de Brito"},
            "payment": payment}
    if cnpj:
        data["businessEntity"] = {"document": {"identification": cnpj, "rel": "CNPJ"}}
    return {"data": data}


def e2e(day, suffix: str = "abcdefghijk") -> str:
    return f"E12345678{day.strftime('%Y%m%d')}1500{suffix}"


def payment_data(day, amount: str = "100.00", **extra) -> dict:
    return {"data": [{"endToEndId": e2e(day), "localInstrument": "MANU",
                      "payment": {"amount": amount, "currency": "BRL"},
                      "creditorAccount": dict(CREDITOR_ACCOUNT), "cnpjInitiator": INITIATOR, **extra}]}


def key() -> dict:
    return {"x-idempotency-key": str(uuid.uuid4())}


@pytest.fixture
def today(clock):
    return brasilia_day(clock())


@pytest.fixture
def person(seed):
    return seed["customers"][0]["cpf"]


def create(api, data: dict, headers: dict | None = None):
    return api.post(f"{PAYMENTS}/consents", signed=data, headers=headers or key())


def message(api) -> dict:
    return api.last_message


def authorised(api, app, data: dict, cpf: str | None = None) -> str:
    assert create(api, data).status_code == 201
    consent_id = message(api)["data"]["consentId"]
    assert api.client.post(f"/mock/consents/{consent_id}/authorise",
                           json={"cpf": cpf} if cpf else None).status_code == 200
    return consent_id


def pay(api, consent_id: str, data: dict, headers: dict | None = None):
    return api.post(f"{PAYMENTS}/pix/payments", token=consent_id, signed=data, headers=headers or key())


def read_consent(api, consent_id: str) -> dict:
    assert api.get(f"{PAYMENTS}/consents/{consent_id}").status_code == 200
    return message(api)["data"]


def read_payment(api, payment_id: str) -> dict:
    assert api.get(f"{PAYMENTS}/pix/payments/{payment_id}").status_code == 200
    return message(api)["data"]


# --- signed messages --------------------------------------------------------------------------


def test_consent_is_created_signed(api, person, today, keys):
    response = create(api, consent_data(person, day=today))
    assert response.status_code == 201 and response.headers["content-type"].startswith("application/jwt")
    assert response.headers["x-v"] == "5.0.0"
    data = message(api)["data"]
    assert data["status"] == "AWAITING_AUTHORISATION" and data["consentId"].startswith("urn:transmitter:")
    assert read_consent(api, data["consentId"])["status"] == "AWAITING_AUTHORISATION"


@pytest.mark.parametrize("break_it, status, code", [
    ("unknown key", 400, "BAD_SIGNATURE"),
    ("not a JWS", 400, "BAD_SIGNATURE"),
    ("aud", 403, "INVALID_CLIENT"),
    ("iss", 403, "INVALID_CLIENT"),
    ("iat", 403, "INVALID_CLIENT"),
    ("jti", 403, "INVALID_CLIENT"),
])
def test_requests_must_be_signed_by_the_caller_for_the_endpoint(api, person, today, clock, break_it, status, code):
    body = consent_data(person, day=today)
    url = f"http://testserver{PAYMENTS}/consents"
    now = clock()
    raw = {
        "unknown key": lambda: jws.Signer.generate(api.receiver.organisation_id, api.receiver.kid).sign(body, url, now),
        "not a JWS": lambda: "not.a.jws",
        "aud": lambda: api.receiver.sign(body, f"http://testserver{PAYMENTS}/pix/payments", now),
        "iss": lambda: jws.Signer(str(uuid.uuid4()), api.receiver.kid, api.receiver.key).sign(body, url, now),
        "iat": lambda: api.receiver.sign(body, url, now - timedelta(seconds=61)),
        "jti": lambda: api.receiver.sign(body, url, now, jti="not-a-uuid"),
    }[break_it]()
    response = api.post(f"{PAYMENTS}/consents", raw=raw, headers=key(), check_request=False)
    assert response.status_code == status and response.json()["errors"][0]["code"] == code


def test_a_jti_is_used_once(api, person, today, clock):
    raw = api.receiver.sign(consent_data(person, day=today), f"http://testserver{PAYMENTS}/consents", clock())
    assert api.post(f"{PAYMENTS}/consents", raw=raw, headers=key(), check_request=False).status_code == 201
    again = api.post(f"{PAYMENTS}/consents", raw=raw, headers=key(), check_request=False)
    assert again.status_code == 403 and again.json()["errors"][0]["code"] == "INVALID_CLIENT"


def test_the_body_must_be_a_jwt_and_the_key_given(api, person, today):
    plain = api.post(f"{PAYMENTS}/consents", json=consent_data(person, day=today), headers=key(), check_request=False)
    assert plain.status_code == 415
    no_key = api.post(f"{PAYMENTS}/consents", signed=consent_data(person, day=today), check_request=False)
    assert no_key.status_code == 400 and no_key.json()["errors"][0]["code"] == "PARAMETRO_NAO_INFORMADO"


# --- idempotency ------------------------------------------------------------------------------


def test_the_same_key_gets_the_same_consent(api, person, today):
    headers = key()
    assert create(api, consent_data(person, day=today), headers).status_code == 201
    first = message(api)["data"]["consentId"]
    assert create(api, consent_data(person, day=today), headers).status_code == 201
    assert message(api)["data"]["consentId"] == first
    other = create(api, consent_data(person, amount="200.00", day=today), headers)
    assert other.status_code == 422 and message(api)["errors"][0]["code"] == "ERRO_IDEMPOTENCIA"
    # A key belongs to its endpoint: the same one is free for a payment.
    assert create(api, consent_data(person, day=today), key()).status_code == 201


# --- the consent ------------------------------------------------------------------------------


@pytest.mark.parametrize("change, code", [
    (lambda d, t: d["payment"]["details"].update(localInstrument="QRES"), "FORMA_PAGAMENTO_INVALIDA"),
    (lambda d, t: d["payment"].update(date=(t + timedelta(days=1)).isoformat()), "DATA_PAGAMENTO_INVALIDA"),
    (lambda d, t: (d["payment"].pop("date"), d["payment"].update(
        schedule={"daily": {"startDate": (t + timedelta(days=1)).isoformat(), "quantity": 3},
                  "additionalInformation": "Diário por 3 dias"})), "FORMA_PAGAMENTO_INVALIDA"),
    (lambda d, t: (d["payment"].pop("date"), d["payment"].update(
        schedule={"single": {"date": (t + timedelta(days=1)).isoformat()}})), "PARAMETRO_NAO_INFORMADO"),
    (lambda d, t: d["payment"]["details"].update(localInstrument="DICT"), "DETALHE_PAGAMENTO_INVALIDO"),
    (lambda d, t: d["payment"].update(purpose="SINGLE_SCHEDULED"), "PROPOSITO_INVALIDO"),
    (lambda d, t: d["payment"].pop("amount"), "PARAMETRO_NAO_INFORMADO"),
    (lambda d, t: d["payment"].update(amount="0.00"), "DETALHE_PAGAMENTO_INVALIDO"),
])
def test_consent_refusals(api, person, today, change, code):
    body = consent_data(person, day=today)
    change(body["data"], today)
    response = api.post(f"{PAYMENTS}/consents", signed=body, headers=key(), check_request=False)
    assert response.status_code == 422 and message(api)["errors"][0]["code"] == code


def test_an_unapproved_consent_expires_in_five_minutes(api, person, today, clock):
    assert create(api, consent_data(person, day=today)).status_code == 201
    consent_id = message(api)["data"]["consentId"]
    clock.advance(minutes=5, seconds=1)
    data = read_consent(api, consent_id)
    assert data["status"] == "REJECTED" and data["rejectionReason"]["code"] == "TEMPO_EXPIRADO_AUTORIZACAO"


def test_approval_chooses_the_debtor_account(api, app, person, today):
    consent_id = authorised(api, app, consent_data(person, day=today), person)
    data = read_consent(api, consent_id)
    account = next(a for a in app.state.dataset.accounts_of(person) if a.type == "CONTA_DEPOSITO_A_VISTA")
    assert data["status"] == "AUTHORISED" and data["debtorAccount"] == debtor_account(account)


def test_another_customer_rejects_the_consent(api, app, seed, person, today):
    other = seed["customers"][1]["cpf"]
    assert create(api, consent_data(person, day=today)).status_code == 201
    consent_id = message(api)["data"]["consentId"]
    assert api.client.post(f"/mock/consents/{consent_id}/authorise", json={"cpf": other}).status_code == 200
    data = read_consent(api, consent_id)
    assert data["status"] == "REJECTED" and data["rejectionReason"]["code"] == "AUTENTICACAO_DIVERGENTE"


def test_the_creditors_own_account_is_refused(api, app, person, today):
    account = next(a for a in app.state.dataset.accounts_of(person) if a.type == "CONTA_DEPOSITO_A_VISTA")
    body = consent_data(person, day=today)
    body["data"]["payment"]["details"]["creditorAccount"] = debtor_account(account)
    consent_id = authorised(api, app, body, person)
    assert read_consent(api, consent_id)["rejectionReason"]["code"] == "CONTAS_ORIGEM_DESTINO_IGUAIS"


def test_an_authorised_consent_is_consumed_within_an_hour(api, app, person, today, clock):
    consent_id = authorised(api, app, consent_data(person, day=today), person)
    clock.advance(minutes=60, seconds=1)
    data = read_consent(api, consent_id)
    assert data["status"] == "REJECTED" and data["rejectionReason"]["code"] == "TEMPO_EXPIRADO_CONSUMO"


# --- the payment ------------------------------------------------------------------------------


def balance(api, consent: str, account_id: str) -> Decimal:
    response = api.get(f"{ACCOUNTS}/accounts/{account_id}/balances", token=consent)
    return Decimal(response.json()["data"]["availableAmount"]["amount"])


def test_an_immediate_payment_is_settled_into_the_account(api, app, seed, person, today, clock):
    account = next(a for a in app.state.dataset.accounts_of(person) if a.type == "CONTA_DEPOSITO_A_VISTA")
    data_consent = seed["customers"][0]["consents"][0]
    before = balance(api, data_consent, account.account_id)
    consent_id = authorised(api, app, consent_data(person, amount="10.50", day=today), person)
    headers = key()
    response = pay(api, consent_id, payment_data(today, amount="10.50"), headers)
    assert response.status_code == 201
    created = message(api)["data"][0]
    assert created["status"] == "RCVD" and created["debtorAccount"] == debtor_account(account)
    assert read_consent(api, consent_id)["status"] == "CONSUMED"
    clock.advance(seconds=2)
    assert read_payment(api, created["paymentId"])["status"] == "ACCP"
    assert balance(api, data_consent, account.account_id) == before
    clock.advance(seconds=2)
    assert read_payment(api, created["paymentId"])["status"] == "ACSC"
    assert balance(api, data_consent, account.account_id) == before - Decimal("10.50")
    rows = api.get(f"{ACCOUNTS}/accounts/{account.account_id}/transactions-current", token=data_consent).json()["data"]
    # The dataset's own entries of today run to 22:00, so the debit is found by its id.
    pix = next(r for r in rows if r["transactionId"].endswith("-P00001"))
    assert (pix["type"], pix["creditDebitType"], pix["transactionAmount"]["amount"]) == ("PIX", "DEBITO", "10.50")
    assert pix["partieCnpjCpf"] == "58764789000"
    # The same key again: the same payment, as it is now; the consent is not consumed twice.
    assert pay(api, consent_id, payment_data(today, amount="10.50"), headers).status_code == 201
    again = message(api)["data"][0]
    assert again["paymentId"] == created["paymentId"] and again["status"] == "ACSC"
    assert len(app.state.payments.payments) == 1
    # Listed under its consent.
    assert api.get(f"{PAYMENTS}/consents/{consent_id}/pix/payments").status_code == 200
    assert [p["paymentId"] for p in message(api)["data"]] == [created["paymentId"]]


def test_a_payment_beyond_the_balance_is_rejected(api, app, person, today, clock):
    account = next(a for a in app.state.dataset.accounts_of(person) if a.type == "CONTA_DEPOSITO_A_VISTA")
    amount = f"{account.available_amount + 1:.2f}"
    consent_id = authorised(api, app, consent_data(person, amount=amount, day=today), person)
    assert pay(api, consent_id, payment_data(today, amount=amount)).status_code == 201
    payment_id = message(api)["data"][0]["paymentId"]
    clock.advance(seconds=10)
    data = read_payment(api, payment_id)
    assert data["status"] == "RJCT" and data["rejectionReason"]["code"] == "SALDO_INSUFICIENTE"
    assert not any(t.transaction_id.endswith("-P00001") for t in account.transactions)
    # The consent's list carries the eleven fields its schema requires: no rejectionReason.
    assert api.get(f"{PAYMENTS}/consents/{consent_id}/pix/payments").status_code == 200
    (listed,) = message(api)["data"]
    assert listed["status"] == "RJCT" and "rejectionReason" not in listed and len(listed) == 11


def test_a_payment_diverging_from_its_consent_consumes_it(api, app, person, today):
    consent_id = authorised(api, app, consent_data(person, day=today), person)
    response = pay(api, consent_id, payment_data(today, amount="100.01"))
    assert response.status_code == 422 and message(api)["errors"][0]["code"] == "PAGAMENTO_DIVERGENTE_CONSENTIMENTO"
    assert read_consent(api, consent_id)["status"] == "CONSUMED"
    again = pay(api, consent_id, payment_data(today))
    assert again.status_code == 422 and message(api)["errors"][0]["code"] == "CONSENTIMENTO_INVALIDO"


def test_a_payment_needs_its_consent_in_the_token(api, app, person, today):
    response = pay(api, "urn:transmitter:unknown", payment_data(today))
    assert response.status_code == 401


def test_a_scheduled_payment_is_cancelled(api, app, person, today, clock):
    day = today + timedelta(days=3)
    consent_id = authorised(api, app, consent_data(person, schedule=day), person)
    assert pay(api, consent_id, payment_data(day)).status_code == 201
    payment_id = message(api)["data"][0]["paymentId"]
    clock.advance(seconds=2)
    assert read_payment(api, payment_id)["status"] == "SCHD"
    cancel = {"data": {"status": "CANC", "cancellation": {"cancelledBy": {"document": {"identification": person, "rel": "CPF"}}}}}
    assert api.patch(f"{PAYMENTS}/pix/payments/{payment_id}", signed=cancel, headers=key()).status_code == 200
    data = message(api)["data"]
    assert data["status"] == "CANC" and data["cancellation"]["reason"] == "CANCELADO_AGENDAMENTO"
    # Nothing left to cancel.
    again = api.patch(f"{PAYMENTS}/consents/{consent_id}/pix/payments", signed=cancel, headers=key())
    assert again.status_code == 422 and message(api)["errors"][0]["code"] == "PAGAMENTO_NAO_PERMITE_CANCELAMENTO"


def test_the_consent_cancels_its_scheduled_payments(api, app, person, today, clock):
    day = today + timedelta(days=3)
    consent_id = authorised(api, app, consent_data(person, schedule=day), person)
    assert pay(api, consent_id, payment_data(day)).status_code == 201
    payment_id = message(api)["data"][0]["paymentId"]
    clock.advance(seconds=2)
    cancel = {"data": {"status": "CANC", "cancellation": {"cancelledBy": {"document": {"identification": person, "rel": "CPF"}}}}}
    assert api.patch(f"{PAYMENTS}/consents/{consent_id}/pix/payments", signed=cancel, headers=key()).status_code == 202
    assert read_payment(api, payment_id)["status"] == "CANC"


def test_a_settled_payment_cannot_be_cancelled(api, app, person, today, clock):
    consent_id = authorised(api, app, consent_data(person, amount="1.00", day=today), person)
    assert pay(api, consent_id, payment_data(today, amount="1.00")).status_code == 201
    payment_id = message(api)["data"][0]["paymentId"]
    clock.advance(seconds=5)
    cancel = {"data": {"status": "CANC", "cancellation": {"cancelledBy": {"document": {"identification": person, "rel": "CPF"}}}}}
    response = api.patch(f"{PAYMENTS}/pix/payments/{payment_id}", signed=cancel, headers=key())
    assert response.status_code == 422 and message(api)["errors"][0]["code"] == "PAGAMENTO_NAO_PERMITE_CANCELAMENTO"
    assert read_payment(api, payment_id)["status"] == "ACSC"


def test_a_scheduled_payment_is_settled_on_its_date(api, app, person, today, clock):
    day = today + timedelta(days=1)
    consent_id = authorised(api, app, consent_data(person, amount="2.00", schedule=day), person)
    assert pay(api, consent_id, payment_data(day, amount="2.00")).status_code == 201
    payment_id = message(api)["data"][0]["paymentId"]
    clock.advance(days=1)
    assert read_payment(api, payment_id)["status"] == "ACSC"


# --- business customers -----------------------------------------------------------------------


def company_of(seed, approvers: int) -> dict:
    return next(c for c in seed["companies"] if c["approvers"] == approvers)


def test_multiple_approvers_leave_the_consent_partially_accepted(api, app, seed, today):
    company = company_of(seed, 2)
    first, second = company["representatives"]
    consent_id = authorised(api, app, consent_data(first, day=today, cnpj=company["cnpj"]), first)
    data = read_consent(api, consent_id)
    assert data["status"] == "PARTIALLY_ACCEPTED"
    response = pay(api, consent_id, payment_data(today))
    assert response.status_code == 422 and message(api)["errors"][0]["code"] == "CONSENTIMENTO_PENDENTE_AUTORIZACAO"
    assert read_consent(api, consent_id)["status"] == "PARTIALLY_ACCEPTED"
    assert api.client.post(f"/mock/consents/{consent_id}/authorise", json={"cpf": second}).status_code == 200
    assert read_consent(api, consent_id)["status"] == "AUTHORISED"
    assert pay(api, consent_id, payment_data(today)).status_code == 201


def test_a_single_approval_authorises_at_once(api, app, seed, today):
    company = company_of(seed, 1)
    first = company["representatives"][0]
    consent_id = authorised(api, app, consent_data(first, day=today, cnpj=company["cnpj"]), first)
    assert read_consent(api, consent_id)["status"] == "AUTHORISED"


def test_partially_accepted_expires_at_the_end_of_the_day(api, app, seed, today, clock):
    company = company_of(seed, 2)
    first = company["representatives"][0]
    consent_id = authorised(api, app, consent_data(first, day=today, cnpj=company["cnpj"]), first)
    clock.advance(hours=15)  # 12:00 UTC is 09:00 in Brasília: past 23:59 there
    data = read_consent(api, consent_id)
    assert data["status"] == "REJECTED" and data["rejectionReason"]["code"] == "NAO_INFORMADO"



def test_the_balance_must_cover_the_payment_from_its_settlement_on():
    """A credit later in the day does not pay for a debit settled before it (the running
    balance never goes below zero)."""
    from datetime import datetime, timezone

    from transmitter import dataset as ds
    from transmitter.payments import lowest_balance

    def entry(n, kind, amount, hour):
        return ds.Transaction(f"T{n}", "A", "TRANSACAO_EFETIVADA", kind, "PIX", "Pix", Decimal(amount),
                              datetime(2026, 11, 16, hour, tzinfo=timezone.utc))

    account = ds.Account("A", "1", "CONTA_DEPOSITO_A_VISTA", "INDIVIDUAL", "0001", "12345678", "1", None, None,
                         [entry(1, "CREDITO", "100.00", 8), entry(2, "DEBITO", "90.00", 10), entry(3, "CREDITO", "500.00", 20)])
    assert account.available_amount == Decimal("510.00")
    assert lowest_balance(account, datetime(2026, 11, 16, 12, tzinfo=timezone.utc)) == Decimal("10.00")
    assert lowest_balance(account, datetime(2026, 11, 16, 21, tzinfo=timezone.utc)) == Decimal("510.00")


def test_the_security_layers_payer_is_the_first_customer_of_seed_42(today):
    """services/security's realm.PAYER_CPF: the suite's payments flavour and the payment probes
    log in as this customer, whose consents are approved only with an account that pays."""
    from transmitter import dataset as ds
    for customers in (5, 20, 50):
        data = ds.build(42, today, customers, 3)
        payer = data.customers[0]
        assert payer.cpf == "19600133867"
        assert any(a.type == "CONTA_DEPOSITO_A_VISTA" and a.approvals == 1 for a in data.accounts_of(payer.cpf))


def utc_e2e(moment, suffix: str = "utcmoment01") -> str:
    from datetime import timezone
    return f"E12345678{moment.astimezone(timezone.utc):%Y%m%d%H%M}{suffix}"


def test_the_end_to_end_id_is_in_utc_within_twelve_hours(api, app, person, clock):
    """The endToEndId's yyyyMMddHHmm is UTC (Payments API 5.0.0): at 23:30 in Brasília it is
    already the next day in UTC, and an immediate Pix stamped with its submission is accepted;
    more than 12 hours away from the processing it is refused."""
    clock.advance(hours=14, minutes=30)  # 2026-11-17 02:30 UTC, 2026-11-16 23:30 in Brasília
    day = brasilia_day(clock())
    assert day.isoformat() == "2026-11-16" and clock().date().isoformat() == "2026-11-17"
    cases = {"submission (next UTC day)": (utc_e2e(clock()), 201),
             "13 hours before": (utc_e2e(clock() - timedelta(hours=13)), 422),
             "13 hours after": (utc_e2e(clock() + timedelta(hours=13)), 422),
             "a day that does not exist": ("E1234567820261131120000nonexistent"[:32], 422)}
    for name, (e2e_id, status) in cases.items():
        consent = authorised(api, app, consent_data(person, day=day))
        response = pay(api, consent, payment_data(day, endToEndId=e2e_id))
        assert response.status_code == status, name
        if status == 422:
            assert response_code(api) == "PARAMETRO_INVALIDO", name


def test_a_scheduled_end_to_end_id_has_the_scheduled_date(api, app, person, today):
    day = today + timedelta(days=3)
    for stamp, status in ((f"{day:%Y%m%d}1500", 201), (f"{day + timedelta(days=1):%Y%m%d}1500", 422)):
        consent = authorised(api, app, consent_data(person, schedule=day))
        assert pay(api, consent, payment_data(day, endToEndId=f"E12345678{stamp}schedule001")).status_code == status


def response_code(api) -> str:
    return message(api)["errors"][0]["code"]


def test_the_reported_states_are_listed_for_the_pcm(api, app, person, today, clock):
    """GET /mock/payment-status-events: SCHD and the final states (ACSC, RJCT, CANC) of each
    payment, with its type, reason, organisation and time in UTC (portal page 1215954945)."""
    from transmitter.app import DEFAULT_RECEIVER
    settled = authorised(api, app, consent_data(person, day=today), person)
    assert pay(api, settled, payment_data(today)).status_code == 201
    paid = message(api)["data"][0]["paymentId"]
    account = next(a for a in app.state.dataset.accounts_of(person) if a.type == "CONTA_DEPOSITO_A_VISTA")
    amount = f"{account.available_amount + 1:.2f}"
    beyond = authorised(api, app, consent_data(person, amount=amount, day=today), person)
    assert pay(api, beyond, payment_data(today, amount=amount, endToEndId=e2e(today, "beyondbal01"))).status_code == 201
    rejected = message(api)["data"][0]["paymentId"]
    day = today + timedelta(days=3)
    scheduled = authorised(api, app, consent_data(person, schedule=day), person)
    assert pay(api, scheduled, payment_data(day)).status_code == 201
    cancelled = message(api)["data"][0]["paymentId"]
    clock.advance(seconds=10)
    cancel = {"data": {"status": "CANC", "cancellation": {"cancelledBy": {"document": {"identification": person, "rel": "CPF"}}}}}
    assert api.patch(f"{PAYMENTS}/pix/payments/{cancelled}", signed=cancel, headers=key()).status_code == 200

    listed = api.client.get("/mock/payment-status-events").json()
    assert listed["organisationId"] == app.state.signer.organisation_id
    events = {(e["paymentId"], e["paymentStatus"]): e for e in listed["events"]}
    assert set(events) == {(paid, "ACSC"), (rejected, "RJCT"), (cancelled, "SCHD"), (cancelled, "CANC")}
    assert events[(rejected, "RJCT")]["statusReasonCode"] == "SALDO_INSUFICIENTE"
    assert events[(cancelled, "CANC")]["statusReasonCode"] == "CANCELADO_AGENDAMENTO"
    assert "statusReasonCode" not in events[(paid, "ACSC")] and "statusReasonCode" not in events[(cancelled, "SCHD")]
    assert {e["paymentType"] for k, e in events.items() if k[0] == cancelled} == {"SCHEDULED"}
    assert events[(paid, "ACSC")]["paymentType"] == "IMMEDIATE"
    assert {e["clientOrgId"] for e in events.values()} == {DEFAULT_RECEIVER}
    assert events[(paid, "ACSC")]["consentId"] == settled
    assert all(e["eventDateTime"].endswith("Z") for e in events.values())
    times = [e["eventDateTime"] for e in listed["events"]]
    assert times == sorted(times)
