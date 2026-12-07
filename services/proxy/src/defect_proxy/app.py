"""The proxy: forwards every request to the transmitter, may inject one catalogued defect into
the response, labels each Open Finance exchange (docs/defects.md) and reports it as the server
(docs/telemetry.md).

Own endpoints, under /_proxy: healthz, run (settings and counters), flush (write the
buffered labels and reports now) and scenario (POST starts the revocation scenario's mode,
DELETE ends it: decision 73). Everything else, /mock/* included, goes to the transmitter.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import dataclasses
import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any

import httpx2
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .caller import is_jwt, origin as origin_of
from .catalogue import Context, Exchange, route_of
from .jws import Signer, decode, is_signed, strip
from .labels import LabelSink
from .limits import JSON_ERROR, LimitDefects
from .payment_defects import SETTLEMENT, Memory, settlement_follow_up
from .revocation_lag import LagDefect, RevocationLag, Settings as LagSettings, parse as parse_lag
from .selection import choose, request_key
from .status_reports import PATH as STATUS_PATH, ROUTE as STATUS_ROUTE, choose as choose_status, payments_of, reported
from .telemetry import Parties, TelemetryMiddleware

HOP_BY_HOP = {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade", "proxy-authorization",
              "proxy-authenticate", "host", "content-length", "content-encoding", "accept-encoding"}


def new_run_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]


PAYMENT_ID = re.compile(r'"paymentId":\s*"([^"]+)"')


def payment_ids(document: Any) -> set[str]:
    """Every paymentId in a message or body (as served or as the transmitter answered)."""
    return set(PAYMENT_ID.findall(json.dumps(document))) if document is not None else set()


def create_app(upstream: str | httpx2.AsyncBaseTransport, seed: int, rates: dict[str, float], sink: LabelSink,
               flush_seconds: float = 5.0, parties: Parties = Parties(),
               clock=lambda: datetime.now(timezone.utc), signer: Signer | None = None,
               revocation: LagSettings = LagSettings(), monotonic=None) -> Starlette:
    """`signer`: the transmitter's signing key of the Payments API (jws.py); without it the
    classes that change a signed message do not apply. `revocation`: the timed class
    revocation-lag (revocation_lag.py, off by default; the scenario's mode sets it); `monotonic`
    its clock (tests)."""
    lag = RevocationLag(revocation) if monotonic is None else RevocationLag(revocation, monotonic)
    # The revocation scenario's mode (POST /_proxy/scenario): every drawn class off, the timed
    # class as asked, the labels and reports in a run of their own; the run it interrupts and
    # the lag before it, put back by DELETE. No restart: the walk's run stays the proxy's.
    off = {k: 0.0 for k in rates}
    scenario: dict[str, Any] = {}
    # The server's PCM reports: same store and run as the labels; and the holder's payment status
    # reports (status_reports.py), written on POST /_proxy/flush.
    reports = LabelSink(sink.store, sink.run_id, sink.max_buffer, kind="pcm/server")
    status_reports = LabelSink(sink.store, sink.run_id, sink.max_buffer, kind="pcm/payment-status")
    reported_payments: dict[str, int] = {}  # paymentId -> its order in the run (drawn)
    # paymentId -> (its class or None, how many of its events were sent): later events of a
    # payment already drawn are sent at the next flush (a SCHD's cancellation).
    drawn_payments: dict[str, tuple[Any, int]] = {}
    # The paymentIds of the transmitter's answers and of those served to the client: a payment the
    # client was never served (a contract defect took its id out of the 201) gets no reporting
    # class, as the receiver could not tell its reports are missing (decision 66).
    upstream_payment_ids: set[str] = set()
    served_payment_ids: set[str] = set()
    # The payments the proxy made up (a payment class's 201: the transmitter knows nothing of them),
    # as the events a holder that accepted them would record: reported like the others, so a
    # business defect is not a reporting one too (as a changed message is signed again).
    synthetic_events: list[dict] = []

    def paid_ids(message) -> list[dict]:
        data = (message or {}).get("data") if isinstance(message, dict) else None
        return [d for d in data if isinstance(d, dict) and d.get("paymentId")] if isinstance(data, list) else []

    if isinstance(upstream, str):
        client = httpx2.AsyncClient(base_url=upstream, timeout=10.0)
    else:  # tests: the transmitter in process
        client = httpx2.AsyncClient(transport=upstream, base_url="http://transmitter", timeout=10.0)
    counters = {"exchanges": 0, "defects": 0, "status_payments": 0}
    limit_defects = LimitDefects(seed, rates)
    seeded: dict[str, str] = {}
    # The last token that got a 2XX for each consent (through the gateway: JWTs), and how many
    # times each request key came in this run.
    tokens: dict[str, str] = {}
    occurrences: collections.Counter[str] = collections.Counter()
    # What the payment classes need of the run (payment_defects.py).
    memory = Memory(signer=signer)

    async def substitute_consent(token: str) -> str | None:
        """The AUTHORISED seeded consent of the customer whose consent is `token`."""
        if not seeded:
            listing = (await client.get("/mock/seed")).json()
            for customer in listing["customers"]:
                authorised = next((c for c in customer["consents"] if c.endswith("-authorised")), None)
                for consent in customer["consents"]:
                    if authorised and consent != authorised:
                        seeded[consent] = authorised
        return seeded.get(token)

    async def extensions(consent_id: str) -> list[dict]:
        """The consent's renewal history at the transmitter, newest first (one page is enough)."""
        response = await client.get(f"/open-banking/consents/v3/consents/{consent_id}/extensions",
                                    params={"page-size": "1000"},
                                    headers={"authorization": "Bearer proxy", "x-fapi-interaction-id": str(uuid.uuid4())})
        body = parse(response)
        data = body.get("data") if response.status_code == 200 and isinstance(body, dict) else None
        return data if isinstance(data, list) else []

    async def substitute_token(ex: Exchange) -> str | None:
        """A bearer for the customer's authorised consent: on the stand-in path the consent
        itself; through the gateway the last token the proxy saw served for it (the walk uses
        the authorised consent first, within the token's lifetime)."""
        consent = await substitute_consent(ex.consent) if ex.consent else None
        if consent is None:
            return None
        return tokens.get(consent) if is_jwt(ex.token) else consent

    async def consent(consent_id: str) -> dict | None:
        """The consent's read at the transmitter (the stand-in path takes any bearer)."""
        response = await client.get(f"/open-banking/consents/v3/consents/{consent_id}",
                                    headers={"authorization": "Bearer proxy", "x-fapi-interaction-id": str(uuid.uuid4())})
        body = parse(response)
        data = body.get("data") if response.status_code == 200 and isinstance(body, dict) else None
        return data if isinstance(data, dict) else None

    context = Context(substitute_token=substitute_token, extensions=extensions, consent=consent)
    # The server's organisation in the PCM reports: the transmitter's (GET /mock/seed), learnt
    # at the first exchange and learnt again from every listing read through the proxy, the one
    # the validator reads at the start of its walk. The transmitter can change organisation
    # under a running proxy (make auth-deploy gives it the PKI's signing key).
    current: dict = {}

    def learn_from(listing: Any) -> None:
        organisation = listing.get("organisationId") if isinstance(listing, dict) else None
        current["parties"] = dataclasses.replace(parties, server_org_id=organisation) if organisation else parties

    async def learn_parties() -> None:
        if "parties" in current:
            return
        try:
            learn_from((await client.get("/mock/seed")).json())
        except (httpx2.HTTPError, ValueError):
            learn_from(None)

    async def forward(request: Request, body: bytes, authorization: str | None = None) -> httpx2.Response:
        headers = [(k, v) for k, v in request.headers.items() if k.lower() not in HOP_BY_HOP]
        # The caller's Host, so the transmitter's links (self, next, ...) point back at the proxy.
        headers.append(("host", request.headers.get("host", "")))
        if authorization is not None:
            headers = [(k, v) for k, v in headers if k.lower() != "authorization"] + [("authorization", authorization)]
        return await client.request(request.method, request.url.path, params=list(request.query_params.multi_items()),
                                    headers=headers, content=body or None)

    def response_headers(upstream_response: httpx2.Response) -> dict[str, str]:
        return {k.lower(): v for k, v in upstream_response.headers.items() if k.lower() not in HOP_BY_HOP}

    def parse(upstream_response: httpx2.Response) -> Any:
        if "json" not in upstream_response.headers.get("content-type", "") or not upstream_response.content:
            return None
        try:
            return upstream_response.json()
        except ValueError:
            return None

    def request_json(body: bytes) -> Any:
        try:
            return json.loads(body) if body else None
        except ValueError:
            return None

    def gateway_timeout(request: Request, route: str | None) -> Response:
        """The transmitter did not answer in time: 504, as the manual asks of a gateway, in the
        specs' error envelope (GatewayTimeout), labelled with no defect: the proxy did not
        choose it."""
        now = datetime.now(timezone.utc)
        interaction = request.headers.get("x-fapi-interaction-id")
        meta = {"requestDateTime": now.strftime("%Y-%m-%dT%H:%M:%SZ")}
        if route and route.startswith("accounts."):
            meta = {"totalRecords": 1, "totalPages": 1, **meta}
        title = "A requisição não foi atendida dentro do tempo limite estabelecido"
        body = {"errors": [{"code": "GATEWAY_TIMEOUT", "title": "Gateway Timeout", "detail": title + "."}], "meta": meta}
        headers = {"content-type": JSON_ERROR} | ({"x-fapi-interaction-id": interaction} if interaction else {})
        if request.url.path.startswith("/open-banking/"):
            counters["exchanges"] += 1
            if sink.add({"run_id": sink.run_id, "ts": now.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                         "interaction_id": interaction, "method": request.method, "path": request.url.path,
                         "route": route, "query": request.url.query or None, "consent": None,
                         "origin": origin_of(request.headers), "upstream_status": None, "status": 504, "seed": seed,
                         "defect_class": None, "defect_layer": None, "defect_variant": None,
                         "defect_target": None, "defect_detail": None,
                         "server_org_id": current.get("parties", parties).server_org_id}):
                asyncio.create_task(sink.aflush())
        return Response(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode(), 504, headers)

    async def proxy(request: Request) -> Response:
        await learn_parties()
        body = await request.body()
        route = route_of(request.method, request.url.path)
        try:
            upstream_response = await forward(request, body)
        except httpx2.TimeoutException:
            return gateway_timeout(request, route)
        if request.method == "GET" and request.url.path == "/mock/seed" and upstream_response.status_code == 200:
            learn_from(parse(upstream_response))
        if not request.url.path.startswith("/open-banking/"):
            return Response(upstream_response.content, upstream_response.status_code, response_headers(upstream_response))

        async def replaced(token: str) -> tuple[int, dict[str, str], Any]:
            again = await forward(request, body, authorization=f"Bearer {token}")
            return again.status_code, response_headers(again), parse(again)

        ex = Exchange(
            method=request.method, path=request.url.path, route=route,
            query=list(request.query_params.multi_items()),
            request_headers={k.lower(): v for k, v in request.headers.items()},
            status=upstream_response.status_code, headers=response_headers(upstream_response),
            body=parse(upstream_response), upstream_status=upstream_response.status_code, replaced=replaced,
            request_body=request_json(body),
            message=decode(upstream_response.content) if is_signed(upstream_response.headers.get("content-type")) else None,
            request_message=(strip(decode(body) or {}) or None) if is_signed(request.headers.get("content-type")) else None,
            memory=memory,
        )
        if route and route.startswith("payments"):
            upstream_payment_ids.update(payment_ids(ex.message if ex.message is not None else ex.body))
        origin = origin_of(request.headers)
        if is_jwt(ex.token) and ex.consent and 200 <= ex.upstream_status < 300:
            tokens[ex.consent] = ex.token
        key = request_key(seed, ex)
        occurrences[key] += 1
        injection, defect = None, None
        upstream_paid = {d["paymentId"] for d in paid_ids(ex.message)} if ex.route == "payments.create" else set()
        lag.revoked(route, request.url.path, ex.upstream_status)
        # A revoked consent still served (revocation-lag, timed: no draw).
        stale = lag.stale(ex.consent, route, request.method, request.url.path, ex.query, ex.upstream_status,
                          request.headers.get("x-fapi-interaction-id"))
        active = off if scenario else rates
        refused = None if stale or scenario else limit_defects.apply(ex, origin, clock())
        # A hidden settlement's account (settlement-not-reflected) is changed without a draw.
        follow_up = None if refused or stale or scenario else settlement_follow_up(ex)
        chosen = None if refused or follow_up or stale else choose(seed, active, ex, occurrences[key])
        if stale is not None:
            defect, (injection, ex.status, ex.headers, stale_content) = LagDefect(), stale
            ex.raw = stale_content
        if refused is not None:
            defect, injection = refused
        if follow_up is not None:
            defect, injection = SETTLEMENT, follow_up
        if chosen is not None:
            defect, rng = chosen
            injection = await defect.inject(ex, rng, context)
            if injection is None:
                defect = None

        counters["exchanges"] += 1
        counters["defects"] += defect is not None
        record = {
            "run_id": sink.run_id,
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "interaction_id": request.headers.get("x-fapi-interaction-id"),
            "method": request.method, "path": request.url.path, "route": route,
            "query": request.url.query or None, "consent": ex.consent, "origin": origin,
            "upstream_status": ex.upstream_status, "status": ex.status, "seed": seed,
            "defect_class": defect.id if defect else None, "defect_layer": defect.layer if defect else None,
            "defect_variant": injection.variant if injection else None,
            "defect_target": injection.target if injection else None,
            "defect_detail": injection.detail if injection else None,
            # The institution (decision 66): the transmitter's organisation, from its seed.
            "server_org_id": current.get("parties", parties).server_org_id,
        }
        if sink.add(record):
            asyncio.create_task(sink.aflush())
        if ex.route == "payments.create" and ex.status == 201:
            for item in paid_ids(ex.message):
                if item["paymentId"] in upstream_paid:
                    continue
                consent = memory.consents.get(item.get("consentId")) or {}
                scheduled = bool(((consent.get("payment") or {}).get("schedule")))
                synthetic_events.append({
                    "paymentId": item["paymentId"], "consentId": item.get("consentId"),
                    "clientOrgId": origin or current.get("parties", parties).client_org_id,
                    "paymentStatus": "SCHD" if scheduled else "ACSC",
                    "paymentType": "SCHEDULED" if scheduled else "IMMEDIATE",
                    "eventDateTime": clock().astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
        memory.observe(ex, request_key(seed, ex, occurrences[key]), active.get(SETTLEMENT.id, 0.0))
        if route and route.startswith("payments"):
            served_payment_ids.update(payment_ids(ex.message if ex.message is not None else ex.body))

        if defect is None and ex.status == upstream_response.status_code:
            content = upstream_response.content
        elif ex.raw is not None:
            content = ex.raw
        elif ex.message is not None:  # a signed message changed: signed again (payment_defects.py)
            content = signer.sign(ex.message).encode()
        else:
            content = b"" if ex.body is None else json.dumps(ex.body, ensure_ascii=False, separators=(",", ":")).encode()
        lag.remember(ex.consent, route, request.method, request.url.path, ex.query, ex.status, ex.headers, content)
        return Response(content, ex.status, ex.headers)

    async def healthz(request: Request) -> Response:
        return JSONResponse({"status": "ok"})

    async def run(request: Request) -> Response:
        return JSONResponse({"run_id": sink.run_id, "seed": seed, "rates": rates, "labels_prefix": sink.prefix,
                             "revocation_lag": dataclasses.asdict(lag.settings) if lag.settings.active else None,
                             "scenario": {"run_id": sink.run_id, "of_run": scenario["run_id"]} if scenario else None,
                             "labels_written": sink.written, "reports_prefix": reports.prefix,
                             "reports_written": reports.written, **counters})

    def send(payment, out, now) -> None:
        for report, sent in zip(out.reports, out.sent_at):
            status_reports.add({"run_id": sink.run_id,
                                "sent_at": sent.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                                "report": report})

    async def report_statuses(final: bool = True) -> None:
        """The payment status reports (status_reports.py). A payment is drawn once, when it can no
        longer change class: at its final status, or at a final flush (the walk's last) for one
        still pending, which a flush that is not final holds back. Its label is written then.
        Events of a payment already drawn are sent at the next flush: left out if it was drawn
        `status-report-missing`, with the other type if `payment-type-mismatch`, as they are
        otherwise (decision 63)."""
        # The transmitter's organisation first: the labels name the institution (decision 66),
        # also when the flush comes before any exchange.
        await learn_parties()
        try:
            response = await client.get("/mock/payment-status-events")
        except httpx2.TransportError:  # the transmitter is down or slow: the next flush reports them
            return
        if response.status_code != 200:
            return
        now = clock()
        # By time only (a stable sort): events of the same instant keep the order the transmitter
        # recorded them in, so a payment's ordinal, and its draw, do not hang on its random id.
        events = sorted(response.json().get("events", []) + synthetic_events, key=lambda e: e["eventDateTime"])
        for payment in payments_of(events):
            if payment.payment_id in drawn_payments:
                defect, sent = drawn_payments[payment.payment_id]
                later = payment.events[sent:]
                if later:
                    drawn_payments[payment.payment_id] = (defect, len(payment.events))
                    if not (defect and defect.id == "status-report-missing"):
                        out = reported(type(payment)(payment.payment_id, later), now, None, None)
                        if defect and defect.id == "payment-type-mismatch":
                            other = "IMMEDIATE" if payment.scheduled else "SCHEDULED"
                            for report in out.reports:
                                report["paymentType"] = other
                        send(payment, out, now)
                continue
            if payment.final is None and not final:
                continue  # pending: drawn once it is final, or at the walk's last flush
            ordinal = reported_payments[payment.payment_id] = len(reported_payments) + 1
            hidden = payment.payment_id in upstream_payment_ids and payment.payment_id not in served_payment_ids
            chosen = None if hidden else choose_status(seed, rates, payment, ordinal)
            defect, rng = chosen if chosen else (None, None)
            drawn_payments[payment.payment_id] = (defect, len(payment.events))
            out = reported(payment, now, defect, rng)
            send(payment, out, now)
            counters["status_payments"] += 1
            counters["defects"] += defect is not None
            first = payment.events[0]
            sink.add({
                "run_id": sink.run_id, "ts": now.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                "interaction_id": f"{STATUS_ROUTE}:{payment.payment_id}", "method": "POST", "path": STATUS_PATH,
                "route": STATUS_ROUTE, "query": None, "consent": first["consentId"], "origin": first["clientOrgId"],
                "upstream_status": None, "status": None, "seed": seed,
                "defect_class": defect.id if defect else None, "defect_layer": defect.layer if defect else None,
                "defect_variant": out.variant, "defect_target": out.target, "defect_detail": out.detail,
                "server_org_id": current.get("parties", parties).server_org_id,
            })

    async def flush(request: Request) -> Response:
        # ?final=false: a flush during the walk, which holds back the payments still pending.
        # ?statuses=false: the labels and the PCM reports only, not the payment status reports
        # (a smoke's flush: the transmitter may still hold a past walk's payments, which would
        # land in this run; decision 66).
        if request.query_params.get("statuses", "true").lower() != "false":
            await report_statuses(final=request.query_params.get("final", "true").lower() != "false")
        await sink.aflush()
        await reports.aflush()
        await status_reports.aflush()
        return JSONResponse({"run_id": sink.run_id, "labels_written": sink.written, "labels_prefix": sink.prefix,
                             "reports_written": reports.written, "reports_prefix": reports.prefix,
                             "status_reports_written": status_reports.written, "status_reports_prefix": status_reports.prefix})

    async def scenario_mode(request: Request) -> Response:
        """POST {"revocation_lag": seconds or JSON or null}: the scenario's mode, its labels and
        reports in the run `<run>-revocation`; DELETE: back to the run and the settings before."""
        if request.method == "POST":
            if scenario:
                return JSONResponse({"error": "a scenario is running"}, status_code=409)
            payload = (await request.json()) if await request.body() else {}
            raw = payload.get("revocation_lag") if isinstance(payload, dict) else None
            try:
                settings = parse_lag(raw if isinstance(raw, str) else json.dumps(raw) if raw is not None else None)
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
            await sink.aflush()
            await reports.aflush()
            scenario.update(run_id=sink.run_id, lag=lag.settings)
            sink.run_id = reports.run_id = f"{scenario['run_id']}-revocation"
            lag.settings = settings
        elif scenario:
            await sink.aflush()
            await reports.aflush()
            sink.run_id = reports.run_id = scenario["run_id"]
            lag.settings = scenario["lag"]
            scenario.clear()
        return await run(request)

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette):
        async def periodic() -> None:
            while True:
                await asyncio.sleep(flush_seconds)
                for each in (sink, reports):
                    with contextlib.suppress(Exception):
                        await each.aflush()

        task = asyncio.create_task(periodic())
        try:
            yield
        finally:
            task.cancel()
            try:
                await sink.aflush()
            finally:
                await reports.aflush()
                await status_reports.aflush()
            await client.aclose()

    methods = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]
    return Starlette(routes=[
        Route("/_proxy/healthz", healthz),
        Route("/_proxy/run", run),
        Route("/_proxy/flush", flush, methods=["POST"]),
        Route("/_proxy/scenario", scenario_mode, methods=["POST", "DELETE"]),
        Route("/{path:path}", proxy, methods=methods),
    ], lifespan=lifespan, middleware=[Middleware(TelemetryMiddleware, sink=reports, parties=parties, current=current)])
