"""The holder's payment status reports and their eight reporting classes (status_reports.py):
valid PaymentStatusRequests of the pinned PCM spec when clean; each class breaks one of the
portal's checks and keeps the others; one draw per payment; each payment reported and labelled
once, on POST /_proxy/flush."""

from __future__ import annotations

import json
import random
from datetime import datetime, timedelta, timezone

import httpx2
import pytest
import yaml
from openapi_schema_validator import OAS30Validator
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from defect_proxy.app import create_app
from defect_proxy.labels import LabelSink, MemoryStore
from defect_proxy.selection import parse_rates
from defect_proxy.status_reports import (BRASILIA, CANCEL_REASONS, REJECT_REASONS, STATUS_CATALOGUE, Payment,
                                         choose, parse_time, payments_of, reported)

from .conftest import SPECS

NOW = datetime(2026, 11, 16, 12, 0, 0, tzinfo=timezone.utc)
ORG = "d78fc4e5-37ca-4da3-adf2-9b082bf92280"
BY_ID = {d.id: d for d in STATUS_CATALOGUE}


def event(payment: str, status: str, kind: str = "IMMEDIATE", reason: str | None = None, at: datetime = NOW) -> dict:
    e = {"paymentId": payment, "consentId": f"urn:transmitter:pay-{payment}", "clientOrgId": ORG,
         "paymentStatus": status, "paymentType": kind, "eventDateTime": at.strftime("%Y-%m-%dT%H:%M:%SZ")}
    if reason:
        e["statusReasonCode"] = reason
    return e


# The walk's kinds of payment: settled, rejected, scheduled and cancelled, scheduled.
EVENTS = [event("PAY-1", "ACSC"), event("PAY-2", "RJCT", reason="SALDO_INSUFICIENTE"),
          event("PAY-3", "SCHD", "SCHEDULED"), event("PAY-3", "CANC", "SCHEDULED", "CANCELADO_AGENDAMENTO", NOW + timedelta(minutes=1)),
          event("PAY-4", "SCHD", "SCHEDULED")]


@pytest.fixture(scope="module")
def schema():
    spec = yaml.safe_load((SPECS / "pcm.yml").read_text(encoding="utf-8-sig"))
    schemas = spec["components"]["schemas"]
    return OAS30Validator({**schemas["PaymentStatusRequest"], "components": {"schemas": schemas}})


def test_clean_reports_are_payment_status_requests(schema):
    for payment in payments_of(EVENTS):
        out = reported(payment, NOW, None, None)
        assert [r["paymentStatus"] for r in out.reports] == payment.statuses
        for report in out.reports:
            schema.validate(report)
        assert all(sent >= parse_time(r["eventDateTime"]) for r, sent in zip(out.reports, out.sent_at))


def test_each_class_applies_where_its_check_can_fail():
    payments = {p.payment_id: p for p in payments_of(EVENTS)}
    applies = {d.id: sorted(pid for pid, p in payments.items() if d.applies(p)) for d in STATUS_CATALOGUE}
    assert applies["reason-missing"] == applies["invalid-reason-code"] == ["PAY-2", "PAY-3"]
    assert applies["schd-missing"] == ["PAY-4"]  # PAY-3 was cancelled
    assert applies["final-status-mismatch"] == ["PAY-1", "PAY-2", "PAY-3"]
    # PAY-4, scheduled and left SCHD, has no other report: leaving it out is schd-missing's.
    assert applies["status-report-missing"] == ["PAY-1", "PAY-2", "PAY-3"]


def broken(defect_id: str, payment_id: str, seed: int = 1):
    payment = next(p for p in payments_of(EVENTS) if p.payment_id == payment_id)
    return payment, reported(payment, NOW, BY_ID[defect_id], random.Random(seed))


def deadline_of(report: dict) -> datetime:
    day = parse_time(report["eventDateTime"]).astimezone(BRASILIA).date() + timedelta(days=1)
    return datetime(day.year, day.month, day.day, 8, tzinfo=BRASILIA)


def test_each_class_breaks_its_check_and_keeps_the_others(schema):
    _, out = broken("status-report-missing", "PAY-1")
    assert out.reports == []
    payment, out = broken("payment-type-mismatch", "PAY-3")
    assert {r["paymentType"] for r in out.reports} == {"IMMEDIATE"}
    _, out = broken("final-status-mismatch", "PAY-1")
    assert out.reports[-1]["paymentStatus"] == "RJCT" and out.reports[-1]["statusReasonCode"] in REJECT_REASONS
    _, out = broken("final-status-mismatch", "PAY-2")
    assert out.reports[-1]["paymentStatus"] == "ACSC" and "statusReasonCode" not in out.reports[-1]
    for seed in range(6):
        _, out = broken("reason-missing", "PAY-2", seed)
        assert not out.reports[0].get("statusReasonCode") and out.variant in ("absent", "empty")
        _, out = broken("invalid-reason-code", "PAY-3", seed)
        cancel = next(r for r in out.reports if r["paymentStatus"] == "CANC")
        assert cancel["statusReasonCode"] not in CANCEL_REASONS
    _, out = broken("schd-missing", "PAY-4")
    assert out.reports == []
    for seed in range(6):
        _, out = broken("status-report-late", "PAY-3", seed)
        late = [s for r, s in zip(out.reports, out.sent_at) if s > deadline_of(r)]
        assert len(late) == 1
        _, out = broken("status-report-discarded", "PAY-1", seed)
        report, sent = out.reports[0], out.sent_at[0]
        when = parse_time(report["eventDateTime"])
        assert ("_storageId" in report or sent - when > timedelta(days=7) or when - sent > timedelta(minutes=5))
    # What the classes leave of a report is still a PaymentStatusRequest, but for an unknown
    # property (the PCM discards it) and an empty reason (a quality check, not the schema's).
    for defect in ("payment-type-mismatch", "final-status-mismatch", "schd-missing", "status-report-late"):
        for r in broken(defect, "PAY-3" if defect != "schd-missing" else "PAY-4")[1].reports:
            schema.validate(r)


def test_one_draw_per_payment_keyed_on_its_order():
    rates = {d.id: 1 / len(STATUS_CATALOGUE) for d in STATUS_CATALOGUE}
    payments = payments_of(EVENTS)
    first = [choose(42, rates, p, n) for n, p in enumerate(payments, 1)]
    renamed = [Payment(f"OTHER-{n}", p.events) for n, p in enumerate(payments, 1)]
    again = [choose(42, rates, p, n) for n, p in enumerate(renamed, 1)]
    assert [c[0].id if c else None for c in first] == [c[0].id if c else None for c in again]
    for chosen, payment in zip(first, payments):
        assert chosen is None or chosen[0].applies(payment)
    assert all(choose(42, {d.id: 0.0 for d in STATUS_CATALOGUE}, p, 1) is None for p in payments)


def fake_transmitter(events: list[dict]):
    async def listing(request):
        return JSONResponse({"organisationId": "org-transmitter", "events": list(events)})
    return Starlette(routes=[Route("/mock/payment-status-events", listing)])


def test_the_flush_reports_and_labels_each_payment_once():
    events = list(EVENTS[:3])
    store = MemoryStore()
    rates = parse_rates(json.dumps({**{d.id: 0.0 for d in STATUS_CATALOGUE}, "status-report-missing": 1.0}))
    app = create_app(httpx2.ASGITransport(app=fake_transmitter(events)), seed=42, rates=rates,
                     sink=LabelSink(store, run_id="r"), flush_seconds=3600, clock=lambda: NOW)
    with TestClient(app) as client:
        assert client.post("/_proxy/flush").status_code == 200
        events.extend(EVENTS[3:])  # PAY-3's cancellation and PAY-4 come later
        flushed = client.post("/_proxy/flush").json()
    labels = [r for r in store.records("labels/") if r["route"] == "payment-status"]
    assert [r["interaction_id"] for r in labels] == ["payment-status:PAY-1", "payment-status:PAY-2",
                                                     "payment-status:PAY-3", "payment-status:PAY-4"]
    assert [r["defect_class"] for r in labels] == ["status-report-missing"] * 2 + [None, None]
    assert all(r["defect_layer"] == "reporting" and r["origin"] == ORG for r in labels[:2])
    # The reports of PAY-1 and 2 are missing. PAY-3 (only its SCHD at the first flush) and PAY-4,
    # scheduled and left SCHD, are schd-missing's only. PAY-3, drawn at the first flush, is not
    # drawn nor labelled again; its cancellation, later, is sent at the second.
    lines = store.records("pcm/payment-status/")
    assert [(l["report"]["paymentId"], l["report"]["paymentStatus"]) for l in lines] == [
        ("PAY-3", "SCHD"), ("PAY-3", "CANC"), ("PAY-4", "SCHD")]
    assert flushed["status_reports_written"] == 3


def test_a_clean_flush_writes_every_report():
    store = MemoryStore()
    rates = parse_rates(json.dumps({d.id: 0.0 for d in STATUS_CATALOGUE}))
    app = create_app(httpx2.ASGITransport(app=fake_transmitter(EVENTS)), seed=42, rates=rates,
                     sink=LabelSink(store, run_id="r"), flush_seconds=3600, clock=lambda: NOW)
    with TestClient(app) as client:
        client.post("/_proxy/flush")
    lines = store.records("pcm/payment-status/")
    assert [(l["report"]["paymentId"], l["report"]["paymentStatus"]) for l in lines] == [
        (e["paymentId"], e["paymentStatus"]) for e in EVENTS]
    assert all(l["run_id"] == "r" and l["sent_at"].endswith("Z") for l in lines)
    labels = [r for r in store.records("labels/") if r["route"] == "payment-status"]
    assert len(labels) == 4 and all(r["defect_class"] is None for r in labels)



def _flushes(rates: dict, steps: list[tuple[list[dict], str]]) -> MemoryStore:
    """Flushes over a transmitter whose events grow: (events so far, query of the flush)."""
    events, store = [], MemoryStore()
    app = create_app(httpx2.ASGITransport(app=fake_transmitter(events)), seed=42, rates=rates,
                     sink=LabelSink(store, run_id="r"), flush_seconds=3600, clock=lambda: NOW)
    with TestClient(app) as client:
        for now, query in steps:
            events[:] = now
            assert client.post(f"/_proxy/flush{query}").status_code == 200
    return store


def test_a_flush_during_the_walk_holds_the_pending_payments():
    """?final=false sends the payments already final and holds PAY-3, scheduled: drawn at the
    last flush, once cancelled, so a class that needs its reason can apply."""
    zero = {d.id: 0.0 for d in STATUS_CATALOGUE}
    store = _flushes(parse_rates(json.dumps(zero)), [(EVENTS[:3], "?final=false"), (EVENTS, "")])
    sent = [(l["report"]["paymentId"], l["report"]["paymentStatus"]) for l in store.records("pcm/payment-status/")]
    assert sent == [("PAY-1", "ACSC"), ("PAY-2", "RJCT"), ("PAY-3", "SCHD"), ("PAY-3", "CANC"), ("PAY-4", "SCHD")]
    labels = [r["interaction_id"] for r in store.records("labels/") if r["route"] == "payment-status"]
    assert labels == ["payment-status:PAY-1", "payment-status:PAY-2", "payment-status:PAY-3", "payment-status:PAY-4"]


def test_later_events_keep_the_payments_class():
    """PAY-3 drawn payment-type-mismatch at the first flush: its cancellation, sent later, has the
    other type too."""
    rates = parse_rates(json.dumps({**{d.id: 0.0 for d in STATUS_CATALOGUE}, "payment-type-mismatch": 1.0}))
    store = _flushes(rates, [(EVENTS[:3], ""), (EVENTS, "")])
    pay3 = [l["report"] for l in store.records("pcm/payment-status/") if l["report"]["paymentId"] == "PAY-3"]
    assert [(r["paymentStatus"], r["paymentType"]) for r in pay3] == [("SCHD", "IMMEDIATE"), ("CANC", "IMMEDIATE")]
    labels = [r for r in store.records("labels/") if r["interaction_id"] == "payment-status:PAY-3"]
    assert [r["defect_class"] for r in labels] == ["payment-type-mismatch"]


def test_a_smokes_flush_reports_no_payment_status():
    """?statuses=false (decision 66): a smoke's flush writes the labels, not the transmitter's
    payments, which may be a past walk's; the next flush reports them."""
    store = _flushes(parse_rates(json.dumps({d.id: 0.0 for d in STATUS_CATALOGUE})),
                     [(EVENTS, "?statuses=false")])
    assert store.records("pcm/payment-status/") == []
    assert [r for r in store.records("labels/") if r["route"] == "payment-status"] == []
