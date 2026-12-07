"""HTTP layer of the Payments API 5.0.0 (decision 54): the seven operations, signed messages
(jws.py) and idempotency over the state machines of payments.py.

Access (the specification's "Controle de acesso"): the consents, the queries and the
cancellations take a client_credentials token with scope `payments`; the creation of a payment an
authorization_code token whose `consent:<id>` names the payment consent. Outside the gateway the
stand-ins of app.py apply: any bearer, and the consent id as the bearer of the payment's creation;
the caller's organisation is then `x-mock-client-org-id` (or the default receiver's).

Order of the checks: the token, x-fapi-interaction-id, the content type, the signature (400
BAD_SIGNATURE), the claims (403 INVALID_CLIENT), x-idempotency-key, then the message (422).
Successful answers and 422s are signed JWTs for the caller's organisation; the other errors are
the JSON ResponseError.

The security layer's defects of this API (security.py, `defects`) each leave one check out.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

from fastapi import FastAPI, Request
from fastapi.responses import Response

from . import jws
from .payments import Payment, PaymentConsent, PaymentStore, Refusal

PAYMENTS = "/open-banking/payments/v5"
VERSION = "5.0.0"
JWT = "application/jwt"
IDEMPOTENCY = "x-idempotency-key"


@dataclass
class Context:
    """What the routes need from app.py."""

    store: PaymentStore
    signer: jws.Signer
    directory: jws.Directory
    replays: jws.Replays
    clock: Callable[[], datetime]
    # The base URL of the links and the audiences a request may name besides the host it reached.
    link_base: str
    audiences: tuple[str, ...]
    error: Callable  # ApiError's constructor
    interaction_id: Callable
    require_bearer: Callable
    fapi_caller: Callable
    headers: Callable
    origin: Callable  # the caller's organisation
    defects: frozenset[str] = field(default_factory=frozenset)


def fmt(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def register(app: FastAPI, ctx: Context) -> None:
    store, clock = ctx.store, ctx.clock

    def link(path: str) -> str:
        return f"{ctx.link_base}{path}"

    # response-wrong-key: a key of the same kid that the Directory does not publish;
    # response-claims-wrong: an iss that is not the transmitter's organisation.
    signer = ctx.signer
    if "response-wrong-key" in ctx.defects:
        signer = jws.Signer.generate(signer.organisation_id, signer.kid)
    if "response-claims-wrong" in ctx.defects:
        signer = jws.Signer(str(uuid.uuid4()), signer.kid, signer.key)

    def signed(request: Request, body: dict, status: int) -> Response:
        token = signer.sign(body, ctx.origin(request), clock())
        return Response(token, status_code=status, headers=ctx.headers(request), media_type=JWT)

    def refused(request: Request, refusal: Refusal) -> Response:
        body = {"errors": [{"code": refusal.code, "title": refusal.title, "detail": refusal.detail}],
                "meta": {"requestDateTime": fmt(clock())}}
        return signed(request, body, 422)

    def client_of(request: Request, caller) -> str:
        return caller.client_id if caller is not None else ctx.origin(request)

    async def message(request: Request, caller) -> dict:
        """The request's verified payload without its claims."""
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != JWT:
            raise ctx.error(415, "FORMATO_NAO_SUPORTADO", "Formato não suportado", "O corpo deve ser application/jwt.")
        token = (await request.body()).decode("ascii", "replace").strip()
        path = request.url.path
        audiences = {f"{base}{path}" for base in (ctx.link_base, *ctx.audiences)}
        audiences.add(f"{request.url.scheme}://{request.url.netloc}{path}")
        try:
            payload = jws.verify(token, ctx.directory, ctx.origin(request), audiences, clock(), ctx.replays,
                                 client_of(request, caller), ctx.defects)
        except jws.BadSignature as exc:
            raise ctx.error(400, "BAD_SIGNATURE", "Assinatura inválida", str(exc)) from None
        except jws.InvalidClaims as exc:
            raise ctx.error(403, "INVALID_CLIENT", "Claims inválidas", str(exc)) from None
        return jws.strip(payload)

    def idempotency_key(request: Request) -> str:
        key = request.headers.get(IDEMPOTENCY, "")
        if not key or len(key) > 40 or key != key.strip():
            raise ctx.error(400, "PARAMETRO_NAO_INFORMADO", "Parâmetro não informado",
                            f"O cabeçalho {IDEMPOTENCY} é obrigatório.")
        return key

    def owned(consent_client: str | None, caller) -> None:
        if caller is not None and consent_client != caller.client_id:
            raise ctx.error(403, "NAO_AUTORIZADO", "Recurso de outro cliente", "O recurso não pertence ao cliente do token.")

    def find_consent(consent_id: str) -> PaymentConsent:
        consent = store.consent(consent_id, clock())
        if consent is None:
            raise ctx.error(404, "NAO_ENCONTRADO", "Consentimento não encontrado", f"consentId {consent_id} não existe.")
        return consent

    def find_payment(payment_id: str) -> Payment:
        payment = store.payment(payment_id, clock())
        if payment is None:
            raise ctx.error(404, "NAO_ENCONTRADO", "Pagamento não encontrado", f"paymentId {payment_id} não existe.")
        return payment

    # --- bodies ---------------------------------------------------------------------------

    def consent_data(consent: PaymentConsent, read: bool) -> dict:
        data = {
            "consentId": consent.consent_id,
            "creationDateTime": fmt(consent.created),
            "expirationDateTime": fmt(consent.expiration),
            "statusUpdateDateTime": fmt(consent.status_updated),
            "status": consent.status,
            "loggedUser": {"document": {"identification": consent.cpf, "rel": "CPF"}},
            "creditor": consent.creditor,
            "payment": consent.payment,
        }
        if consent.cnpj:
            data["businessEntity"] = {"document": {"identification": consent.cnpj, "rel": "CNPJ"}}
        if consent.debtor is not None:
            data["debtorAccount"] = consent.debtor
        if read and consent.rejection is not None:
            data["rejectionReason"] = {"code": consent.rejection.code, "detail": consent.rejection.detail}
        return data

    def consent_body(consent: PaymentConsent, read: bool) -> dict:
        return {"data": consent_data(consent, read), "links": {"self": link(f"{PAYMENTS}/consents/{consent.consent_id}")},
                "meta": {"requestDateTime": fmt(clock())}}

    # The items of GET /consents/{consentId}/pix/payments: the eleven fields the schema requires,
    # nothing more. It declares no rejectionReason nor cancellation (docs/spec-findings.md); a
    # rejected payment's reason sent there was the only result of a 1,000-customer walk to disagree
    # with its label (decision 72).
    LISTED = ("paymentId", "endToEndId", "consentId", "creationDateTime", "statusUpdateDateTime", "status",
              "localInstrument", "payment", "creditorAccount", "cnpjInitiator", "debtorAccount")

    def payment_data(payment: Payment, full: bool) -> dict:
        asked = payment.request
        data = {
            "paymentId": payment.payment_id,
            "endToEndId": payment.end_to_end_id,
            "consentId": payment.consent_id,
            "creationDateTime": fmt(payment.created),
            "statusUpdateDateTime": fmt(payment.status_updated),
            "status": payment.status,
        }
        if not full:
            return data
        data |= {"localInstrument": asked["localInstrument"], "cnpjInitiator": asked["cnpjInitiator"],
                 "payment": asked["payment"], "creditorAccount": asked["creditorAccount"],
                 "debtorAccount": payment.debtor}
        for name in ("proxy", "remittanceInformation", "transactionIdentification", "authorisationFlow"):
            if name in asked:
                data[name] = asked[name]
        if payment.rejection is not None:
            data["rejectionReason"] = {"code": payment.rejection.code, "detail": payment.rejection.detail}
        if payment.cancellation is not None:
            data["cancellation"] = {**payment.cancellation, "cancelledAt": fmt(payment.cancellation["cancelledAt"])}
        return data

    def payment_body(payment: Payment) -> dict:
        return {"data": payment_data(payment, full=True), "links": {"self": link(f"{PAYMENTS}/pix/payments/{payment.payment_id}")},
                "meta": {"requestDateTime": fmt(clock())}}

    # --- consents -------------------------------------------------------------------------

    @app.post(PAYMENTS + "/consents")
    async def post_consent(request: Request):
        ctx.interaction_id(request)
        ctx.require_bearer(request)
        caller = ctx.fapi_caller(request, "payments")
        body = await message(request, caller)
        key, client, now = idempotency_key(request), client_of(request, caller), clock()
        data = body.get("data")
        try:
            earlier = store.remembered("POST /consents", client, key, data, now)
            if earlier is not None:
                return signed(request, consent_body(store.consent(earlier.resource, now), read=False), 201)
            consent = store.create_consent(data, now, caller.client_id if caller else None)
        except Refusal as refusal:
            return refused(request, refusal)
        store.remember("POST /consents", client, key, data, 201, now, resource=consent.consent_id)
        return signed(request, consent_body(consent, read=False), 201)

    @app.get(PAYMENTS + "/consents/{consent_id}")
    def get_consent(consent_id: str, request: Request):
        ctx.interaction_id(request)
        ctx.require_bearer(request)
        caller = ctx.fapi_caller(request, "payments")
        consent = find_consent(consent_id)
        owned(consent.client_id, caller)
        return signed(request, consent_body(consent, read=True), 200)

    @app.get(PAYMENTS + "/consents/{consent_id}/pix/payments")
    def consent_payments(consent_id: str, request: Request):
        ctx.interaction_id(request)
        ctx.require_bearer(request)
        caller = ctx.fapi_caller(request, "payments")
        consent = find_consent(consent_id)
        owned(consent.client_id, caller)
        bounds = []
        for name in ("startDate", "endDate"):
            raw = request.query_params.get(name)
            try:
                bounds.append(date.fromisoformat(raw) if raw else None)
            except ValueError:
                raise ctx.error(400, "PARAMETRO_INVALIDO", "Parâmetro inválido", f"{name} fora do formato.") from None
        start, end = bounds
        rows = [{k: v for k, v in payment_data(p, full=True).items() if k in LISTED}
                for p in store.of_consent(consent_id, clock())
                if (start is None or p.created.date() >= start) and (end is None or p.created.date() <= end)]
        return signed(request, {"data": rows, "links": {"self": link(f"{PAYMENTS}/consents/{consent_id}/pix/payments")},
                                "meta": {"requestDateTime": fmt(clock())}}, 200)

    @app.patch(PAYMENTS + "/consents/{consent_id}/pix/payments")
    async def cancel_consent_payments(consent_id: str, request: Request):
        ctx.interaction_id(request)
        ctx.require_bearer(request)
        caller = ctx.fapi_caller(request, "payments")
        body = await message(request, caller)
        key, client, now = idempotency_key(request), client_of(request, caller), clock()
        consent = find_consent(consent_id)
        owned(consent.client_id, caller)
        data = body.get("data")
        endpoint = f"PATCH /consents/{consent_id}/pix/payments"
        try:
            earlier = store.remembered(endpoint, client, key, data, now)
            if earlier is not None:
                if earlier.refusal is not None:
                    return refused(request, earlier.refusal)
                return Response(status_code=202, headers=ctx.headers(request))
            cpf = cancelled_by(data)
            cancelled = 0
            for payment in store.of_consent(consent_id, now):
                try:
                    store.cancel(payment, cpf, now)
                    cancelled += 1
                except Refusal:
                    pass
            if not cancelled:
                raise Refusal("PAGAMENTO_NAO_PERMITE_CANCELAMENTO", "Pagamento não permite cancelamento",
                              "Nenhum pagamento do consentimento pode ser cancelado.")
        except Refusal as refusal:
            if refusal.code != "ERRO_IDEMPOTENCIA":
                store.remember(endpoint, client, key, data, 422, now, refusal=refusal)
            return refused(request, refusal)
        store.remember(endpoint, client, key, data, 202, now)
        return Response(status_code=202, headers=ctx.headers(request))

    # --- payments -------------------------------------------------------------------------

    @app.post(PAYMENTS + "/pix/payments")
    async def post_payment(request: Request):
        ctx.interaction_id(request)
        token = ctx.require_bearer(request)
        caller = ctx.fapi_caller(request, "payments")
        consent_id = caller.consent_id if caller is not None else token
        consent = store.consent(consent_id, clock()) if consent_id else None
        if consent is None or (caller is not None and consent.client_id != caller.client_id):
            raise ctx.error(401, "NAO_AUTORIZADO", "Consentimento inválido",
                            "O token não corresponde a um consentimento de pagamento do cliente.")
        body = await message(request, caller)
        key, client, now = idempotency_key(request), client_of(request, caller), clock()
        data = body.get("data")
        if "payment-consent-unbound" in ctx.defects:
            # The message's consentId, not the token's, names the consent paid.
            named = data[0].get("consentId") if isinstance(data, list) and data and isinstance(data[0], dict) else None
            other = store.consent(named, now) if isinstance(named, str) else None
            consent = other or consent
        try:
            earlier = store.remembered("POST /pix/payments", client, key, data, now)
            if earlier is not None:
                if earlier.refusal is not None:
                    return refused(request, earlier.refusal)
                payment = store.payment(earlier.resource, now)
            else:
                payment = store.initiate(consent, data, now, ctx.origin(request))
        except Refusal as refusal:
            if refusal.code not in ("ERRO_IDEMPOTENCIA", "CONSENTIMENTO_PENDENTE_AUTORIZACAO"):
                store.remember("POST /pix/payments", client, key, data, 422, now, refusal=refusal)
            return refused(request, refusal)
        if earlier is None:
            store.remember("POST /pix/payments", client, key, data, 201, now, resource=payment.payment_id)
        return signed(request, {"data": [payment_data(payment, full=True)],
                                "links": {"self": link(f"{PAYMENTS}/pix/payments")},
                                "meta": {"requestDateTime": fmt(clock())}}, 201)

    @app.get(PAYMENTS + "/pix/payments/{payment_id}")
    def get_payment(payment_id: str, request: Request):
        ctx.interaction_id(request)
        ctx.require_bearer(request)
        caller = ctx.fapi_caller(request, "payments")
        payment = find_payment(payment_id)
        owned(store.consents[payment.consent_id].client_id, caller)
        return signed(request, payment_body(payment), 200)

    @app.patch(PAYMENTS + "/pix/payments/{payment_id}")
    async def cancel_payment(payment_id: str, request: Request):
        ctx.interaction_id(request)
        ctx.require_bearer(request)
        caller = ctx.fapi_caller(request, "payments")
        body = await message(request, caller)
        key, client, now = idempotency_key(request), client_of(request, caller), clock()
        payment = find_payment(payment_id)
        owned(store.consents[payment.consent_id].client_id, caller)
        data = body.get("data")
        endpoint = f"PATCH /pix/payments/{payment_id}"
        try:
            earlier = store.remembered(endpoint, client, key, data, now)
            if earlier is not None:
                if earlier.refusal is not None:
                    return refused(request, earlier.refusal)
            else:
                store.cancel(payment, cancelled_by(data), now)
        except Refusal as refusal:
            if refusal.code != "ERRO_IDEMPOTENCIA":
                store.remember(endpoint, client, key, data, 422, now, refusal=refusal)
            return refused(request, refusal)
        if earlier is None:
            store.remember(endpoint, client, key, data, 200, now, resource=payment.payment_id)
        return signed(request, payment_body(payment), 200)


def cancelled_by(data) -> str:
    """The CPF of who asked for the cancellation (PatchPixPayment); status must be CANC."""
    from .payments import CPF_RE, _get, invalid
    if not isinstance(data, dict):
        raise Refusal("PARAMETRO_NAO_INFORMADO", "Parâmetro não informado", "data é obrigatório.")
    if _get(data, "status") != "CANC":
        raise invalid("status")
    cpf = _get(data, "cancellation.cancelledBy.document.identification")
    if not isinstance(cpf, str) or not CPF_RE.match(cpf):
        raise invalid("cancellation.cancelledBy.document.identification")
    return cpf
