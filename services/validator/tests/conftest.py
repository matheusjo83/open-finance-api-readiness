"""Fixtures: the real transmitter in process, the defect proxy in front of it (labels in memory)
and the validator walking through the proxy, its results in memory too."""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx2
import pytest
from starlette.testclient import TestClient

import jwt
from contract_validator.auth import StandIn
from contract_validator.results import MemoryStore
from contract_validator.spec import load_specs
from contract_validator.telemetry import run_receiver
from contract_validator.validate import run
from contract_validator.walk import Walker
from defect_proxy.app import create_app as create_proxy
from defect_proxy.catalogue import CATALOGUE
from defect_proxy.jws import Signer as ProxySigner
from defect_proxy.labels import LabelSink
from defect_proxy.labels import MemoryStore as LabelStore
from transmitter import jws
from transmitter.app import create_app as create_transmitter

REPO = Path(__file__).resolve().parents[3]
SPECS = Path(os.environ.get("SPECS_DIR", REPO / "specs" / "upstream"))
NOW = datetime(2026, 11, 16, 12, 0, 0, tzinfo=timezone.utc)
RUN_ID = "test-run"


def signing_for(run_id: str) -> dict:
    """The keys of the Payments API's messages: the transmitter's and the run's receiver's (the
    stand-in's organisation of the run), with the directories each side checks against."""
    transmitter = jws.Signer.generate(str(uuid.uuid5(uuid.NAMESPACE_DNS, "transmitter.test")), "transmitter-msg")
    receiver = jws.Signer.generate(run_receiver(run_id), "receiver-sig")
    private = {**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(receiver.key)), "kid": receiver.kid, "use": "sig", "alg": "PS256"}
    return {"transmitter": transmitter, "receiver_jwk": private,
            "transmitter_directory": jws.Directory.from_jwks({receiver.organisation_id: receiver.public_jwks()}),
            "receiver_directory": {transmitter.organisation_id: transmitter.public_jwks()}}


def proxy_signer(signing: dict) -> ProxySigner:
    """The transmitter's key as the proxy holds it, to sign its payment classes' messages."""
    return ProxySigner(signing["transmitter"].kid, signing["transmitter"].key)


@pytest.fixture(scope="session")
def signing() -> dict:
    return signing_for(RUN_ID)


def make_transmitter(signing: dict, customers: int = 5, **kwargs):
    """The transmitter in process: the clock stands still, so payments settle at once."""
    return create_transmitter(seed=42, customers=customers, clock=lambda: NOW, signer=signing["transmitter"],
                              directory=signing["transmitter_directory"], settlement=timedelta(0),
                              audiences=("http://testserver",), **kwargs)


def make_walker(client, signing: dict, **kwargs) -> Walker:
    auth = StandIn(client, signing["receiver_jwk"], signing["receiver_directory"])
    return Walker(client, today=lambda: NOW.date(), auth=auth, clock=lambda: NOW, poll_seconds=0, **kwargs)


@pytest.fixture(scope="session")
def specs():
    try:
        return load_specs(SPECS)
    except FileNotFoundError as e:
        pytest.exit(str(e), returncode=2)


def zero_rates() -> dict[str, float]:
    return {d.id: 0.0 for d in CATALOGUE}


def only(defect_id: str) -> dict[str, float]:
    return {**zero_rates(), defect_id: 1.0}


class Run:
    """A validation run through the proxy: the summary, the results and the proxy's labels."""

    def __init__(self, summary: dict, results: list[dict], exchanges: list[dict], labels: list[dict],
                 client_reports: list[dict], server_reports: list[dict], status_reports: list[dict] = ()) -> None:
        # The labels of the exchanges, and apart those of the payments' status reports (one per
        # payment, route payment-status: not exchanges of the walk).
        self.status_labels = [r for r in labels if r["route"] == "payment-status"]
        labels = [r for r in labels if r["route"] != "payment-status"]
        self.summary, self.results, self.exchanges, self.labels = summary, results, exchanges, labels
        self.client_reports, self.server_reports = client_reports, server_reports
        self.status_reports = list(status_reports)
        self.label_of = {r["interaction_id"]: r for r in labels}

    def joined(self) -> list[tuple[dict, dict]]:
        """(result, label) for every result, by the interaction id the validator sent."""
        return [(r, self.label_of[r["interaction_id"]]) for r in self.results]


@pytest.fixture
def validate(specs, signing):
    """validate(rates, seed=42) -> Run, over a fresh transmitter and proxy."""
    opened = []

    def make(rates: dict[str, float], seed: int = 42) -> Run:
        transmitter = make_transmitter(signing)
        labels = LabelStore()
        proxy = create_proxy(httpx2.ASGITransport(app=transmitter), seed=seed, rates=rates,
                             sink=LabelSink(labels, run_id=RUN_ID), flush_seconds=3600,
                             signer=proxy_signer(signing))
        client = TestClient(proxy)
        client.__enter__()
        opened.append(client)
        store = MemoryStore()
        summary = run(client, specs, store, walker=make_walker(client, signing))
        client.post("/_proxy/flush")
        return Run(summary, store.records("contract/"), store.records("exchanges/"), labels.records(),
                   store.records("pcm/client/"), labels.records("pcm/server/"), labels.records("pcm/payment-status/"))

    yield make
    for client in opened:
        client.__exit__(None, None, None)
