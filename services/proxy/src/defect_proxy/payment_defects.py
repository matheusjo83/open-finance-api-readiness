"""The Payments API's defect classes (item 21, stage 2b; decision 56).

The responses of the Payments API are signed messages (jws.py). A class changes the message's
payload (`Exchange.message`, claims included) and the proxy signs it again with the
transmitter's key, or serves bytes of its own (`Exchange.raw`, the signature classes). Every
class but the signature ones keeps the response valid against the specification and well signed:
only a rule over the run's other exchanges can tell.

Contract (the validator's signature rules, signatures.py):
- bad-signature: the signature does not verify (a byte of it changed, another key under the
  same kid, a kid the Directory does not have, or `alg` none).
- wrong-claims: aud or iss of another organisation, iat an hour off, or the jti of an earlier
  response.
- unsigned-response: the message as plain JSON (application/json).

Business (stage 3's rules):
- idempotency-ignored: a POST /pix/payments sent again with its key is answered as a new
  payment (another paymentId) instead of the same one.
- idempotency-conflict-accepted, payment-diverges-accepted, pending-approval-paid: the 422s
  ERRO_IDEMPOTENCIA, PAGAMENTO_DIVERGENTE_CONSENTIMENTO and CONSENTIMENTO_PENDENTE_AUTORIZACAO
  answered as a payment received (201), built from the request's message and the consent the
  proxy saw served.
- consent-not-consumed: a consent read as AUTHORISED after its payment (CONSUMED).
- status-regression: a payment read with a status before one already served (RCVD after ACCP,
  ACCP after ACSC; SCHD after its cancellation).
- cancellation-wrongly-accepted: PAGAMENTO_NAO_PERMITE_CANCELAMENTO answered as a cancellation
  (the payment CANC, or the consent's 202).
- settlement-not-reflected: drawn when a payment is first served as settled (ACSC), not on an
  exchange of its own; from then on the debtor account's balances add the amount back and its
  transactions leave the PIX debit out, so the two agree with each other and not with the
  payment. Every changed Accounts response is labelled.

What the classes need of the run, the proxy remembers as it serves (Memory): the statuses served
per payment, the last served payment and payment consent, the idempotency keys answered 201,
the jti served, the accounts listed (branch and number, to find the debtor's) and the hidden
settlements. Nothing is asked of the transmitter: the walk's own reads are enough.
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from .catalogue import ACCOUNTS, PAYMENT_ROUTE_NAMES, PAYMENTS, Defect, Exchange, Injection
from .jws import JWT, Signer, strip, unsigned

IDEMPOTENCY = "x-idempotency-key"
# One step back, for status-regression: the immediate payment's way (decision 54).
BEFORE = {"ACCP": "RCVD", "ACSC": "ACCP"}
ACCOUNT_PATH = re.compile(rf"^{ACCOUNTS}/accounts/([^/]+)/(balances|transactions|transactions-current)$")
SETTLEMENT_ROUTES = frozenset({"accounts.balances", "accounts.transactions", "accounts.transactions-current"})


def _now() -> datetime:
    return datetime.now(timezone.utc)


def fmt(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def uniform(text: str) -> float:
    return int.from_bytes(hashlib.sha256(text.encode()).digest()[:8], "big") / 2**64


@dataclass
class Hidden:
    """A settled payment whose debit the Accounts API no longer shows."""

    payment_id: str
    issuer: str
    number: str
    amount: Decimal
    creditor: str | None
    day: str  # the settlement's date, YYYY-MM-DD (UTC, as transactionDateTime is written)


@dataclass
class Memory:
    """What the proxy served in its run that the payment classes need."""

    signer: Signer | None = None
    statuses: dict[str, list[str]] = field(default_factory=dict)
    payments: dict[str, dict] = field(default_factory=dict)
    consents: dict[str, dict] = field(default_factory=dict)
    keys: dict[str, str] = field(default_factory=dict)
    jtis: list[str] = field(default_factory=list)
    accounts: dict[str, tuple[str, str]] = field(default_factory=dict)
    settled: set[str] = field(default_factory=set)
    hidden: list[Hidden] = field(default_factory=list)
    base: str | None = None  # the transmitter's links' base (https://transmitter.ofb.svc)

    def payment_seen(self, item: dict) -> None:
        payment = item.get("paymentId")
        if not isinstance(payment, str):
            return
        self.payments[payment] = item
        served = self.statuses.setdefault(payment, [])
        if item.get("status") and (not served or served[-1] != item["status"]):
            served.append(item["status"])

    def observe(self, ex: Exchange, key: str, rate: float) -> None:
        """The response as served. `key`, `rate`: the exchange's draw key and the rate of
        settlement-not-reflected, drawn when a payment is first served as settled."""
        if ex.route == "accounts.list" and ex.ok_json and isinstance(ex.body["data"], list):
            for account in ex.body["data"]:
                if isinstance(account, dict) and account.get("accountId"):
                    self.accounts[account["accountId"]] = (str(account.get("branchCode", "")),
                                                           f"{account.get('number', '')}{account.get('checkDigit', '')}")
        message = ex.message
        if ex.route not in PAYMENT_ROUTE_NAMES or message is None:
            return
        # Only a jti served in a signed message: the receiver never saw one served as JSON
        # (unsigned-response), so repeating it would repeat nothing.
        if isinstance(message.get("jti"), str) and ex.headers.get("content-type", "").startswith(JWT):
            self.jtis.append(message["jti"])
        link = (message.get("links") or {}).get("self") if isinstance(message.get("links"), dict) else None
        if isinstance(link, str) and "/open-banking/" in link:
            self.base = link.split("/open-banking/", 1)[0]
        data = message.get("data")
        if ex.route in ("payments.consents.create", "payments.consents.read") and isinstance(data, dict):
            if data.get("consentId"):
                self.consents[data["consentId"]] = data
            return
        items = data if isinstance(data, list) else [data] if isinstance(data, dict) else []
        for item in items:
            if isinstance(item, dict):
                self.payment_seen(item)
        if ex.route == "payments.create" and ex.status == 201 and items and isinstance(items[0], dict):
            idempotency = ex.request_headers.get(IDEMPOTENCY)
            if idempotency and idempotency not in self.keys:
                self.keys[idempotency] = items[0].get("paymentId")
        for item in items:
            if isinstance(item, dict) and item.get("status") == "ACSC" and item.get("paymentId") not in self.settled:
                self.settled.add(item["paymentId"])
                if rate > 0 and uniform(f"{key}|settlement-not-reflected") < rate:
                    self.hide(item)

    def hide(self, item: dict) -> None:
        debtor = item.get("debtorAccount") or {}
        creditor = (self.consents.get(item.get("consentId")) or {}).get("creditor") or {}
        try:
            amount = Decimal(str((item.get("payment") or {}).get("amount")))
        except ArithmeticError:
            return
        self.hidden.append(Hidden(item["paymentId"], str(debtor.get("issuer", "")), str(debtor.get("number", "")),
                                  amount, creditor.get("cpfCnpj"), str(item.get("statusUpdateDateTime", ""))[:10]))

    def hidden_for(self, account_id: str) -> list[Hidden]:
        identity = self.accounts.get(account_id)
        if identity is None:
            return []
        branch, number = identity
        return [h for h in self.hidden if h.issuer == branch and h.number == number]


# --- helpers --------------------------------------------------------------------------------

def _memory(ex: Exchange) -> Memory | None:
    return ex.memory if isinstance(ex.memory, Memory) else None


def _signed(ex: Exchange) -> bool:
    """A signed message the proxy can sign again."""
    memory = _memory(ex)
    return ex.route in PAYMENT_ROUTE_NAMES and ex.message is not None and memory is not None and memory.signer is not None


def _error_code(ex: Exchange) -> str | None:
    errors = ex.message.get("errors") if ex.message else None
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        return errors[0].get("code")
    return None


def _refused(ex: Exchange, route: str, code: str) -> bool:
    return _signed(ex) and ex.route == route and ex.status == 422 and _error_code(ex) == code


def _data(ex: Exchange) -> Any:
    return ex.message.get("data") if ex.message else None


def _payment_id(rng: random.Random) -> str:
    return f"PAY-{rng.getrandbits(96):024x}"


def _link(ex: Exchange, path: str) -> str:
    memory = _memory(ex)
    return f"{memory.base}{path}" if memory and memory.base else ex.link(path)


def _respond(ex: Exchange, status: int, body: dict) -> None:
    """The message replaced by `body`, the claims kept (the proxy signs it again)."""
    claims = {k: ex.message[k] for k in ("aud", "iss", "jti", "iat") if k in ex.message}
    ex.status = status
    ex.message = {**claims, **body}
    ex.headers["content-type"] = JWT


def _meta() -> dict:
    return {"requestDateTime": fmt(_now())}


# --- contract -------------------------------------------------------------------------------

_OTHER_KEY: list[Any] = []


def _other_key() -> Any:
    if not _OTHER_KEY:
        _OTHER_KEY.append(Signer.other_key())
    return _OTHER_KEY[0]


def _flip(token: str, rng: random.Random) -> str:
    """A character of the signature changed (not the last one, whose low bits may be padding)."""
    head, payload, signature = token.split(".")
    index = rng.randrange(0, len(signature) - 1)
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    char = rng.choice([c for c in alphabet if c != signature[index]])
    return f"{head}.{payload}.{signature[:index]}{char}{signature[index + 1:]}"


async def _bad_signature(ex: Exchange, rng: random.Random, ctx) -> Injection:
    signer = _memory(ex).signer
    variant = rng.choice(["corrupted", "other-key", "unknown-kid", "alg-none"])
    if variant == "corrupted":
        token = _flip(signer.sign(ex.message), rng)
    elif variant == "other-key":
        token = signer.sign(ex.message, key=_other_key())
    elif variant == "unknown-kid":
        token = signer.sign(ex.message, kid=f"unknown-{rng.getrandbits(32):08x}")
    else:
        token = unsigned(ex.message)
    ex.raw = token.encode()
    return Injection(variant, "body", {"corrupted": "a character of the signature changed",
                                       "other-key": "signed by a key the Directory does not list, same kid",
                                       "unknown-kid": "signed with a kid the Directory does not have",
                                       "alg-none": "alg none, no signature"}[variant])


def _claims_variants(ex: Exchange) -> list[str]:
    variants = ["aud", "iss", "iat"]
    memory = _memory(ex)
    if memory and any(j != ex.message.get("jti") for j in memory.jtis):
        variants.append("jti")
    return variants


async def _wrong_claims(ex: Exchange, rng: random.Random, ctx) -> Injection:
    variant = rng.choice(_claims_variants(ex))
    before = ex.message.get(variant)
    if variant in ("aud", "iss"):
        ex.message[variant] = str(uuid.UUID(int=rng.getrandbits(128), version=4))
    elif variant == "iat":
        ex.message["iat"] = int(before if isinstance(before, int) else _now().timestamp()) - 3600
    else:
        ex.message["jti"] = rng.choice([j for j in _memory(ex).jtis if j != before])
    return Injection(variant, f"/{variant}", f"{before} -> {ex.message[variant]}")


async def _unsigned_response(ex: Exchange, rng: random.Random, ctx) -> Injection:
    ex.raw = json.dumps(strip(ex.message), ensure_ascii=False, separators=(",", ":")).encode()
    ex.headers["content-type"] = "application/json"
    return Injection("json", "content-type", "the message served as application/json, not signed")


# --- business: payments answered ------------------------------------------------------------

def _repeat_applies(ex: Exchange) -> bool:
    if not (_signed(ex) and ex.route == "payments.create" and ex.status == 201 and isinstance(_data(ex), list) and _data(ex)):
        return False
    key = ex.request_headers.get(IDEMPOTENCY)
    memory = _memory(ex)
    return bool(key) and memory.keys.get(key) == _data(ex)[0].get("paymentId")


async def _idempotency_ignored(ex: Exchange, rng: random.Random, ctx) -> Injection:
    item = dict(_data(ex)[0])
    before = item["paymentId"]
    now = fmt(_now())
    item.update({"paymentId": _payment_id(rng), "status": "RCVD", "creationDateTime": now, "statusUpdateDateTime": now})
    for name in ("rejectionReason", "cancellation"):
        item.pop(name, None)
    ex.message["data"] = [item]
    return Injection("new-payment", "/data/0/paymentId", f"{before} -> {item['paymentId']} (the key's payment was {before})")


def _payment_from_request(ex: Exchange, rng: random.Random) -> dict | None:
    """A payment received (RCVD) as the transmitter would write it, from the request's message
    and the consent the proxy saw served (its debtor account)."""
    data = (ex.request_message or {}).get("data")
    item = data[0] if isinstance(data, list) and data and isinstance(data[0], dict) else None
    memory = _memory(ex)
    consent = memory.consents.get(ex.consent or "") if memory else None
    if item is None or not consent or not consent.get("debtorAccount"):
        return None
    now = fmt(_now())
    payment = {"paymentId": _payment_id(rng), "endToEndId": item.get("endToEndId"), "consentId": consent["consentId"],
               "creationDateTime": now, "statusUpdateDateTime": now, "status": "RCVD",
               "localInstrument": item.get("localInstrument"), "cnpjInitiator": item.get("cnpjInitiator"),
               "payment": item.get("payment"), "creditorAccount": item.get("creditorAccount"),
               "debtorAccount": consent["debtorAccount"]}
    for name in ("proxy", "remittanceInformation", "transactionIdentification", "authorisationFlow"):
        if name in item:
            payment[name] = item[name]
    return payment


def _accepted(code: str):
    async def inject(ex: Exchange, rng: random.Random, ctx) -> Injection | None:
        payment = _payment_from_request(ex, rng)
        if payment is None:
            return None
        _respond(ex, 201, {"data": [payment], "links": {"self": _link(ex, f"{PAYMENTS}/pix/payments")}, "meta": _meta()})
        return Injection("accepted", "status", f"422 {code} -> 201 {payment['paymentId']}")
    return inject


# --- business: what is read -----------------------------------------------------------------

def _not_consumed_applies(ex: Exchange) -> bool:
    data = _data(ex)
    return (_signed(ex) and ex.route == "payments.consents.read" and ex.status == 200
            and isinstance(data, dict) and data.get("status") == "CONSUMED")


async def _consent_not_consumed(ex: Exchange, rng: random.Random, ctx) -> Injection:
    ex.message["data"]["status"] = "AUTHORISED"
    return Injection("authorised", "/data/status", "CONSUMED -> AUTHORISED")


def _regression(ex: Exchange) -> tuple[str, str] | None:
    """(variant, status to serve) for a payment read, if one goes back."""
    data = _data(ex)
    if not (_signed(ex) and ex.route == "payments.read" and ex.status == 200 and isinstance(data, dict)):
        return None
    served = _memory(ex).statuses.get(data.get("paymentId"), [])
    if not served:
        return None
    if served[-1] == "CANC" and data.get("status") == "CANC" and "SCHD" in served:
        return "after-cancel", "SCHD"
    if served[-1] in BEFORE and data.get("status") in (served[-1], "ACSC"):
        return "poll-back", BEFORE[served[-1]]
    return None


async def _status_regression(ex: Exchange, rng: random.Random, ctx) -> Injection:
    variant, status = _regression(ex)
    data = ex.message["data"]
    before = data["status"]
    data["status"] = status
    for name in ("cancellation", "rejectionReason"):
        data.pop(name, None)
    return Injection(variant, "/data/status", f"{before} -> {status} (served before: {_memory(ex).statuses[data['paymentId']]})")


def _cancel_applies(ex: Exchange) -> bool:
    if _refused(ex, "payments.consents.cancel", "PAGAMENTO_NAO_PERMITE_CANCELAMENTO"):
        return True
    if not _refused(ex, "payments.cancel", "PAGAMENTO_NAO_PERMITE_CANCELAMENTO"):
        return False
    return ex.path.rsplit("/", 1)[1] in _memory(ex).payments


async def _cancellation_accepted(ex: Exchange, rng: random.Random, ctx) -> Injection:
    if ex.route == "payments.consents.cancel":
        ex.status, ex.message, ex.raw = 202, None, b""
        ex.headers.pop("content-type", None)
        return Injection("consent", "status", "422 PAGAMENTO_NAO_PERMITE_CANCELAMENTO -> 202")
    payment_id = ex.path.rsplit("/", 1)[1]
    item = dict(_memory(ex).payments[payment_id])
    before = item.get("status")
    cancelled = ((ex.request_message or {}).get("data") or {}).get("cancellation", {}).get("cancelledBy")
    now = fmt(_now())
    item.pop("rejectionReason", None)
    item.update({"status": "CANC", "statusUpdateDateTime": now,
                 "cancellation": {"reason": "CANCELADO_AGENDAMENTO" if before == "SCHD" else "CANCELADO_PENDENCIA",
                                  "cancelledFrom": "INICIADORA", "cancelledAt": now,
                                  "cancelledBy": cancelled or {"document": {"identification": "", "rel": "CPF"}}}})
    _respond(ex, 200, {"data": item, "links": {"self": _link(ex, f"{PAYMENTS}/pix/payments/{payment_id}")}, "meta": _meta()})
    return Injection("payment", "status", f"422 PAGAMENTO_NAO_PERMITE_CANCELAMENTO -> 200 CANC (was {before})")


# --- business: the settlement in the Accounts API -------------------------------------------

def settlement_follow_up(ex: Exchange) -> Injection | None:
    """settlement-not-reflected on an Accounts response of a hidden settlement's account. Not
    drawn: the draw was when the payment was first served as settled (Memory.observe)."""
    memory = _memory(ex)
    match = ACCOUNT_PATH.match(ex.path)
    if memory is None or not memory.hidden or ex.route not in SETTLEMENT_ROUTES or not match or not ex.ok_json:
        return None
    hidden = memory.hidden_for(match.group(1))
    if not hidden:
        return None
    if ex.route == "accounts.balances":
        amount = ex.body["data"].get("availableAmount")
        if not isinstance(amount, dict) or "amount" not in amount:
            return None
        before = Decimal(amount["amount"])
        added = sum((h.amount for h in hidden), Decimal(0))
        amount["amount"] = f"{before + added:.2f}"
        return Injection("balance", "/data/availableAmount/amount",
                         f"{before} -> {amount['amount']} (+{added}: {', '.join(h.payment_id for h in hidden)})")
    items = ex.body["data"] if isinstance(ex.body["data"], list) else []
    removed = []
    for h in hidden:
        index = next((i for i, t in enumerate(items) if isinstance(t, dict) and _is_debit(t, h)), None)
        if index is not None:
            removed.append((index, items[index].get("transactionId"), h.payment_id))
    if not removed:
        return None
    for index, _, _ in sorted(removed, reverse=True):
        del items[index]
    return Injection("history", "/data", "; ".join(f"{t} left out ({p})" for _, t, p in removed))


def _is_debit(t: dict, h: Hidden) -> bool:
    try:
        amount = Decimal(str((t.get("transactionAmount") or {}).get("amount")))
    except ArithmeticError:
        return False
    return (t.get("type") == "PIX" and t.get("creditDebitType") == "DEBITO" and amount == h.amount
            and (h.creditor is None or t.get("partieCnpjCpf") == h.creditor)
            and str(t.get("transactionDateTime", ""))[:10] == h.day)


async def _never(ex: Exchange, rng: random.Random, ctx) -> None:
    return None


CONTRACT_ROUTES = PAYMENT_ROUTE_NAMES
PAYMENT_CATALOGUE: list[Defect] = [
    Defect("bad-signature", "contract", "The signature does not verify: a changed byte, another key, an unknown kid or alg none.",
           _signed, _bad_signature, default_rate=0.02, routes=CONTRACT_ROUTES),
    Defect("wrong-claims", "contract", "aud or iss of another organisation, iat an hour off or an earlier response's jti.",
           _signed, _wrong_claims, default_rate=0.02, routes=CONTRACT_ROUTES),
    Defect("unsigned-response", "contract", "The message is served as plain JSON instead of a signed JWT.",
           _signed, _unsigned_response, default_rate=0.02, routes=CONTRACT_ROUTES),
    Defect("idempotency-ignored", "business",
           "A payment sent again with its idempotency key is answered as a new payment.",
           _repeat_applies, _idempotency_ignored, default_rate=0.5,
           routes=frozenset({"payments.create"}), exclusive="payments.create"),
    Defect("idempotency-conflict-accepted", "business",
           "A key sent again with another payment is accepted (201) instead of ERRO_IDEMPOTENCIA.",
           lambda ex: _refused(ex, "payments.create", "ERRO_IDEMPOTENCIA"), _accepted("ERRO_IDEMPOTENCIA"),
           default_rate=0.5,
           routes=frozenset({"payments.create"}), exclusive="payments.create"),
    Defect("payment-diverges-accepted", "business",
           "A payment diverging from its consent is accepted (201) instead of PAGAMENTO_DIVERGENTE_CONSENTIMENTO.",
           lambda ex: _refused(ex, "payments.create", "PAGAMENTO_DIVERGENTE_CONSENTIMENTO"),
           _accepted("PAGAMENTO_DIVERGENTE_CONSENTIMENTO"), default_rate=0.5,
           routes=frozenset({"payments.create"}), exclusive="payments.create"),
    Defect("pending-approval-paid", "business",
           "A payment on a consent still awaiting its second approval is accepted (201).",
           lambda ex: _refused(ex, "payments.create", "CONSENTIMENTO_PENDENTE_AUTORIZACAO"),
           _accepted("CONSENTIMENTO_PENDENTE_AUTORIZACAO"), default_rate=0.5,
           routes=frozenset({"payments.create"}), exclusive="payments.create"),
    Defect("consent-not-consumed", "business", "A consent is read as AUTHORISED after its payment consumed it.",
           _not_consumed_applies, _consent_not_consumed, default_rate=0.2, routes=frozenset({"payments.consents.read"})),
    Defect("status-regression", "business", "A payment is read with a status before one already served.",
           lambda ex: _regression(ex) is not None, _status_regression, default_rate=0.2, routes=frozenset({"payments.read"})),
    Defect("cancellation-wrongly-accepted", "business",
           "A cancellation the payment does not allow is accepted instead of PAGAMENTO_NAO_PERMITE_CANCELAMENTO.",
           _cancel_applies, _cancellation_accepted, default_rate=0.5,
           routes=frozenset({"payments.cancel", "payments.consents.cancel"})),
    # Not drawn per exchange (routes empty): see settlement_follow_up and Memory.observe.
    Defect("settlement-not-reflected", "business",
           "A settled payment's debit is left out of its account's history and balance.",
           lambda ex: False, _never, default_rate=0.2, routes=frozenset()),
]
SETTLEMENT = PAYMENT_CATALOGUE[-1]
