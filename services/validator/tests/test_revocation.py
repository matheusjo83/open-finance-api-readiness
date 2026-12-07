"""The revocation scenario (decision 73): the verdict over timelines the tests write (no wait),
the classification of answers, and the whole scenario in process over the proxy and the real
transmitter, with short parameters and the proxy's timed class revocation-lag."""

from __future__ import annotations

import json

import httpx2
import pytest
from starlette.testclient import TestClient

from contract_validator.results import MemoryStore
from contract_validator.revocation import (
    BLOCKED, CONTROL, DATA, FAIL, INCONCLUSIVE, PASS, REFUSED, TARGET, UNKNOWN, Attempt, Scenario, Settings,
    classify, confirm_blocks, evaluate, evaluate_endpoint, summary, write,
)
from contract_validator.rules import Exchange
from contract_validator.spec import spec_for
from defect_proxy.app import create_app as create_proxy
from defect_proxy.labels import LabelSink
from defect_proxy.labels import MemoryStore as LabelStore
from defect_proxy.revocation_lag import Settings as Lag
from defect_proxy.selection import parse_rates

from .conftest import NOW, RUN_ID, make_transmitter, make_walker

S = Settings(deadline=5.0, interval=0.25, timeout=2.0, window=5.0, max_gap=1.0)
ROUTE = "accounts.list"


def timeline(target: list[tuple[float, str]], control_until: float = S.end, latency: float = 0.02,
             control_from: float = 0.0) -> list[Attempt]:
    """The target's calls as (sent, outcome); the control serving data every interval."""
    out = [Attempt(ROUTE, TARGET, i + 1, sent, sent + latency, 200 if o == DATA else 401 if o == REFUSED else 503, o)
           for i, (sent, o) in enumerate(target)]
    t, i = control_from, 0
    while t <= control_until:
        i += 1
        out.append(Attempt(ROUTE, CONTROL, i, t, t + latency, 200, DATA))
        t += S.interval
    return out


def every(start: float, end: float, outcome: str, step: float = S.interval) -> list[tuple[float, str]]:
    n = int(round((end - start) / step))
    return [(start + i * step, outcome) for i in range(n + 1)]


def test_an_immediate_block_passes():
    r = evaluate_endpoint(ROUTE, timeline(every(0, S.end, REFUSED)), S)
    assert r.verdict == PASS, r.reasons
    assert r.observed_block_seconds == 0.02 and r.last_data is None and r.resolution_seconds == 0.02


def test_a_block_within_the_deadline_passes():
    r = evaluate_endpoint(ROUTE, timeline(every(0, 3.0, DATA) + every(3.25, S.end, REFUSED)), S)
    assert r.verdict == PASS, r.reasons
    assert r.observed_block_seconds == 3.27 and r.last_data["sent"] == 3.0
    assert r.resolution_seconds == 0.27  # the transition lies between 3.000 and 3.270 s


def test_data_after_the_deadline_fails():
    r = evaluate_endpoint(ROUTE, timeline(every(0, 6.0, DATA) + every(6.25, S.end, REFUSED)), S)
    assert r.verdict == FAIL
    assert "at or past the 5 s deadline" in r.reasons[0] and r.observed_block_seconds == 6.27


def test_data_still_served_at_the_end_fails():
    r = evaluate_endpoint(ROUTE, timeline(every(0, S.end, DATA)), S)
    assert r.verdict == FAIL and r.first_block is None


def test_a_reopening_after_a_block_fails_even_within_the_deadline():
    calls = every(0, 1.0, REFUSED) + [(1.25, DATA)] + every(1.5, S.end, REFUSED)
    r = evaluate_endpoint(ROUTE, timeline(calls), S)
    assert r.verdict == FAIL and "reopened" in r.reasons[0]
    # The last data is the reopening's; the block's resolution counts from T0 (no data before it).
    assert r.last_data["sent"] == 1.25 and r.resolution_seconds == 0.02


def test_a_reopening_after_the_deadline_fails():
    calls = every(0, 7.0, REFUSED) + [(7.25, DATA)] + every(7.5, S.end, REFUSED)
    r = evaluate_endpoint(ROUTE, timeline(calls), S)
    assert r.verdict == FAIL and len(r.reasons) == 2  # past the deadline, and after the block


def test_a_transition_straddling_the_deadline_is_inconclusive():
    # Data until 4.75 s, then 5XX, the first block only at 5.5 s: either side of 5 s.
    calls = every(0, 4.75, DATA) + every(5.0, 5.25, "unknown") + every(5.5, S.end, REFUSED)
    r = evaluate_endpoint(ROUTE, timeline(calls), S)
    assert r.verdict == INCONCLUSIVE and "either side" in r.reasons[0]


def test_errors_only_are_inconclusive():
    r = evaluate_endpoint(ROUTE, timeline(every(0, S.end, UNKNOWN)), S)
    assert r.verdict == INCONCLUSIVE and "no block confirmed" in r.reasons[0]


def test_a_refusal_the_control_does_not_witness_is_not_a_block():
    """Every 401 while the control consent got nothing either (the authorisation server, the
    gateway or the token failing for all): not a revocation's block."""
    attempts = timeline(every(0, S.end, REFUSED), control_until=-1)
    assert {a.outcome for a in confirm_blocks(attempts, attempts, S.max_gap)} == {UNKNOWN}
    assert evaluate_endpoint(ROUTE, attempts, S).verdict == INCONCLUSIVE


def test_a_gap_after_the_block_is_inconclusive():
    calls = every(0, 2.0, REFUSED) + every(4.0, S.end, REFUSED)  # nothing between 2 and 4 s
    r = evaluate_endpoint(ROUTE, timeline(calls), S)
    assert r.verdict == INCONCLUSIVE and "gap" in r.reasons[0]


def test_the_scenario_verdict_and_the_worst_block():
    other = "accounts.balances"
    attempts = timeline(every(0, S.end, REFUSED)) + [
        Attempt(other, a.consent, a.seq, a.sent, a.received, a.status, a.outcome)
        for a in timeline(every(0, 2.0, DATA) + every(2.25, S.end, REFUSED))]
    out = evaluate([ROUTE, other], attempts, S)
    assert out["verdict"] == PASS and out["worst_observed_block_seconds"] == 2.27
    attempts += [Attempt("accounts.detail", TARGET, 1, 0.0, 0.1, 503, UNKNOWN)]
    assert evaluate([ROUTE, other, "accounts.detail"], attempts, S)["verdict"] == INCONCLUSIVE
    attempts += [Attempt("accounts.detail", TARGET, 2, 6.0, 6.1, 200, DATA)]
    assert evaluate([ROUTE, other, "accounts.detail"], attempts, S)["verdict"] == FAIL


def test_settings():
    assert Settings().checked() == Settings(5.0, 0.25, 2.0, 5.0, 1.0)
    env = {"REVOCATION_DEADLINE": "10", "REVOCATION_INTERVAL": "0.5"}
    assert Settings.from_env(env) == Settings(deadline=10.0, interval=0.5, max_gap=2.0)
    for bad in ({"REVOCATION_INTERVAL": "6"}, {"REVOCATION_TIMEOUT": "0"}, {"REVOCATION_MAX_GAP": "0.1"}):
        with pytest.raises(ValueError):
            Settings.from_env(bad)


# --- classification ----------------------------------------------------------------------------

def exchange(status: int, body: dict | None, path: str = "/open-banking/accounts/v2/accounts") -> Exchange:
    interaction = "6f1a3b5c-2d4e-4f60-8a7b-9c0d1e2f3a4b"
    return Exchange(method="GET", path=path, query="", request_headers={"x-fapi-interaction-id": interaction},
                    request_body=None, status=status,
                    headers={"content-type": "application/json; charset=utf-8", "x-fapi-interaction-id": interaction},
                    body=json.dumps(body).encode() if body is not None else b"", started=NOW, seconds=0.01)


def ids(body) -> frozenset[str]:
    return frozenset(d["accountId"] for d in body.get("data", []))


def refusal(code: str | None = "NAO_AUTORIZADO") -> dict:
    error = {"title": "Consentimento inválido", "detail": "O token não corresponde a um consentimento AUTHORISED."}
    if code:
        error["code"] = code
    return {"errors": [error], "meta": {"totalRecords": 1, "totalPages": 1, "requestDateTime": "2026-11-16T12:00:00Z"}}


def test_classify(specs):
    spec = spec_for(specs, "/open-banking/accounts/v2/accounts")
    base = frozenset({"a1"})
    served = {"data": [{"accountId": "a1"}]}
    assert classify(spec, exchange(200, served), served, base, ids, True)[0] == DATA
    other = {"data": [{"accountId": "zz"}]}
    assert classify(spec, exchange(200, other), other, base, ids, True) == (UNKNOWN, "2XX without the baseline's evidence")
    assert classify(spec, exchange(401, refusal()), refusal(), base, ids, True) == (REFUSED, "401 NAO_AUTORIZADO")
    # No code: the contract's ResponseError requires one (a generic error is no evidence).
    outcome, detail = classify(spec, exchange(401, refusal(None)), refusal(None), base, ids, True)
    assert outcome == UNKNOWN and "breaking the contract" in detail
    assert classify(spec, exchange(401, refusal()), refusal(), base, ids, False)[0] == UNKNOWN  # token expired
    assert classify(spec, exchange(503, None), None, base, ids, True) == (UNKNOWN, "status 503")


# --- in process --------------------------------------------------------------------------------

FAST = Settings(deadline=0.8, interval=0.05, timeout=2.0, window=0.6, max_gap=0.4)


class Outage:
    """An ASGI app around the transmitter: the target consent's Accounts calls answer 503 from
    the revocation for `seconds` (a resource server down while the transition happens)."""

    def __init__(self, app, seconds: float) -> None:
        import time
        self.app, self.seconds, self.time, self.since, self.consent = app, seconds, time.monotonic, None, None

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            path, method = scope["path"], scope["method"]
            auth = dict(scope["headers"]).get(b"authorization", b"").decode()[7:]
            if method == "DELETE" and "/consents/" in path:
                self.since, self.consent = self.time(), path.rsplit("/", 1)[-1]
            elif (self.since is not None and auth == self.consent and path.startswith("/open-banking/accounts")
                  and self.time() - self.since < self.seconds):
                await send({"type": "http.response.start", "status": 503,
                            "headers": [(b"content-type", b"application/json")]})
                await send({"type": "http.response.body", "body": b'{"errors":[{"code":"X","title":"down"}]}'})
                return
        await self.app(scope, receive, send)


@pytest.fixture
def scenario(specs, signing):
    """scenario(lag=None, outage=0, settings=FAST) -> (report, attempts, labels)."""
    opened = []

    def make(lag: Lag = Lag(), outage: float = 0.0, settings: Settings = FAST):
        transmitter = make_transmitter(signing)
        upstream = Outage(transmitter, outage) if outage else transmitter
        labels = LabelStore()
        proxy = create_proxy(httpx2.ASGITransport(app=upstream), seed=42, rates=parse_rates("off"),
                             sink=LabelSink(labels, run_id=RUN_ID), flush_seconds=3600, revocation=lag)
        client = TestClient(proxy)
        client.__enter__()
        opened.append(client)
        walker = make_walker(client, signing)
        walker.auth.receiver(RUN_ID)
        seed = walker.seed()
        run = Scenario(walker, specs, settings)
        report = run.run(seed["customers"][0]["cpf"])
        client.post("/_proxy/flush")
        return report, run.attempts, labels.records()

    yield make
    for client in opened:
        client.__exit__(None, None, None)


def test_in_process_the_transmitter_blocks_at_once(scenario):
    report, attempts, _ = scenario()
    assert report["verdict"] == PASS, report["reasons"]
    assert report["revocation_read"]["ok"] and len(report["endpoints"]) == 6
    assert all(e["verdict"] == PASS and e["last_data"] is None for e in report["endpoints"])
    assert report["worst_observed_block_seconds"] < FAST.deadline
    # Every endpoint observed from T0 to the end of the window, the control's witness alongside.
    assert {(a.route, a.consent) for a in attempts} == {(e["route"], TARGET) for e in report["endpoints"]} | {
        ("accounts.balances", CONTROL)}
    assert {a.status for a in attempts if a.consent == CONTROL} == {200}
    assert max(a.sent for a in attempts) >= FAST.end - FAST.max_gap


def test_in_process_a_lag_within_the_deadline_passes(scenario):
    report, _, labels = scenario(Lag(lag=0.3))
    assert report["verdict"] == PASS, report["reasons"]
    for e in report["endpoints"]:
        assert e["last_data"] is not None and e["observed_block_seconds"] >= 0.3
    assert any(r["defect_class"] == "revocation-lag" for r in labels)


def test_in_process_a_lag_past_the_deadline_fails(scenario):
    report, _, _ = scenario(Lag(lag=1.0))
    assert report["verdict"] == FAIL
    assert all(e["verdict"] == FAIL for e in report["endpoints"])
    assert all("deadline" in r for r in report["reasons"])


def test_in_process_a_reopening_fails(scenario):
    report, _, _ = scenario(Lag(lag=0.0, reopen_at=0.4, reopen_for=0.15))
    assert report["verdict"] == FAIL
    assert all("reopened" in " ".join(e["reasons"]) for e in report["endpoints"])


def test_in_process_an_outage_over_the_deadline_is_inconclusive(scenario):
    report, attempts, _ = scenario(outage=1.0)
    assert report["verdict"] == INCONCLUSIVE, report["reasons"]
    assert all(e["verdict"] == INCONCLUSIVE for e in report["endpoints"])
    assert any(a.status == 503 and a.outcome == UNKNOWN for a in attempts)


def test_the_report_keeps_no_token_and_no_body(scenario):
    report, attempts, _ = scenario()
    store = MemoryStore()
    prefix = write(store, RUN_ID, report, attempts)
    text = json.dumps(store.records(prefix)) + json.dumps(report)
    assert "Bearer" not in text and "authorization" not in text and "availableAmount" not in text
    assert summary(report)["verdict"] == PASS and BLOCKED not in json.dumps(summary(report)["endpoints"])
