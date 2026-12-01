"""The walk's payments (Payments API 5.0.0, decision 54), after everything else so the requests
before keep their draws. Every body is signed (signatures.py) and every POST and PATCH carries an
x-idempotency-key; a consent is read twice before it is used, as the data consents are.

For every customer, an immediate Pix that settles: the consent created (client credentials,
scope `payments`), read, authorised by the customer (the real login, scope `payments
consent:<id>`), read; the payment created with the customer's token and read until it is final;
the consent read again (CONSUMED) and its payments listed. Then a new data consent of the
customer reads every account's balances and whole history: the evidence of the settlement in the
Accounts API, read after it (the business rules pair a balance with its own consent's history).

For the first customer, the catalogue besides: the refusals of the consent's creation (one per
rule: CONSENT_REFUSALS); the settled payment sent again with its key (the same payment) and with
the key and another amount (ERRO_IDEMPOTENCIA) and its cancellation (not allowed); a payment
diverging from its consent; one beyond the balance (RJCT); a scheduled one, cancelled, then the
consent's cancellation of what is left (nothing). For the first company with multiple
approvers: a consent approved by its first representative (PARTIALLY_ACCEPTED), a payment
refused while pending, the second representative's approval and the payment.

What each answer should be is for the business rules to judge (stage 3), not the walk.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from datetime import date, datetime, timedelta, timezone

from .rules import Exchange

PAYMENTS = "/open-banking/payments/v5"
BRASILIA = timezone(timedelta(hours=-3))
FINAL = {"ACSC", "RJCT", "CANC", "SCHD"}
CREDITOR_ACCOUNT = {"ispb": "12345678", "issuer": "1774", "number": "1234567890", "accountType": "CACC"}
CREDITOR = {"personType": "PESSOA_NATURAL", "cpfCnpj": "58764789000", "name": "Recebedor Sintetico"}
# The receiver's CNPJ as the payment's initiator (synthetic).
INITIATOR = "12345678000195"
SETTLED_AMOUNT, DIVERGENT_AMOUNT, BEYOND_AMOUNT = "1.00", "2.00", "99999999.00"


def consent_body(cpf: str, amount: str, day: date | None = None, scheduled: date | None = None,
                 cnpj: str | None = None, **details) -> dict:
    payment: dict = {"type": "PIX", "currency": "BRL", "amount": amount,
                     "details": {"localInstrument": "MANU", "creditorAccount": dict(CREDITOR_ACCOUNT), **details}}
    if scheduled is not None:
        payment["schedule"] = {"single": {"date": scheduled.isoformat()}, "additionalInformation": "Pagamento único agendado"}
    else:
        payment["date"] = day.isoformat()
    data = {"loggedUser": {"document": {"identification": cpf, "rel": "CPF"}}, "creditor": dict(CREDITOR), "payment": payment}
    if cnpj:
        data["businessEntity"] = {"document": {"identification": cnpj, "rel": "CNPJ"}}
    return {"data": data}


def payment_body(day: date, amount: str, at: datetime | None = None) -> dict:
    """The Pix of a consent. The endToEndId's yyyyMMddHHmm is UTC: the submission's (`at`) for an
    immediate Pix, the scheduled date at 15:00 for a scheduled one (Payments API 5.0.0)."""
    stamp = at.astimezone(timezone.utc).strftime("%Y%m%d%H%M") if at is not None else f"{day:%Y%m%d}1500"
    e2e = f"E12345678{stamp}{uuid.uuid4().hex[:11]}"
    return {"data": [{"endToEndId": e2e, "localInstrument": "MANU", "payment": {"amount": amount, "currency": "BRL"},
                      "creditorAccount": dict(CREDITOR_ACCOUNT), "cnpjInitiator": INITIATOR}]}


def cancel_body(cpf: str) -> dict:
    return {"data": {"status": "CANC", "cancellation": {"cancelledBy": {"document": {"identification": cpf, "rel": "CPF"}}}}}


# The refusals of the consent's creation: (name, change to a valid immediate consent's data).
def _instrument(d, t): d["payment"]["details"]["localInstrument"] = "QRES"
def _tomorrow(d, t): d["payment"]["date"] = (t + timedelta(days=1)).isoformat()
def _recurring(d, t):
    d["payment"].pop("date")
    d["payment"]["schedule"] = {"daily": {"startDate": (t + timedelta(days=1)).isoformat(), "quantity": 3},
                                "additionalInformation": "Diário por 3 dias"}
def _dict_without_proxy(d, t): d["payment"]["details"]["localInstrument"] = "DICT"
def _purpose(d, t): d["payment"]["purpose"] = "SINGLE_SCHEDULED"
def _no_information(d, t):
    d["payment"].pop("date")
    d["payment"]["schedule"] = {"single": {"date": (t + timedelta(days=1)).isoformat()}}


CONSENT_REFUSALS = [("qr-code", _instrument), ("immediate-not-today", _tomorrow), ("recurring", _recurring),
                    ("dict-without-proxy", _dict_without_proxy), ("purpose", _purpose),
                    ("schedule-without-information", _no_information)]


class PaymentsWalk:
    """Mixed into the Walker: needs call(), signed(), read_consent's pattern, auth, messages."""

    def payment_day(self) -> date:
        return self.clock().astimezone(BRASILIA).date()

    def signed(self, method: str, path: str, token: str, body: dict, key: str | None = None) -> tuple[Exchange, dict | None]:
        """A signed request, with its idempotency key on POST and PATCH; the response's message
        (unchecked: the contract rules check it)."""
        raw = self.messages.sign(body, self.base + path)
        extra = {"x-idempotency-key": key or str(uuid.uuid4())}
        ex, _ = self.call(method, path, token, raw=raw, extra=extra)
        return ex, self.message_of(ex)

    def get_signed(self, path: str, token: str) -> tuple[Exchange, dict | None]:
        ex, _ = self.call("GET", path, token)
        return ex, self.message_of(ex)

    def message_of(self, ex: Exchange) -> dict | None:
        from .signatures import JWT, decode, strip
        if ex.content_type.split(";")[0].strip().lower() != JWT or not ex.body:
            return None
        payload = decode(ex.body.decode("ascii", "replace").strip())
        return strip(payload) if payload else None

    def client_payments(self, renewed: bool = False) -> str:
        return self.auth.client_token(renewed, scope="payments")

    def read_payment_consent(self, consent: str) -> Iterator[Exchange]:
        for renewed in (False, True):
            yield self.get_signed(f"{PAYMENTS}/consents/{consent}", self.client_payments(renewed))[0]

    def create_payment_consent(self, body: dict) -> Iterator[tuple[Exchange, str | None]]:
        ex, message = self.signed("POST", f"{PAYMENTS}/consents", self.client_payments(), body)
        data = (message or {}).get("data")
        consent = data.get("consentId") if ex.status == 201 and isinstance(data, dict) else None
        yield ex, consent

    def until_final(self, payment: str) -> Iterator[tuple[Exchange, str | None]]:
        """GETs of the payment until a final status (or SCHD), at most `poll_times`."""
        for attempt in range(self.poll_times):
            ex, message = self.get_signed(f"{PAYMENTS}/pix/payments/{payment}", self.client_payments())
            data = (message or {}).get("data")
            status = data.get("status") if isinstance(data, dict) else None
            yield ex, status
            if status in FINAL or ex.status != 200:
                return
            time.sleep(self.poll_seconds)

    def pay(self, consent: str, cpf: str, day: date, amount: str, key: str | None = None,
            body: dict | None = None) -> tuple[Exchange, str | None]:
        token = self.auth.consent_token(consent, cpf, "payments")
        immediate = self.clock() if day == self.payment_day() else None
        ex, message = self.signed("POST", f"{PAYMENTS}/pix/payments", token, body or payment_body(day, amount, immediate), key)
        data = (message or {}).get("data")
        payment = data[0].get("paymentId") if ex.status == 201 and isinstance(data, list) and data else None
        return ex, payment

    def approved_payment_consent(self, body: dict, cpf: str) -> Iterator[tuple[Exchange, str | None]]:
        """Created, read, approved by `cpf` (the login), read again."""
        consent = None
        for ex, consent in self.create_payment_consent(body):
            yield ex, consent
        if not consent:
            return
        for ex in self.read_payment_consent(consent):
            yield ex, consent
        self.auth.authorise(consent, cpf, "payments")
        for ex in self.read_payment_consent(consent):
            yield ex, consent

    # --- the scenarios ------------------------------------------------------------------------

    def payments(self, seed: dict) -> Iterator[Exchange]:
        if self.messages is None:
            return
        self.messages.transmitter = seed.get("organisationId")
        customers = seed["customers"]
        today = self.payment_day()
        first = customers[0]
        yield from self.consent_refusals(first["cpf"], today)
        for index, customer in enumerate(customers):
            yield from self.settled(customer, today, catalogue=index == 0)
        yield from self.divergent(first["cpf"], today)
        yield from self.beyond_balance(first["cpf"], today)
        yield from self.scheduled(first["cpf"], today)
        company = next((c for c in seed.get("companies") or [] if c["approvers"] > 1), None)
        if company is not None:
            yield from self.multiple_approvals(company, today)
        # Last, so the draws of the payment routes before it stay as they were (the proxy keys
        # them on each route's occurrence): a scheduled Pix left SCHD.
        yield from self.scheduled(first["cpf"], today, cancel=False, days=4)

    def consent_refusals(self, cpf: str, today: date) -> Iterator[Exchange]:
        for _, change in CONSENT_REFUSALS:
            body = consent_body(cpf, SETTLED_AMOUNT, day=today)
            change(body["data"], today)
            yield self.signed("POST", f"{PAYMENTS}/consents", self.client_payments(), body)[0]

    def settled(self, customer: dict, today: date, catalogue: bool) -> Iterator[Exchange]:
        cpf = customer["cpf"]
        consent = None
        for ex, consent in self.approved_payment_consent(consent_body(cpf, SETTLED_AMOUNT, day=today), cpf):
            yield ex
        if not consent:
            return
        key, body = str(uuid.uuid4()), payment_body(today, SETTLED_AMOUNT, self.clock())
        ex, payment = self.pay(consent, cpf, today, SETTLED_AMOUNT, key, body)
        yield ex
        if payment:
            for ex, _ in self.until_final(payment):
                yield ex
        yield from self.read_payment_consent(consent)
        yield self.get_signed(f"{PAYMENTS}/consents/{consent}/pix/payments", self.client_payments())[0]
        if catalogue and payment:
            yield self.pay(consent, cpf, today, SETTLED_AMOUNT, key, body)[0]
            other = {"data": [{**body["data"][0], "payment": {"amount": "1.01", "currency": "BRL"}}]}
            yield self.pay(consent, cpf, today, SETTLED_AMOUNT, key, other)[0]
            yield self.signed("PATCH", f"{PAYMENTS}/pix/payments/{payment}", self.client_payments(), cancel_body(cpf))[0]
        yield from self.after_settlement(customer)

    def after_settlement(self, customer: dict) -> Iterator[Exchange]:
        """A new data consent reads every account's balances and whole history."""
        from .walk import ACCOUNTS, MAX_PAGE_SIZE
        from urllib.parse import urlencode
        data_consent = None
        for ex, data_consent in self.authorised_consent(customer["cpf"]):
            yield ex
        if not data_consent:
            return
        token = self.auth.consent_token(data_consent, customer["cpf"])
        today = self.today()
        window = urlencode({"fromBookingDate": (today - timedelta(days=365)).isoformat(), "toBookingDate": today.isoformat(),
                            "page-size": str(MAX_PAGE_SIZE)})
        for account in customer["accounts"]:
            base = f"{ACCOUNTS}/accounts/{account}"
            yield self.call("GET", f"{base}/balances", token)[0]
            yield from self.pages(f"{base}/transactions?{window}", token)

    def divergent(self, cpf: str, today: date) -> Iterator[Exchange]:
        consent = None
        for ex, consent in self.approved_payment_consent(consent_body(cpf, DIVERGENT_AMOUNT, day=today), cpf):
            yield ex
        if consent:
            yield self.pay(consent, cpf, today, "2.01")[0]
            yield from self.read_payment_consent(consent)

    def beyond_balance(self, cpf: str, today: date) -> Iterator[Exchange]:
        consent = None
        for ex, consent in self.approved_payment_consent(consent_body(cpf, BEYOND_AMOUNT, day=today), cpf):
            yield ex
        if not consent:
            return
        ex, payment = self.pay(consent, cpf, today, BEYOND_AMOUNT)
        yield ex
        if payment:
            for ex, _ in self.until_final(payment):
                yield ex

    def scheduled(self, cpf: str, today: date, cancel: bool = True, days: int = 3) -> Iterator[Exchange]:
        """A single scheduled Pix, read until SCHD; cancelled (the payment, then its consent's
        payments) unless `cancel` is False, when it is left scheduled (for the PCM's payment
        status reports, which owe a SCHD for a scheduled payment not cancelled)."""
        day = today + timedelta(days=days)
        consent = None
        for ex, consent in self.approved_payment_consent(consent_body(cpf, SETTLED_AMOUNT, scheduled=day), cpf):
            yield ex
        if not consent:
            return
        ex, payment = self.pay(consent, cpf, day, SETTLED_AMOUNT)
        yield ex
        if not payment:
            return
        for ex, _ in self.until_final(payment):
            yield ex
        if not cancel:
            return
        yield self.signed("PATCH", f"{PAYMENTS}/pix/payments/{payment}", self.client_payments(), cancel_body(cpf))[0]
        yield self.get_signed(f"{PAYMENTS}/pix/payments/{payment}", self.client_payments())[0]
        yield self.signed("PATCH", f"{PAYMENTS}/consents/{consent}/pix/payments", self.client_payments(), cancel_body(cpf))[0]

    def multiple_approvals(self, company: dict, today: date) -> Iterator[Exchange]:
        first, second = company["representatives"][:2]
        consent = None
        body = consent_body(first, SETTLED_AMOUNT, day=today, cnpj=company["cnpj"])
        for ex, consent in self.approved_payment_consent(body, first):
            yield ex
        if not consent:
            return
        yield self.pay(consent, first, today, SETTLED_AMOUNT)[0]
        yield from self.read_payment_consent(consent)
        # The second representative's approval: a login of their own.
        self.auth.authorise(consent, second, "payments")
        yield from self.read_payment_consent(consent)
        ex, payment = self.pay(consent, first, today, SETTLED_AMOUNT)
        yield ex
        if payment:
            for ex, _ in self.until_final(payment):
                yield ex
