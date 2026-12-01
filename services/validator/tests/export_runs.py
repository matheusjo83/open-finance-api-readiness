"""Exports validation runs for the business-rules job's tests (make jobs-test): for each
scenario, the validator walks the proxy over the real transmitter, in process, and the run is
written as it would be in the object store (exchanges/, contract/, labels/ under run=<id>/).

Usage: python -m tests.export_runs <directory>
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx2
from starlette.testclient import TestClient

from contract_validator.results import MemoryStore
from contract_validator.validate import run
from defect_proxy.app import create_app as create_proxy
from defect_proxy.labels import LabelSink
from defect_proxy.labels import MemoryStore as LabelStore
from defect_proxy.selection import parse_rates
from defect_proxy.status_reports import STATUS_CATALOGUE

from .conftest import SPECS, load_specs, make_transmitter, make_walker, NOW, proxy_signer, only, signing_for, zero_rates

BUSINESS = ["inconsistent-balance", "broken-pagination", "consent-not-enforced", "transaction-outside-window",
            "broken-extension-history", "extension-not-reflected", "permission-rule-ignored", "wrong-permission-error",
            "permissions-not-trimmed", "pending-resource-served", "multiple-approval-ignored"]
# The Payments API's business classes, all at once (decision 57): they apply to exchanges of their
# own, so one run holds them all (eight runs more would cost the tests a minute and a half).
PAYMENTS = ["idempotency-ignored", "idempotency-conflict-accepted", "payment-diverges-accepted", "pending-approval-paid",
            "consent-not-consumed", "status-regression", "cancellation-wrongly-accepted", "settlement-not-reflected"]
# The payment status classes (v3.1.0, decision 61): one draw per payment, so they share it, in a
# walk of more customers for more payments; the seed is one that draws all eight.
STATUS = [d.id for d in STATUS_CATALOGUE]
STATUS_CUSTOMERS, STATUS_SEED = 12, 167
SCENARIOS = {"clean": zero_rates(), "default": parse_rates(None), **{d: only(d) for d in BUSINESS},
             "payments": {**zero_rates(), **{d: 1.0 for d in PAYMENTS}},
             "payment-status": {**zero_rates(), **{d: 1 / len(STATUS) for d in STATUS}}}
# Each scenario's walk: customers and the proxy's seed.
WALKS = {"payment-status": (STATUS_CUSTOMERS, STATUS_SEED)}


def export(directory: Path, name: str, rates: dict[str, float], specs) -> dict:
    signing = signing_for(name)
    customers, seed = WALKS.get(name, (5, 42))
    transmitter = make_transmitter(signing, customers=customers)
    labels = LabelStore()
    # The proxy's clock is the transmitter's: the status reports are sent when their events happen.
    proxy = create_proxy(httpx2.ASGITransport(app=transmitter), seed=seed, rates=rates,
                         sink=LabelSink(labels, run_id=name), flush_seconds=3600, signer=proxy_signer(signing),
                         clock=lambda: NOW)
    store = MemoryStore()
    with TestClient(proxy) as client:
        summary = run(client, specs, store, walker=make_walker(client, signing))
        client.post("/_proxy/flush")
    for key, body in {**store.objects, **labels.objects}.items():
        path = directory / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    return summary


def main() -> None:
    directory = Path(sys.argv[1])
    specs = load_specs(SPECS)
    meta = {"now": NOW.isoformat(), "scenarios": {}}
    for name, rates in SCENARIOS.items():
        meta["scenarios"][name] = export(directory, name, rates, specs)
    (directory / "runs.json").write_text(json.dumps(meta, indent=1))
    print(f"exported {len(SCENARIOS)} runs to {directory}")


if __name__ == "__main__":
    main()
