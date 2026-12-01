"""Payment consents and Pix payments (Payments API 5.0.0, decision 54): the state machines, the
settlement against the seeded accounts and idempotency. No HTTP here (payments_api.py).

Offered: Pix immediate and single scheduled, `localInstrument` MANU or DICT. QR codes, the
initiation by the receiver (INIC), the automatic Pix ones and the recurring schedules are not:
their consents are a 422 FORMA_PAGAMENTO_INVALIDA.

Consent (portal "Máquina de Estados - v5.0.0"):
- created AWAITING_AUTHORISATION, with expirationDateTime 5 minutes later; past it, REJECTED
  TEMPO_EXPIRADO_AUTORIZACAO;
- the customer's approval at the transmitter (the stand-in POST /mock/consents/{id}/authorise)
  chooses the debtor account (the one the consent names, else the holder's first checking
  account) and makes it AUTHORISED for 60 minutes, past which it is REJECTED TEMPO_EXPIRADO_CONSUMO;
  a CPF that is not the consent's user (or a representative of its company) rejects it
  AUTENTICACAO_DIVERGENTE; a debtor account that is not the holder's, CONTA_NAO_PERMITE_PAGAMENTO;
  the creditor's own account, CONTAS_ORIGEM_DESTINO_IGUAIS;
- a company with multiple approvers: the first representative's approval makes it
  PARTIALLY_ACCEPTED, until 23:59 Brasília of the day for an immediate payment or of the day
  before for a scheduled one (REJECTED NAO_INFORMADO past it); a second representative's makes it
  AUTHORISED;
- a payment request answered 201 or 422 (but ERRO_IDEMPOTENCIA and
  CONSENTIMENTO_PENDENTE_AUTORIZACAO) makes it CONSUMED.

Payment, settled by the clock in steps of `step` (TRANSMITTER_SETTLEMENT_SECONDS):
- RCVD on creation;
- one step later, an immediate payment is ACCP if the debtor account's available balance, less
  the payments it already accepted, covers it, else RJCT SALDO_INSUFICIENTE; a scheduled one is
  SCHD;
- two steps later, ACCP becomes ACSC: a TRANSACAO_EFETIVADA PIX debit is added to the debtor
  account, so its balance and transactions in the Accounts API show the payment;
- a scheduled payment is settled the same way on its date (from 00:00 Brasília), unless it was
  cancelled before (PATCH, until 22:00 Brasília of the day before): CANC CANCELADO_AGENDAMENTO.

Idempotency (portal "[SV] Idempotência"): per endpoint and client, an x-idempotency-key kept 24
hours; the same key with the same `data` gets the first answer again (with the resource as it is
now), with other `data` a 422 ERRO_IDEMPOTENCIA. Consents keep the key on a 201; payments and
cancellations on a 201/200 or a 422.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

from . import dataset as ds
from .limits import BRASILIA

AWAITING_LIFETIME = timedelta(minutes=5)
AUTHORISED_LIFETIME = timedelta(minutes=60)
IDEMPOTENCY_WINDOW = timedelta(hours=24)
MAX_SCHEDULE = timedelta(days=730)
OFFERED_INSTRUMENTS = {"MANU", "DICT"}
ACCOUNT_TYPES = {"CONTA_DEPOSITO_A_VISTA": "CACC", "CONTA_POUPANCA": "SVGS", "CONTA_PAGAMENTO_PRE_PAGA": "TRAN"}
FINAL = {"ACSC", "RJCT", "CANC"}
# What the holder reports to the PCM's Payment Status API: the schedule and the final states.
REPORTED_STATUSES = {"SCHD", "ACSC", "RJCT", "CANC"}
AMOUNT_RE = re.compile(r"^\d{1,16}\.\d{2}$")
DATE_RE = re.compile(r"^(\d{4})-(1[0-2]|0?[1-9])-(3[01]|[12][0-9]|0?[1-9])$")
E2E_RE = re.compile(r"^E([0-9A-Z]{8})([0-9]{4})(0[1-9]|1[0-2])(0[1-9]|[1-2][0-9]|3[0-1])(2[0-3]|[01][0-9])([0-5][0-9])([a-zA-Z0-9]{11})$")
CNPJ_RE = re.compile(r"^[0-9A-Z]{12}[0-9]{2}$")
CPF_RE = re.compile(r"^\d{11}$")
TEXT_RE = re.compile(r"^[ -~¡-ÿ]+$")


class Refusal(Exception):
    """A 422 of the Payments API: (code, title, detail)."""

    def __init__(self, code: str, title: str, detail: str) -> None:
        super().__init__(detail)
        self.code, self.title, self.detail = code, title, detail


def missing(path: str) -> Refusal:
    return Refusal("PARAMETRO_NAO_INFORMADO", "Parâmetro não informado", f"{path} é obrigatório.")


def invalid(path: str) -> Refusal:
    return Refusal("PARAMETRO_INVALIDO", "Parâmetro inválido", f"{path} fora do formato.")


def brasilia_day(moment: datetime) -> date:
    return moment.astimezone(BRASILIA).date()


def at_brasilia(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), tzinfo=BRASILIA).astimezone(timezone.utc)


def digest(data) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def debtor_account(account: ds.Account) -> dict:
    """An account of the dataset as the Payments API writes it (number with its check digit)."""
    return {"ispb": ds.ISPB, "issuer": account.branch_code, "number": account.number + account.check_digit,
            "accountType": ACCOUNT_TYPES[account.type]}


@dataclass
class Rejection:
    code: str
    detail: str


@dataclass
class PaymentConsent:
    consent_id: str
    cpf: str
    cnpj: str | None
    creditor: dict
    payment: dict
    created: datetime
    debtor: dict | None = None  # debtorAccount, as asked or chosen at the approval
    status: str = "AWAITING_AUTHORISATION"
    status_updated: datetime | None = None
    expiration: datetime | None = None
    rejection: Rejection | None = None
    client_id: str | None = None
    approvals: list[str] = field(default_factory=list)
    account_id: str | None = None  # the debtor account in the dataset

    def __post_init__(self) -> None:
        self.status_updated = self.status_updated or self.created
        self.expiration = self.expiration or self.created + AWAITING_LIFETIME

    def holder(self) -> str:
        return self.cnpj or self.cpf

    @property
    def scheduled(self) -> date | None:
        single = (self.payment.get("schedule") or {}).get("single")
        return date.fromisoformat(single["date"]) if single else None

    def set(self, status: str, at: datetime) -> None:
        self.status, self.status_updated = status, at

    def reject(self, at: datetime, code: str, detail: str) -> None:
        self.set("REJECTED", at)
        self.rejection = Rejection(code, detail)

    def refresh(self, now: datetime) -> None:
        if self.status in ("AWAITING_AUTHORISATION", "PARTIALLY_ACCEPTED", "AUTHORISED") and now > self.expiration:
            code, detail = {
                "AWAITING_AUTHORISATION": ("TEMPO_EXPIRADO_AUTORIZACAO", "O consentimento expirou antes de ser autorizado."),
                "PARTIALLY_ACCEPTED": ("NAO_INFORMADO", "As aprovações de múltipla alçada não foram concluídas no prazo."),
                "AUTHORISED": ("TEMPO_EXPIRADO_CONSUMO", "O consentimento autorizado não foi consumido no prazo."),
            }[self.status]
            self.reject(self.expiration, code, detail)


@dataclass
class Payment:
    payment_id: str
    consent_id: str
    end_to_end_id: str
    request: dict  # the payment as asked (one item of data)
    debtor: dict
    account_id: str
    created: datetime
    scheduled: date | None
    status: str = "RCVD"
    status_updated: datetime | None = None
    rejection: Rejection | None = None
    cancellation: dict | None = None
    statuses: list[tuple[str, datetime]] = field(default_factory=list)
    # The organisation that initiated it (the certificate's, or the stand-in's), for the PCM's
    # payment status reports.
    client_org: str | None = None

    def __post_init__(self) -> None:
        self.status_updated = self.status_updated or self.created
        self.statuses.append((self.status, self.created))

    @property
    def amount(self) -> Decimal:
        return Decimal(self.request["payment"]["amount"])

    def set(self, status: str, at: datetime) -> None:
        self.status, self.status_updated = status, at
        self.statuses.append((status, at))


@dataclass
class Remembered:
    """An answer kept for an idempotency key: the data it was for, the status and what to send
    again (a resource id, or the 422's error)."""

    data: str
    status: int
    resource: str | None
    refusal: Refusal | None
    at: datetime


@dataclass
class PaymentStore:
    dataset: ds.Dataset
    step: timedelta = timedelta(seconds=2)
    consents: dict[str, PaymentConsent] = field(default_factory=dict)
    payments: dict[str, Payment] = field(default_factory=dict)
    keys: dict[tuple[str, str, str], Remembered] = field(default_factory=dict)
    lock: threading.RLock = field(default_factory=threading.RLock)
    debits: int = 0

    # --- idempotency ------------------------------------------------------------------------

    def remembered(self, endpoint: str, client: str, key: str, data, now: datetime) -> Remembered | None:
        """The earlier answer for the key; a Refusal ERRO_IDEMPOTENCIA when the data differ."""
        with self.lock:
            for k in [k for k, r in self.keys.items() if now - r.at > IDEMPOTENCY_WINDOW]:
                del self.keys[k]
            found = self.keys.get((endpoint, client, key))
            if found is not None and found.data != digest(data):
                raise Refusal("ERRO_IDEMPOTENCIA", "Erro de idempotência",
                              "A chave de idempotência já foi usada com outro conteúdo.")
            return found

    def remember(self, endpoint: str, client: str, key: str, data, status: int, now: datetime,
                 resource: str | None = None, refusal: Refusal | None = None) -> None:
        with self.lock:
            self.keys[(endpoint, client, key)] = Remembered(digest(data), status, resource, refusal, now)

    # --- consents ---------------------------------------------------------------------------

    def create_consent(self, data: dict, now: datetime, client_id: str | None) -> PaymentConsent:
        cpf, cnpj = parse_consent(data, now)
        consent = PaymentConsent(
            consent_id=f"urn:transmitter:pay-{uuid.uuid4()}", cpf=cpf, cnpj=cnpj,
            creditor=data["creditor"], payment=data["payment"], debtor=data.get("debtorAccount"),
            created=now, client_id=client_id)
        with self.lock:
            self.consents[consent.consent_id] = consent
        return consent

    def consent(self, consent_id: str, now: datetime) -> PaymentConsent | None:
        with self.lock:
            consent = self.consents.get(consent_id)
            if consent is not None:
                consent.refresh(now)
            return consent

    def authorise(self, consent: PaymentConsent, cpf: str | None, now: datetime) -> str | None:
        """The customer's approval; returns an error for the stand-in, or None."""
        with self.lock:
            consent.refresh(now)
            company = self.dataset.company(consent.cnpj)
            cpf = cpf or (consent.approvals[0] if consent.approvals else consent.cpf)
            if consent.status == "PARTIALLY_ACCEPTED":
                if company is None or cpf not in company.representatives:
                    return "the customer does not represent the consent's company"
                if cpf not in consent.approvals:
                    consent.approvals.append(cpf)
                if len(set(consent.approvals)) >= company.approvers:
                    consent.set("AUTHORISED", now)
                    consent.expiration = now + AUTHORISED_LIFETIME
                return None
            if consent.status != "AWAITING_AUTHORISATION":
                return f"consent is {consent.status}"
            if (consent.cnpj is None and cpf != consent.cpf) or (
                    consent.cnpj is not None and (company is None or cpf not in company.representatives)):
                consent.reject(now, "AUTENTICACAO_DIVERGENTE",
                               "O usuário autenticado na detentora diverge do usuário do consentimento.")
                return None
            account = self.choose_account(consent)
            if account is None:
                consent.reject(now, "CONTA_NAO_PERMITE_PAGAMENTO",
                               "A conta selecionada não pertence ao usuário ou não permite pagamentos.")
                return None
            consent.debtor, consent.account_id = debtor_account(account), account.account_id
            creditor = consent.payment["details"]["creditorAccount"]
            if same_account(creditor, consent.debtor):
                consent.reject(now, "CONTAS_ORIGEM_DESTINO_IGUAIS",
                               "A conta selecionada é igual à conta destino.")
                return None
            consent.approvals.append(cpf)
            if company is not None and company.approvers > 1:
                consent.set("PARTIALLY_ACCEPTED", now)
                day = consent.scheduled - timedelta(days=1) if consent.scheduled else brasilia_day(now)
                consent.expiration = at_brasilia(day, 23, 59)
            else:
                consent.set("AUTHORISED", now)
                consent.expiration = now + AUTHORISED_LIFETIME
            return None

    def choose_account(self, consent: PaymentConsent) -> ds.Account | None:
        accounts = self.dataset.accounts_of(consent.holder())
        if consent.debtor is not None:
            return next((a for a in accounts if same_account(debtor_account(a), consent.debtor)), None)
        return next((a for a in accounts if a.type == "CONTA_DEPOSITO_A_VISTA" and a.approvals == 1), None)

    # --- payments ---------------------------------------------------------------------------

    def initiate(self, consent: PaymentConsent, items: list, now: datetime, client_org: str | None = None) -> Payment:
        """A payment under an AUTHORISED consent, or a Refusal; the consent is consumed on both
        but the refusals that leave it as it was."""
        with self.lock:
            consent.refresh(now)
            if consent.status == "PARTIALLY_ACCEPTED":
                raise Refusal("CONSENTIMENTO_PENDENTE_AUTORIZACAO", "Consentimento pendente de autorização",
                              "O consentimento aguarda a aprovação de múltiplas alçadas.")
            if consent.status != "AUTHORISED":
                raise Refusal("CONSENTIMENTO_INVALIDO", "Consentimento inválido",
                              f"O consentimento está em status {consent.status}.")
            try:
                item = parse_payment(items, consent, now)
            except Refusal:
                consent.set("CONSUMED", now)
                raise
            payment = Payment(
                payment_id=f"PAY-{uuid.uuid4().hex[:24]}", consent_id=consent.consent_id,
                end_to_end_id=item["endToEndId"], request=item, debtor=dict(consent.debtor),
                account_id=consent.account_id, created=now, scheduled=consent.scheduled, client_org=client_org)
            self.payments[payment.payment_id] = payment
            consent.set("CONSUMED", now)
            return payment

    def status_events(self, now: datetime) -> list[dict]:
        """The payments' changes to the states the PCM's Payment Status API reports (SCHD, ACSC,
        RJCT, CANC; portal page 1215954945), each payment settled up to now, in time order (at the
        same instant, in the order the payments were created: their ids are random)."""
        events = []
        with self.lock:
            for payment in self.payments.values():
                self.settle(payment, now)
                for status, at in payment.statuses:
                    if status not in REPORTED_STATUSES:
                        continue
                    event = {"paymentId": payment.payment_id, "consentId": payment.consent_id,
                             "clientOrgId": payment.client_org, "paymentStatus": status,
                             "paymentType": "SCHEDULED" if payment.scheduled is not None else "IMMEDIATE",
                             "eventDateTime": at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
                    if status == "RJCT" and payment.rejection is not None:
                        event["statusReasonCode"] = payment.rejection.code
                    if status == "CANC" and payment.cancellation is not None:
                        event["statusReasonCode"] = payment.cancellation["reason"]
                    events.append(event)
        return sorted(events, key=lambda e: e["eventDateTime"])

    def payment(self, payment_id: str, now: datetime) -> Payment | None:
        with self.lock:
            payment = self.payments.get(payment_id)
            if payment is not None:
                self.settle(payment, now)
            return payment

    def of_consent(self, consent_id: str, now: datetime) -> list[Payment]:
        with self.lock:
            found = [p for p in self.payments.values() if p.consent_id == consent_id]
            for p in found:
                self.settle(p, now)
            return found

    def reserved(self, account_id: str, but: Payment) -> Decimal:
        return sum((p.amount for p in self.payments.values()
                    if p.account_id == account_id and p is not but and p.status in ("ACCP", "ACPD")), Decimal("0"))

    def settle(self, payment: Payment, now: datetime) -> None:
        """The payment's steps up to now, each at the moment it happened."""
        if payment.status in FINAL:
            return
        if payment.status == "RCVD" and now >= payment.created + self.step:
            if payment.scheduled is not None:
                payment.set("SCHD", payment.created + self.step)
            else:
                self.accept(payment, payment.created + self.step)
        if payment.status == "SCHD":
            due = at_brasilia(payment.scheduled, 0)
            if now >= due:
                self.accept(payment, due)
        if payment.status == "ACCP":
            accepted = payment.statuses[-1][1]
            if now >= accepted + self.step:
                self.debit(payment, accepted + self.step)

    def accept(self, payment: Payment, at: datetime) -> None:
        """The balance must cover the payment from the moment it settles on: the dataset's own
        entries of the day may come later than the payment (and the running balance never goes
        below zero, docs/transmitter.md)."""
        account = self.dataset.accounts[payment.account_id]
        if payment.amount > lowest_balance(account, at) - self.reserved(account.account_id, payment):
            payment.set("RJCT", at)
            payment.rejection = Rejection("SALDO_INSUFICIENTE", "A conta selecionada não possui saldo suficiente.")
        else:
            payment.set("ACCP", at)

    def debit(self, payment: Payment, at: datetime) -> None:
        account = self.dataset.accounts[payment.account_id]
        self.debits += 1
        creditor = payment.request["creditorAccount"]
        consent = self.consents[payment.consent_id]
        partie = {"partieCnpjCpf": consent.creditor["cpfCnpj"], "partiePersonType": consent.creditor["personType"]}
        if re.fullmatch(r"\d{1,4}", creditor.get("issuer", "")):
            partie["partieBranchCode"] = creditor["issuer"].zfill(4)
        if 9 <= len(creditor["number"]) <= 21:
            partie["partieNumber"], partie["partieCheckDigit"] = creditor["number"][:-1], creditor["number"][-1]
        account.transactions.append(ds.Transaction(
            transaction_id=f"{account.account_id}-P{self.debits:05d}", account_id=account.account_id,
            status="TRANSACAO_EFETIVADA", credit_debit="DEBITO", type="PIX", name=ds.TRANSACTION_NAMES["PIX"],
            amount=payment.amount, timestamp=at, partie=partie))
        # In time order, before the future entries (LANCAMENTO_FUTURO), as the dataset keeps them.
        account.transactions.sort(key=lambda t: (t.timestamp, t.transaction_id))
        payment.set("ACSC", at)

    def cancel(self, payment: Payment, cpf: str, now: datetime) -> None:
        with self.lock:
            self.settle(payment, now)
            if payment.status == "SCHD" and now < at_brasilia(payment.scheduled - timedelta(days=1), 22):
                reason = "CANCELADO_AGENDAMENTO"
            elif payment.status == "PDNG":
                reason = "CANCELADO_PENDENCIA"
            else:
                raise Refusal("PAGAMENTO_NAO_PERMITE_CANCELAMENTO", "Pagamento não permite cancelamento",
                              f"O pagamento está em status {payment.status} e não pode ser cancelado.")
            payment.set("CANC", now)
            payment.cancellation = {"reason": reason, "cancelledFrom": "INICIADORA", "cancelledAt": now,
                                    "cancelledBy": {"document": {"identification": cpf, "rel": "CPF"}}}


def lowest_balance(account: ds.Account, since: datetime) -> Decimal:
    """The lowest running balance of the account's effective entries from `since` on."""
    entries = sorted((t for t in account.transactions if t.status == "TRANSACAO_EFETIVADA"),
                     key=lambda t: (t.timestamp, t.transaction_id))
    balance = sum((t.signed_amount for t in entries if t.timestamp < since), Decimal("0"))
    lowest = balance  # at `since` itself
    for t in entries:
        if t.timestamp >= since:
            balance += t.signed_amount
            lowest = min(lowest, balance)
    return lowest


def same_account(a: dict, b: dict) -> bool:
    return (a.get("ispb"), a.get("issuer"), a.get("number"), a.get("accountType")) == (
        b.get("ispb"), b.get("issuer"), b.get("number"), b.get("accountType"))


def _get(data: dict, path: str):
    node = data
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            raise missing(path)
        node = node[part]
    return node


def _string(data: dict, path: str, pattern: re.Pattern, limit: int) -> str:
    value = _get(data, path)
    if not isinstance(value, str) or len(value) > limit or not pattern.match(value):
        raise invalid(path)
    return value


def _account(data: dict, path: str) -> None:
    account = _get(data, path)
    if not isinstance(account, dict):
        raise invalid(path)
    _string(data, f"{path}.ispb", re.compile(r"^[0-9A-Z]{8}$"), 8)
    _string(data, f"{path}.number", re.compile(r"^[0-9]{1,20}$"), 20)
    if "issuer" in account:
        _string(data, f"{path}.issuer", re.compile(r"^[0-9]{1,4}$"), 4)
    if _get(data, f"{path}.accountType") not in ACCOUNT_TYPES.values():
        raise invalid(f"{path}.accountType")


def _date(value, path: str) -> date:
    if not isinstance(value, str) or not DATE_RE.match(value):
        raise invalid(path)
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise invalid(path) from None


def parse_consent(data: dict, now: datetime) -> tuple[str, str | None]:
    """The checks of POST /consents (Payments 5.0.0, "Validações" 1.3): nothing about the
    customer or the account (1.1), so no balance and no account checks here."""
    if not isinstance(data, dict):
        raise missing("data")
    cpf = _string(data, "loggedUser.document.identification", CPF_RE, 11)
    _string(data, "loggedUser.document.rel", re.compile(r"^[A-Z]{3}$"), 3)
    cnpj = None
    if "businessEntity" in data:
        cnpj = _string(data, "businessEntity.document.identification", CNPJ_RE, 14)
        _string(data, "businessEntity.document.rel", re.compile(r"^[A-Z]{4}$"), 4)
    if _get(data, "creditor.personType") not in ("PESSOA_NATURAL", "PESSOA_JURIDICA"):
        raise invalid("creditor.personType")
    _string(data, "creditor.cpfCnpj", re.compile(r"^([0-9]{11})$|^([0-9A-Z]{12}[0-9]{2})$"), 14)
    _string(data, "creditor.name", TEXT_RE, 150)
    payment = _get(data, "payment")
    if _get(data, "payment.type") != "PIX":
        raise invalid("payment.type")
    if _get(data, "payment.currency") != ds.CURRENCY:
        raise invalid("payment.currency")
    amount = _string(data, "payment.amount", AMOUNT_RE, 19)
    if Decimal(amount) <= 0:
        raise Refusal("DETALHE_PAGAMENTO_INVALIDO", "Detalhe do pagamento inválido", "payment.amount deve ser positivo.")
    instrument = _get(data, "payment.details.localInstrument")
    if instrument not in ("MANU", "DICT", "QRDN", "QRES", "INIC", "APES", "APDN"):
        raise invalid("payment.details.localInstrument")
    if instrument not in OFFERED_INSTRUMENTS:
        raise Refusal("FORMA_PAGAMENTO_INVALIDA", "Forma de pagamento inválida",
                      f"Modalidade de pagamento não suportada (localInstrument - {instrument}).")
    details = payment["details"]
    if instrument == "DICT" and not details.get("proxy"):
        raise Refusal("DETALHE_PAGAMENTO_INVALIDO", "Detalhe do pagamento inválido", "proxy é obrigatório para DICT.")
    if instrument == "MANU" and "proxy" in details:
        raise Refusal("DETALHE_PAGAMENTO_INVALIDO", "Detalhe do pagamento inválido", "proxy não deve ser informado para MANU.")
    _account(data, "payment.details.creditorAccount")
    if "debtorAccount" in data:
        _account(data, "debtorAccount")
    has_date, schedule = "date" in payment, payment.get("schedule")
    if has_date == (schedule is not None):
        raise Refusal("PARAMETRO_INVALIDO", "Parâmetro inválido", "Informe payment.date ou payment.schedule, apenas um.")
    today = brasilia_day(now)
    if has_date:
        if _date(payment["date"], "payment.date") != today:
            raise Refusal("DATA_PAGAMENTO_INVALIDA", "Data de pagamento inválida",
                          "Um pagamento imediato deve ter a data de hoje (horário de Brasília).")
    else:
        if not isinstance(schedule, dict) or not set(schedule) & {"single", "daily", "weekly", "monthly", "custom"}:
            raise invalid("payment.schedule")
        if set(schedule) - {"additionalInformation"} != {"single"}:
            raise Refusal("FORMA_PAGAMENTO_INVALIDA", "Forma de pagamento inválida",
                          "Modalidade de pagamento não suportada (agendamento recorrente).")
        # Required by the schema for every schedule, the single one too (docs/spec-findings.md).
        _string(data, "payment.schedule.additionalInformation", re.compile(r"^[\w\W\s]*$"), 255)
        day = _date((schedule["single"] or {}).get("date") if isinstance(schedule["single"], dict) else None,
                    "payment.schedule.single.date")
        if not today < day <= today + MAX_SCHEDULE:
            raise Refusal("DATA_PAGAMENTO_INVALIDA", "Data de pagamento inválida",
                          "A data do agendamento deve estar entre amanhã e 730 dias.")
    purpose = payment.get("purpose")
    if purpose is not None and purpose != ("SINGLE_SCHEDULED" if schedule else "IMMEDIATE"):
        raise Refusal("PROPOSITO_INVALIDO", "Propósito inválido",
                      "O propósito informado é incompatível com os dados do pagamento.")
    return cpf, cnpj


# The endToEndId's yyyyMMddHHmm is UTC (EndToEndIdWithoutRestriction, Payments API 5.0.0): the
# submission's, within 12 hours of the processing, for an immediate Pix; the scheduled date at
# 15:00 UTC for a scheduled one (the holder's window is that day, 00:00 to 23:59 in Brasília).
E2E_TOLERANCE = timedelta(hours=12)


def check_end_to_end(e2e: str, scheduled: date | None, now: datetime) -> None:
    found = E2E_RE.match(e2e)
    try:
        moment = datetime(int(found.group(2)), int(found.group(3)), int(found.group(4)), int(found.group(5)),
                          int(found.group(6)), tzinfo=timezone.utc)
    except ValueError:
        raise Refusal("PARAMETRO_INVALIDO", "Parâmetro inválido", "Data de liquidação inválida") from None
    if scheduled is not None:
        if moment.date() != scheduled:
            raise Refusal("PARAMETRO_INVALIDO", "Parâmetro inválido",
                          "endToEndId com data diferente da data do agendamento.")
    elif abs(moment - now.astimezone(timezone.utc)) > E2E_TOLERANCE:
        raise Refusal("PARAMETRO_INVALIDO", "Parâmetro inválido",
                      "endToEndId fora da tolerância de 12 horas do horário de processamento (UTC).")


def parse_payment(items, consent: PaymentConsent, now: datetime) -> dict:
    """The checks of POST /pix/payments against the consent (Validações 2.2)."""
    if not isinstance(items, list) or not items:
        raise missing("data")
    if len(items) != 1:
        raise Refusal("PARAMETRO_INVALIDO", "Parâmetro inválido", "Um consentimento sem recorrência autoriza um pagamento.")
    item = items[0]
    if not isinstance(item, dict):
        raise invalid("data")
    e2e = _string(item, "endToEndId", E2E_RE, 32)
    _string(item, "cnpjInitiator", CNPJ_RE, 14)
    amount = _string(item, "payment.amount", AMOUNT_RE, 19)
    currency = _get(item, "payment.currency")
    instrument = _get(item, "localInstrument")
    _account(item, "creditorAccount")
    asked = consent.payment
    check_end_to_end(e2e, consent.scheduled, now)
    if (amount != asked["amount"] or currency != asked["currency"] or instrument != asked["details"]["localInstrument"]
            or not same_account(item["creditorAccount"], asked["details"]["creditorAccount"])
            or item.get("proxy") != asked["details"].get("proxy")):
        raise Refusal("PAGAMENTO_DIVERGENTE_CONSENTIMENTO", "Pagamento divergente do consentimento",
                      "Os dados do pagamento divergem dos dados do consentimento.")
    if "consentId" in item and item["consentId"] != consent.consent_id:
        raise Refusal("PAGAMENTO_DIVERGENTE_CONSENTIMENTO", "Pagamento divergente do consentimento",
                      "consentId diverge do consentimento do token.")
    return item
