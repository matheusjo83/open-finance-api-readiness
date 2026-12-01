"""The PCM's payment status reports (Payment Status API, `/report-api/v1/payments/status`) that
the transmitter, as the holder, owes for its payments, and the reporting defects drawn on them
(v3.1.0; docs/telemetry.md, docs/defects.md).

The transmitter keeps the record of its payments' states (the stand-in
`GET /mock/payment-status-events`: SCHD, ACSC, RJCT, CANC, each with its type, reason,
organisation and time). On POST /_proxy/flush the proxy reads it, writes each payment's reports
as the holder would send them (PaymentStatusRequest of the pinned PCM spec) to
`s3://lakehouse/pcm/payment-status/run=<run_id>/`, and labels each payment, clean or not, in the
run's labels: the unit is the payment (`interaction_id` `payment-status:<paymentId>`).

Each line is `{"run_id", "sent_at", "report"}`, as the other PCM lines: `sent_at` is when the
holder sent the report, for its deadline (08:00 in Brasília of the day after the event, portal
page 1215954945). The walk lasts minutes, so the time of sending is simulated: the flush's
moment, or later for `status-report-late`.

One draw per payment, keyed on the seed and the payment's order in the run (its id is new in
every run), walks the classes that apply to it, in catalogue order, accumulating their rates: at
most one defect per payment. The classes, by the portal's pages of 2026-11-17:

- the five checks between the payments' reports and the status reports (2084667493):
  `status-report-missing` (no report of the payment), `payment-type-mismatch` (another
  `paymentType`), `final-status-mismatch` (another final state), `reason-missing` (an RJCT or a
  CANC without its `statusReasonCode`), `schd-missing` (a scheduled payment neither rejected nor
  cancelled without its SCHD). A scheduled payment the walk leaves SCHD has no other report, so
  leaving its SCHD out leaves nothing: such a payment is `schd-missing`'s, the more specific
  class, and `status-report-missing` takes the others (decision 61);
- `status-report-late`: sent after the deadline (1215954945);
- `status-report-discarded`: a report the PCM discards (2253488217): an `eventDateTime` older
  than 7 days or more than 5 minutes ahead of the sending, a property outside the contract;
- `invalid-reason-code`: a reason outside the codes of its status (2084667477).

Each defect keeps the others' checks true, so one class makes one rule fire: a final state turned
RJCT carries a valid reason, one turned ACSC none.
"""

from __future__ import annotations

import hashlib
import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

BRASILIA = ZoneInfo("America/Sao_Paulo")
ROUTE = "payment-status"
PATH = "/report-api/v1/payments/status"
FINAL = ("ACSC", "RJCT", "CANC")
# The reasons of each status the PCM accepts (portal page 2084667477, 2026-11-17).
CANCEL_REASONS = ("CANCELADO_AGENDAMENTO", "CANCELADO_PENDENCIA", "CANCELADO_MULTIPLAS_ALCADAS")
REJECT_REASONS = (
    "AUTENTICACAO_DIVERGENTE", "COBRANCA_INVALIDA", "CONSENTIMENTO_INVALIDO", "CONTA_NAO_PERMITE_PAGAMENTO",
    "CONTAS_ORIGEM_DESTINO_IGUAIS", "DETALHE_PAGAMENTO_INVALIDO", "DETALHE_TENTATIVA_INVALIDO",
    "FALHA_AGENDAMENTO_PAGAMENTOS", "FALHA_INFRAESTRUTURA", "FALHA_INFRAESTRUTURA_DETENTORA",
    "FALHA_INFRAESTRUTURA_DICT", "FALHA_INFRAESTRUTURA_ICP", "FALHA_INFRAESTRUTURA_PSP_RECEBEDOR",
    "FALHA_INFRAESTRUTURA_SPI", "FLUXO_NAO_SUPORTADO_PRODUTO", "FORA_PRAZO_PERMITIDO",
    "LIMITE_PERIODO_QUANTIDADE_EXCEDIDO", "LIMITE_PERIODO_VALOR_EXCEDIDO", "LIMITE_TENTATIVAS_EXCEDIDO",
    "LIMITE_VALOR_TOTAL_CONSENTIMENTO_EXCEDIDO", "LIMITE_VALOR_TRANSACAO_CONSENTIMENTO_EXCEDIDO", "NAO_INFORMADO",
    "PAGAMENTO_DIVERGENTE_CONSENTIMENTO", "PAGAMENTO_RECUSADO_DETENTORA", "PAGAMENTO_RECUSADO_SPI",
    "QRCODE_INVALIDO", "REJEITADO_USUARIO", "SALDO_INSUFICIENTE", "TEMPO_EXPIRADO_AUTORIZACAO",
    "TEMPO_EXPIRADO_CONSUMO", "TITULARIDADE_INCONSISTENTE", "VALOR_ACIMA_LIMITE", "VALOR_INVALIDO")


@dataclass
class Payment:
    """One payment's events as the transmitter recorded them, in time order."""

    payment_id: str
    events: list[dict[str, Any]]

    @property
    def statuses(self) -> list[str]:
        return [e["paymentStatus"] for e in self.events]

    @property
    def final(self) -> dict[str, Any] | None:
        return next((e for e in reversed(self.events) if e["paymentStatus"] in FINAL), None)

    @property
    def scheduled(self) -> bool:
        return self.events[0]["paymentType"] == "SCHEDULED"


@dataclass
class Reported:
    """What is sent for a payment: its reports and their time of sending, and the label."""

    reports: list[dict[str, Any]]
    sent_at: list[datetime]
    variant: str | None = None
    target: str | None = None
    detail: str | None = None


# Every class at 0.12 by default (decision 61): one draw per payment, so they add up to 0.96 and
# the CI's walk, about ten payments, gets some of them; the jobs' tests and the campaign get all.
DEFAULT_RATE = 0.12


@dataclass(frozen=True)
class StatusDefect:
    id: str
    description: str
    applies: Callable[[Payment], bool]
    inject: Callable[[Reported, Payment, random.Random], None]
    default_rate: float = DEFAULT_RATE
    layer: str = "reporting"


def _deadline(event_time: datetime) -> datetime:
    """08:00 in Brasília of the day after the event's day in Brasília."""
    day = event_time.astimezone(BRASILIA).date() + timedelta(days=1)
    return datetime(day.year, day.month, day.day, 8, 0, tzinfo=BRASILIA).astimezone(timezone.utc)


def parse_time(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _missing(r: Reported, p: Payment, rng: random.Random) -> None:
    r.reports, r.sent_at, r.target = [], [], "all"
    r.detail = f"{len(p.events)} report(s) not sent"


def _type(r: Reported, p: Payment, rng: random.Random) -> None:
    other = "IMMEDIATE" if p.scheduled else "SCHEDULED"
    for report in r.reports:
        report["paymentType"] = other
    r.target, r.detail = "paymentType", f"{p.events[0]['paymentType']} -> {other}"


def _final(r: Reported, p: Payment, rng: random.Random) -> None:
    report = next(x for x in reversed(r.reports) if x["paymentStatus"] in FINAL)
    was = report["paymentStatus"]
    if was == "ACSC":
        report["paymentStatus"], report["statusReasonCode"] = "RJCT", "SALDO_INSUFICIENTE"
    else:
        report["paymentStatus"] = "ACSC"
        report.pop("statusReasonCode", None)
    r.target, r.detail = "paymentStatus", f"{was} -> {report['paymentStatus']}"


def _reason(r: Reported, p: Payment, rng: random.Random) -> None:
    report = next(x for x in r.reports if x["paymentStatus"] in ("RJCT", "CANC"))
    r.variant = rng.choice(["absent", "empty"])
    if r.variant == "absent":
        report.pop("statusReasonCode", None)
    else:
        report["statusReasonCode"] = ""
    r.target, r.detail = "statusReasonCode", f"{report['paymentStatus']}: {r.variant}"


def _schd(r: Reported, p: Payment, rng: random.Random) -> None:
    keep = [i for i, x in enumerate(r.reports) if x["paymentStatus"] != "SCHD"]
    r.reports, r.sent_at = [r.reports[i] for i in keep], [r.sent_at[i] for i in keep]
    r.target, r.detail = "SCHD", "the SCHD report not sent"


def _late(r: Reported, p: Payment, rng: random.Random) -> None:
    index = rng.randrange(len(r.reports))
    deadline = _deadline(parse_time(r.reports[index]["eventDateTime"]))
    r.sent_at[index] = deadline + timedelta(minutes=rng.randint(1, 240))
    r.target, r.detail = r.reports[index]["paymentStatus"], f"sent {utc(r.sent_at[index])}, deadline {utc(deadline)}"


def _discarded(r: Reported, p: Payment, rng: random.Random) -> None:
    index = rng.randrange(len(r.reports))
    report, sent = r.reports[index], r.sent_at[index]
    r.variant = rng.choice(["older-than-7-days", "in-the-future", "unknown-property"])
    if r.variant == "older-than-7-days":
        report["eventDateTime"] = utc(sent - timedelta(days=8))
    elif r.variant == "in-the-future":
        report["eventDateTime"] = utc(sent + timedelta(minutes=10))
    else:
        report["_storageId"] = f"{rng.getrandbits(32):08x}"
    r.target, r.detail = report["paymentStatus"], r.variant


def _invalid_reason(r: Reported, p: Payment, rng: random.Random) -> None:
    report = next(x for x in r.reports if x["paymentStatus"] in ("RJCT", "CANC"))
    # A code of the other status, or one of no status at all.
    other = rng.choice(CANCEL_REASONS if report["paymentStatus"] == "RJCT" else REJECT_REASONS)
    r.variant = rng.choice(["other-status", "unknown"])
    report["statusReasonCode"] = other if r.variant == "other-status" else "MOTIVO_NAO_PREVISTO"
    r.target, r.detail = "statusReasonCode", f"{report['paymentStatus']}: {report['statusReasonCode']}"


def _with_reason(p: Payment) -> bool:
    return any(s in ("RJCT", "CANC") for s in p.statuses)


def _schd_applies(p: Payment) -> bool:
    return p.scheduled and "SCHD" in p.statuses and not _with_reason(p)


STATUS_CATALOGUE = (
    StatusDefect("status-report-missing", "No status report of the payment",
                 lambda p: not _schd_applies(p), _missing),
    StatusDefect("payment-type-mismatch", "The status reports carry another paymentType", lambda p: True, _type),
    StatusDefect("final-status-mismatch", "The final state reported is another", lambda p: p.final is not None, _final),
    StatusDefect("reason-missing", "An RJCT or a CANC reported without its statusReasonCode", _with_reason, _reason),
    StatusDefect("schd-missing", "A scheduled payment, neither rejected nor cancelled, without its SCHD",
                 _schd_applies, _schd),
    StatusDefect("status-report-late", "A report sent after 08:00 in Brasília of the day after its event",
                 lambda p: True, _late),
    StatusDefect("status-report-discarded", "A report the PCM discards (its eventDateTime, a property)",
                 lambda p: True, _discarded),
    StatusDefect("invalid-reason-code", "A reason outside the codes of its status", _with_reason, _invalid_reason),
)
STATUS_IDS = frozenset(d.id for d in STATUS_CATALOGUE)


def _uniform(text: str) -> float:
    return int.from_bytes(hashlib.sha256(text.encode()).digest()[:8], "big") / 2**64


def choose(seed: int, rates: dict[str, float], payment: Payment, ordinal: int) -> tuple[StatusDefect, random.Random] | None:
    key = f"{seed}|{ROUTE}|{ordinal}"
    draw, cumulative = _uniform(key), 0.0
    for defect in STATUS_CATALOGUE:
        rate = rates.get(defect.id, 0.0)
        if rate <= 0 or not defect.applies(payment):
            continue
        cumulative += rate
        if draw < cumulative:
            return defect, random.Random(f"{key}|{defect.id}")
    return None


def report_of(event: dict[str, Any]) -> dict[str, Any]:
    """A PaymentStatusRequest (pinned PCM spec), from the transmitter's event."""
    report = {k: event[k] for k in ("eventDateTime", "consentId", "clientOrgId", "paymentId", "paymentStatus",
                                    "paymentType")}
    if event.get("statusReasonCode"):
        report["statusReasonCode"] = event["statusReasonCode"]
    return report


def payments_of(events: list[dict[str, Any]]) -> list[Payment]:
    """The payments of the events, in the order of their first event."""
    by_id: dict[str, Payment] = {}
    for event in events:
        by_id.setdefault(event["paymentId"], Payment(event["paymentId"], [])).events.append(event)
    return list(by_id.values())


def reported(payment: Payment, now: datetime, defect: StatusDefect | None, rng: random.Random | None) -> Reported:
    """The payment's reports, sent at `now` (never before their event), with the defect if any."""
    reports = [report_of(e) for e in payment.events]
    sent = [max(now, parse_time(e["eventDateTime"])) for e in payment.events]
    out = Reported(reports, sent)
    if defect is not None:
        defect.inject(out, payment, rng)
    return out


def check_rates(rates: dict[str, float]) -> None:
    """One draw per payment: the classes add up to at most 1."""
    total = sum(rates.get(d.id, 0.0) for d in STATUS_CATALOGUE)
    if total > 1 + 1e-9:
        raise ValueError(f"payment status defect rates add up to {total:.2f}; at most 1 so one draw picks one class")
