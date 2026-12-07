"""revocation-lag (decision 73): a revoked consent still served, by a clock the test moves."""

from __future__ import annotations

import uuid

import httpx2
import pytest
from starlette.testclient import TestClient

from defect_proxy.app import create_app
from defect_proxy.catalogue import ACCOUNTS, CONSENTS
from defect_proxy.labels import LabelSink, MemoryStore
from defect_proxy.revocation_lag import Settings, parse
from defect_proxy.selection import parse_rates

from .conftest import validate


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def lagging(transmitter):
    """lagging(settings) -> (TestClient, MemoryStore, Clock): rates off, the clock in the test's hands."""
    opened = []

    def make(settings: Settings):
        clock, store = Clock(), MemoryStore()
        app = create_app(httpx2.ASGITransport(app=transmitter), seed=42, rates=parse_rates("off"),
                         sink=LabelSink(store, run_id="test-run"), flush_seconds=3600,
                         revocation=settings, monotonic=clock)
        client = TestClient(app)
        client.__enter__()
        opened.append(client)
        return client, store, clock

    yield make
    for client in opened:
        client.__exit__(None, None, None)


def get(client: TestClient, url: str, token: str):
    headers = {"x-fapi-interaction-id": str(uuid.uuid4()), "authorization": f"Bearer {token}"}
    return client.get(url, headers=headers), headers


def revoke(client: TestClient, consent: str) -> None:
    response = client.delete(f"{CONSENTS}/consents/{consent}",
                             headers={"x-fapi-interaction-id": str(uuid.uuid4()), "authorization": "Bearer cc"})
    assert response.status_code == 204


def authorised(seed: dict) -> str:
    return next(c for c in seed["customers"][0]["consents"] if c.endswith("-authorised"))


def test_parse():
    assert not parse("").active and not parse(None).active
    assert parse("7") == Settings(7.0)
    assert parse('{"lag": 1, "reopen_at": 3, "reopen_for": 0.5}') == Settings(1.0, 3.0, 0.5)
    for bad in ('{"lag": 1, "reopen_at": 0.5, "reopen_for": 1}', '{"delay": 1}', "-1", '"x"'):
        with pytest.raises(ValueError):
            parse(bad)


def test_rates_off_turns_every_class_off():
    assert set(parse_rates("off").values()) == {0.0}


def test_a_revoked_consent_is_served_within_the_lag_then_refused(lagging, seed, specs):
    client, store, clock = lagging(Settings(lag=2.0))
    consent, url = authorised(seed), f"{ACCOUNTS}/accounts"
    before, _ = get(client, url, consent)
    assert before.status_code == 200
    revoke(client, consent)
    clock.now += 1.9
    stale, headers = get(client, url, consent)
    assert stale.status_code == 200 and stale.json() == before.json()
    assert stale.headers["x-fapi-interaction-id"] == headers["x-fapi-interaction-id"]
    validate(specs, "GET", url, headers, stale)
    clock.now += 0.2
    refused, _ = get(client, url, consent)
    assert refused.status_code == 401
    client.post("/_proxy/flush")
    labels = [r for r in store.records() if r["route"] == "accounts.list"]
    assert [(r["status"], r["defect_class"], r["defect_variant"]) for r in labels] == [
        (200, None, None), (200, "revocation-lag", "lagging"), (401, None, None)]
    assert labels[1]["upstream_status"] == 401


def test_access_reopens_in_its_window(lagging, seed):
    client, _, clock = lagging(Settings(lag=0.0, reopen_at=3.0, reopen_for=1.0))
    consent, url = authorised(seed), f"{ACCOUNTS}/accounts"
    assert get(client, url, consent)[0].status_code == 200
    revoke(client, consent)
    seen = []
    for step in (0.0, 1.0, 1.5, 0.5, 1.5):  # 0, 1, 2.5, 3.0, 4.5 s after the revocation
        clock.now += step
        seen.append(get(client, url, consent)[0].status_code)
    assert seen == [401, 401, 401, 200, 401]


def test_only_a_request_served_before_is_served_again(lagging, seed):
    client, _, clock = lagging(Settings(lag=5.0))
    consent = authorised(seed)
    revoke(client, consent)
    response, _ = get(client, f"{ACCOUNTS}/accounts", consent)
    assert response.status_code == 401


def test_off_by_default(make_proxy, seed):
    proxy, _ = make_proxy(parse_rates("off"))
    consent = authorised(seed)
    assert proxy.get(f"{ACCOUNTS}/accounts", consent).status_code == 200
    revoke(proxy.client, consent)
    assert proxy.get(f"{ACCOUNTS}/accounts", consent).status_code == 401


def test_the_scenarios_mode_and_back(make_proxy, seed):
    """POST /_proxy/scenario: the drawn classes off (consent-not-enforced at 1 would serve the
    revoked consent), the lag as asked, labels in `<run>-revocation`; DELETE: all as before."""
    from .conftest import zero_rates

    proxy, store = make_proxy({**zero_rates(), "consent-not-enforced": 1.0})
    url = f"{ACCOUNTS}/accounts"
    # The second customer's consent revoked; the first's expired one (served in its customer's
    # authorised consent's stead by consent-not-enforced) shows whether the class is drawn.
    client, consent = proxy.client, next(c for c in seed["customers"][1]["consents"] if c.endswith("-authorised"))
    started = client.post("/_proxy/scenario", json={"revocation_lag": None}).json()
    assert started["run_id"] == "test-run-revocation" and started["scenario"]["of_run"] == "test-run"
    assert client.post("/_proxy/scenario", json={}).status_code == 409
    expired = next(c for c in seed["customers"][0]["consents"] if c.endswith("-expired"))
    assert get(client, url, consent)[0].status_code == 200
    revoke(client, consent)
    assert get(client, url, consent)[0].status_code == 401
    assert get(client, url, expired)[0].status_code == 401  # consent-not-enforced would serve it
    ended = client.delete("/_proxy/scenario").json()
    assert ended["run_id"] == "test-run" and ended["scenario"] is None and ended["revocation_lag"] is None
    assert get(client, url, expired)[0].status_code == 200  # drawn again, at its rate of 1
    client.post("/_proxy/flush")
    assert {r["run_id"] for r in store.records("labels/run=test-run-revocation/")} == {"test-run-revocation"}
    assert len(store.records("labels/run=test-run-revocation/")) == 4
    assert len(store.records("labels/run=test-run/")) == 1
    assert client.post("/_proxy/scenario", json={"revocation_lag": "bad"}).status_code == 400


def test_the_scenarios_mode_sets_the_lag(make_proxy, seed):
    proxy, _ = make_proxy(parse_rates("off"))
    client = proxy.client
    started = client.post("/_proxy/scenario", json={"revocation_lag": '{"lag": 60}'}).json()
    assert started["revocation_lag"] == {"lag": 60.0, "reopen_at": None, "reopen_for": 0.0}
    consent, url = authorised(seed), f"{ACCOUNTS}/accounts"
    assert get(client, url, consent)[0].status_code == 200
    revoke(client, consent)
    assert get(client, url, consent)[0].status_code == 200  # within the minute's lag
