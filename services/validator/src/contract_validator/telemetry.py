"""Client-side telemetry: one PCM report (role CLIENT) per Open Finance exchange, as the
receiving institution would send it (docs/telemetry.md).

The time runs from just before the request until the last byte of the response, before any
processing (Manual de APIs 5.3.2 V); the walk measures it. The additionalInfo follows the portal's
pages (Consentimento and Contas, Regras de Obrigatoriedade; for Payments, "Iniciação de
Pagamentos - Regras de Obrigatoriedade (additionalInfo)", 1621622796, version 25 of 2026-11-17).
The Payments API's bodies are signed: its fields come from the decoded messages, and what a
payment's report needs from its consent (the payment type) from the run's earlier exchanges.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .rules import Exchange
from .signatures import decode, strip
from .spec import Spec

UUID = re.compile(r"^[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")
REPORTED_METHODS = {"GET", "POST", "PUT", "DELETE", "PATCH"}


@dataclass(frozen=True)
class Parties:
    """The two institutions of every exchange; the proxy has the same ids."""

    client_org_id: str = str(uuid.uuid5(uuid.NAMESPACE_DNS, "receiver.ofb.svc"))
    server_org_id: str = str(uuid.uuid5(uuid.NAMESPACE_DNS, "transmitter.ofb.svc"))
    client_ss_id: str = str(uuid.uuid5(uuid.NAMESPACE_DNS, "software-statement.receiver.ofb.svc"))
    # https://{host}/{prefix} in the PCM's rule, whatever the local transport is.
    endpoint_uri_prefix: str = "https://proxy.ofb.svc"
    # Local only, like the tokens it hashes.
    token_pepper: str = "local-cluster-only"


# Stand-in for the organizationId of the client's certificate, read by the transmitter (limits)
# and the proxy (server reports).
ORIGIN_HEADER = "x-mock-client-org-id"


def run_receiver(run_id: str) -> str:
    """Each run is a receiving institution of its own, so the transmitter's monthly limits start
    from zero for it (a fixed receiver would carry the counts across the runs of a campaign)."""
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"run-{run_id}.receiver.ofb.svc"))


def whole_ms(seconds: float) -> int:
    """Whole milliseconds, rounded up: the portal leaves out reports with processTimespan 0."""
    return max(1, math.ceil(seconds * 1000))


def utc_ms(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def token_id(token: str, pepper: str) -> str:
    """The portal's recipe: SHA-256 of token + pepper, its first 72 bits, Base64URL."""
    return base64.urlsafe_b64encode(hashlib.sha256((token + pepper).encode()).digest()[:9]).decode()


def _document(body: bytes | None) -> Any:
    try:
        return json.loads(body) if body else None
    except ValueError:
        pass
    payload = decode(body.decode("ascii", "replace").strip()) if body else None  # a signed message
    return strip(payload) if payload else None


def _data(body: bytes | None) -> dict[str, Any]:
    """The body's data object, or its first item when data is a list."""
    document = _document(body)
    data = document.get("data") if isinstance(document, dict) else None
    if isinstance(data, list):
        data = data[0] if data else None
    return data if isinstance(data, dict) else {}


def _linked(data: dict[str, Any]) -> bool:
    journey = data.get("journey")
    return isinstance(journey, dict) and str(journey.get("isLinked")).lower() == "true"


def _put(info: dict[str, Any], name: str, value: Any) -> None:
    if isinstance(value, str) and value:
        info[name] = value


def additional_info(ex: Exchange, template: str, parties: Parties) -> dict[str, Any]:
    """template: the operation's path in its own API, e.g. /consents/{consentId}."""
    info: dict[str, Any] = {}
    token = ex.request_headers.get("authorization", "")[7:]
    success = ex.status < 400
    if success:
        _put(info, "tokenId", token_id(token, parties.token_pepper) if token else None)
    if not template.startswith("/consents"):
        _put(info, "consentId", token if token.startswith("urn:") else None)  # the bearer is the consent here
        return info

    data = _data(ex.body) if success else {}
    if template == "/consents":  # POST
        info["authorisationFlowIntent"] = "HYBRID_FLOW"
        info["personType"] = "PJ" if _data(ex.request_body).get("businessEntity") else "PF"
        _put(info, "consentId", data.get("consentId"))
    elif ex.method != "POST" or success:
        _put(info, "consentId", ex.path.split("/consents/")[-1].split("/")[0])
    if ex.method in ("POST", "GET"):
        if template in ("/consents", "/consents/{consentId}"):
            info["journeyIsLinked"] = "TRUE" if _linked(data) or _linked(_data(ex.request_body)) else "FALSE"
        _put(info, "expirationDateTime", data.get("expirationDateTime"))
    if ex.method == "GET" and template == "/consents/{consentId}":
        _put(info, "status", data.get("status"))
        rejection = data.get("rejection")
        if data.get("status") == "REJECTED" and isinstance(rejection, dict):
            _put(info, "rejectedBy", rejection.get("rejectedBy"))
            reason = rejection.get("reason")
            _put(info, "rejectionReasonCode", reason.get("code") if isinstance(reason, dict) else None)
    return info


# A company's profile in the reports of its payment consents: synthetic, like the companies (the
# receiver would take them from official sources). Natureza jurídica 2062: sociedade empresária
# limitada; porte 03: demais.
COMPANY_PROFILE = {"naturezaJuridica": "2062", "porteEmpresa": "03"}


@dataclass
class PaymentsMemory:
    """What the payments' reports need from earlier exchanges of the run: each consent's payment
    type and instrument, each payment's consent."""

    consents: dict[str, tuple[str, str]] | None = None
    payments: dict[str, str] | None = None

    def __post_init__(self) -> None:
        self.consents, self.payments = self.consents or {}, self.payments or {}


def payment_type(payment: dict) -> str:
    """The rule of V5: by purpose; without it, by the date or the schedule (the rule of V4)."""
    purpose = payment.get("purpose")
    if purpose:
        return {"IMMEDIATE": "IMMEDIATE", "SINGLE_SCHEDULED": "SCHEDULED", "RECURRENT_SCHEDULED": "RECURRENT"}.get(purpose, purpose)
    schedule = payment.get("schedule")
    if not schedule:
        return "IMMEDIATE"
    return "SCHEDULED" if "single" in schedule else "RECURRENT"


def _errors(ex: Exchange) -> str | None:
    document = _document(ex.body)
    errors = document.get("errors") if isinstance(document, dict) else None
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        return errors[0].get("code")
    return None


def payments_info(ex: Exchange, template: str, parties: Parties, memory: PaymentsMemory) -> dict[str, Any]:
    info: dict[str, Any] = {}
    token = ex.request_headers.get("authorization", "")[7:]
    success = 200 <= ex.status < 300
    if success:
        _put(info, "tokenId", token_id(token, parties.token_pepper) if token else None)
    if ex.status >= 400 and ex.status != 408:
        _put(info, "errorCodes", _errors(ex))
    data = _data(ex.body) if success else {}
    asked = _document(ex.request_body) if ex.request_body else None
    asked = asked.get("data") if isinstance(asked, dict) else None
    path_consent = ex.path.split("/consents/")[-1].split("/")[0] if "/consents/" in ex.path else None
    if template == "/consents":
        payment = (asked or {}).get("payment") or {}
        kind, instrument = payment_type(payment), (payment.get("details") or {}).get("localInstrument")
        info["authorisationFlowIntent"] = "HYBRID_FLOW"
        info["personType"] = "PJ" if (asked or {}).get("businessEntity") else "PF"
        info["paymentType"] = kind
        _put(info, "localInstrument", instrument)
        if (asked or {}).get("businessEntity"):
            info["companyProfileInfo"] = dict(COMPANY_PROFILE)
            info.update(COMPANY_PROFILE)
        if success:
            _put(info, "consentId", data.get("consentId"))
            _put(info, "status", data.get("status"))
            if data.get("consentId"):
                memory.consents[data["consentId"]] = (kind, instrument)
            if ex.status == 201 and kind in ("SCHEDULED", "RECURRENT") and payment.get("schedule"):
                info["paymentSchedule"] = json.dumps(payment["schedule"], separators=(",", ":"), ensure_ascii=False)
        return info
    if template.startswith("/consents/{consentId}"):
        _put(info, "consentId", path_consent)
        if template == "/consents/{consentId}" and success:
            _put(info, "status", data.get("status"))
            rejection = data.get("rejectionReason")
            if data.get("status") == "REJECTED" and isinstance(rejection, dict):
                _put(info, "rejectionReasonCode", rejection.get("code"))
                _put(info, "rejectionReasonDetail", rejection.get("detail"))
        return info
    # The payments: the consent of the token (creation) or of the payment (query, cancellation).
    info["authorisationFlow"] = "HYBRID_FLOW"
    from .auth import consent_of
    if template == "/pix/payments":
        consent = consent_of(token or None)
    else:
        payment_id = ex.path.rsplit("/", 1)[-1]
        consent = data.get("consentId") or memory.payments.get(payment_id)
    _put(info, "consentId", consent)
    kind, instrument = memory.consents.get(consent or "", (None, None))
    if ex.method in ("POST", "PATCH"):
        _put(info, "paymentType", kind)
    if success:
        _put(info, "status", data.get("status"))
    if template == "/pix/payments" and ex.status == 201:
        rows = (_document(ex.body) or {}).get("data") or []
        info["paymentList"] = [{"paymentId": row.get("paymentId"), "consentId": row.get("consentId") or consent,
                                "statusUpdateDateTime": row.get("statusUpdateDateTime"), "status": row.get("status"),
                                "rejectionReasonCode": (row.get("rejectionReason") or {}).get("code", ""),
                                "rejectionReasonDetail": (row.get("rejectionReason") or {}).get("detail", "")}
                               for row in rows if isinstance(row, dict)]
        for row in info["paymentList"]:
            if row["paymentId"] and consent:
                memory.payments[row["paymentId"]] = consent
    if template == "/pix/payments/{paymentId}" and success:
        if ex.method == "PATCH":
            _put(info, "localInstrument", instrument)
        rejection = data.get("rejectionReason")
        if data.get("status") == "RJCT" and isinstance(rejection, dict):
            _put(info, "rejectionReasonCode", rejection.get("code"))
            _put(info, "rejectionReasonDetail", rejection.get("detail"))
        cancellation = data.get("cancellation")
        if data.get("status") == "CANC" and isinstance(cancellation, dict):
            _put(info, "cancellationReason", cancellation.get("reason"))
            _put(info, "cancelledFrom", cancellation.get("cancelledFrom"))
    return info


def client_report(spec: Spec, ex: Exchange, parties: Parties, memory: PaymentsMemory | None = None) -> dict[str, Any] | None:
    """None when the operation is not in the specification: the PCM has no endpoint for it."""
    operation = spec.operation(ex.method, ex.path)
    if operation is None or ex.method not in REPORTED_METHODS or ex.started is None:
        return None
    report: dict[str, Any] = {
        "role": "CLIENT", "endpoint": spec.prefix + operation.template, "httpMethod": ex.method,
        "statusCode": ex.status, "timestamp": utc_ms(ex.started), "processTimespan": whole_ms(ex.seconds),
        "clientOrgId": parties.client_org_id, "serverOrgId": parties.server_org_id,
        "clientSSId": parties.client_ss_id, "endpointUriPrefix": parties.endpoint_uri_prefix,
        "additionalInfo": (payments_info(ex, operation.template, parties, memory if memory is not None else PaymentsMemory())
                           if spec.prefix.startswith("/open-banking/payments/") else additional_info(ex, operation.template, parties)),
    }
    if ex.interaction_id and UUID.match(ex.interaction_id):
        report["fapiInteractionId"] = ex.interaction_id
    return report


def client_record(run_id: str, walk_id: str, spec: Spec, ex: Exchange, parties: Parties,
                  memory: PaymentsMemory | None = None) -> dict[str, Any] | None:
    report = client_report(spec, ex, parties, memory)
    if report is None:
        return None
    return {"run_id": run_id, "walk_id": walk_id, "sent_at": utc_ms(datetime.now(timezone.utc)), "report": report}
