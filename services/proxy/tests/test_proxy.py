"""The proxy is transparent when no defect is drawn, every class does what the catalogue says
(contract defects break the specification, business defects keep it and break a domain rule),
decisions are deterministic and the labels cover every exchange."""

import uuid
from decimal import Decimal

import httpx2
import pytest
from openapi_core.validation.response.exceptions import DataValidationError, MissingRequiredHeader

from starlette.testclient import TestClient
from transmitter import jws
from transmitter.app import create_app as create_transmitter

from defect_proxy.app import create_app
from defect_proxy.catalogue import ACCOUNTS, BY_ID, CATALOGUE, CONSENTS, Exchange
from defect_proxy.labels import LabelSink, MemoryStore
from defect_proxy.limits import LIMIT_CATALOGUE
from defect_proxy.selection import choose, parse_rates

from .conftest import NOW, Client, validate, zero_rates

WINDOW = "fromBookingDate=2025-11-17&toBookingDate=2026-11-16"


def walk(seed: dict) -> list[tuple[str, str]]:
    """(url, token) for every seeded resource of every customer, plus the non-happy consents."""
    calls = []
    for customer in seed["customers"]:
        token = customer["consents"][0]
        calls.append((f"{ACCOUNTS}/accounts", token))
        for account in customer["accounts"]:
            base = f"{ACCOUNTS}/accounts/{account}"
            calls += [(base, token), (f"{base}/balances", token), (f"{base}/overdraft-limits", token),
                      (f"{base}/transactions?{WINDOW}", token),
                      (f"{base}/transactions-current?fromBookingDate=2026-11-10&toBookingDate=2026-11-16", token)]
        calls.append((f"{CONSENTS}/consents/{token}", token))
    for consent in seed["customers"][0]["consents"][1:]:
        calls.append((f"{ACCOUNTS}/accounts", consent))
    return calls


def labels(proxy) -> list[dict]:
    client, store = proxy
    client.client.post("/_proxy/flush")
    return store.records()


def test_transparent_without_defects(make_proxy, direct, seed):
    proxy = make_proxy(zero_rates())
    client, _ = proxy
    calls = walk(seed)
    for url, token in calls:
        via_proxy, straight = client.get(url, token), direct.get(url, token)
        assert (via_proxy.status_code, via_proxy.content) == (straight.status_code, straight.content)
        assert via_proxy.headers["x-fapi-interaction-id"] == client.last_headers["x-fapi-interaction-id"]
    records = labels(proxy)
    assert len(records) == len(calls)
    assert all(r["defect_class"] is None and r["run_id"] == "test-run" for r in records)
    assert all(r["interaction_id"] for r in records)


def only(defect_id: str) -> dict[str, float]:
    return {**zero_rates(), defect_id: 1.0}


def first_injected(proxy, calls, specs=None):
    """Calls until the proxy injects; returns (url, response, label, request headers)."""
    client, store = proxy
    for url, token in calls:
        response = client.get(url, token)
        record = labels(proxy)[-1]
        if record["defect_class"]:
            return url, response, record, client.last_headers
    pytest.fail("no applicable request in the walk")


@pytest.mark.parametrize("defect_id", ["missing-required-field", "invalid-format", "missing-interaction-id"])
def test_contract_defects_break_the_spec(defect_id, make_proxy, seed, specs):
    url, response, record, headers = first_injected(make_proxy(only(defect_id)), walk(seed))
    assert record["defect_class"] == defect_id and record["defect_layer"] == "contract" and record["defect_target"]
    expected = MissingRequiredHeader if defect_id == "missing-interaction-id" else DataValidationError
    with pytest.raises(expected):
        validate(specs, "GET", url, headers, response)


def test_undeclared_field_passes_the_spec(make_proxy, seed, specs):
    """The limit of schema validation: nothing in the pinned specs forbids extra fields."""
    url, response, record, headers = first_injected(make_proxy(only("undeclared-field")), walk(seed))
    validate(specs, "GET", url, headers, response)
    assert "internalReference" in response.text


def signed_sum(transactions: list[dict]) -> Decimal:
    return sum((Decimal(t["transactionAmount"]["amount"]) * (1 if t["creditDebitType"] == "CREDITO" else -1)
                for t in transactions if t["completedAuthorisedPaymentType"] == "TRANSACAO_EFETIVADA"), Decimal(0))


def test_inconsistent_balance(make_proxy, direct, seed, specs):
    url, response, record, headers = first_injected(make_proxy(only("inconsistent-balance")), walk(seed))
    validate(specs, "GET", url, headers, response)
    token = next(t for u, t in walk(seed) if u == url)
    history = direct.get(url.replace("/balances", f"/transactions?{WINDOW}&page-size=1000"), token).json()["data"]
    assert Decimal(response.json()["data"]["availableAmount"]["amount"]) != signed_sum(history)


def test_broken_pagination(make_proxy, direct, seed, specs):
    url, response, record, headers = first_injected(make_proxy(only("broken-pagination")), walk(seed))
    validate(specs, "GET", url, headers, response)
    token = next(t for u, t in walk(seed) if u == url)
    clean, broken = direct.get(url, token).json(), response.json()
    variant = record["defect_variant"]
    if variant == "duplicate-item":
        ids = [t.get("transactionId") or t.get("accountId") for t in broken["data"]]
        assert len(set(ids)) < len(ids)
    elif variant == "missing-next":
        assert "next" in clean["links"] and "next" not in broken["links"]
    else:
        assert broken["meta"]["totalRecords"] != clean["meta"]["totalRecords"]


def test_consent_not_enforced(make_proxy, seed, specs):
    expired = next(c for c in seed["customers"][0]["consents"] if c.endswith("-expired"))
    proxy = make_proxy(only("consent-not-enforced"))
    url, response, record, headers = first_injected(proxy, [(f"{ACCOUNTS}/accounts", expired)])
    assert record["upstream_status"] == 401 and record["status"] == 200
    assert response.status_code == 200 and response.json()["data"]
    assert response.headers["x-fapi-interaction-id"] == headers["x-fapi-interaction-id"]
    validate(specs, "GET", url, headers, response)


def test_transaction_outside_window(make_proxy, seed, specs):
    calls = [(u, t) for u, t in walk(seed) if "/transactions?" in u]
    url, response, record, headers = first_injected(make_proxy(only("transaction-outside-window")), calls)
    validate(specs, "GET", url, headers, response)
    dates = [t["transactionDateTime"][:10] for t in response.json()["data"]]
    assert any(not "2025-11-17" <= d <= "2026-11-16" for d in dates)


def renewed_consents(direct, seed) -> list[str]:
    """One consent per customer, created, authorised and renewed twice at the transmitter."""
    out = []
    for customer in seed["customers"]:
        user = {"document": {"identification": customer["cpf"], "rel": "CPF"}}
        created = direct.client.post(f"{CONSENTS}/consents", headers={"x-fapi-interaction-id": str(uuid.uuid4()),
                                                                     "authorization": "Bearer client"},
                                     json={"data": {"loggedUser": user, "permissions": ["ACCOUNTS_READ", "ACCOUNTS_BALANCES_READ", "RESOURCES_READ"],
                                                    "expirationDateTime": "2027-02-14T12:00:00Z"}})
        consent = created.json()["data"]["consentId"]
        direct.client.post(f"/mock/consents/{consent}/authorise")
        for expiration in ("2027-05-15T12:00:00Z", "2027-09-12T12:00:00Z"):
            renewed = direct.client.post(
                f"{CONSENTS}/consents/{consent}/extends", json={"data": {"loggedUser": user, "expirationDateTime": expiration}},
                headers={"x-fapi-interaction-id": str(uuid.uuid4()), "authorization": f"Bearer {consent}",
                         "x-fapi-customer-ip-address": "203.0.113.7", "x-customer-user-agent": "test"})
            assert renewed.status_code == 201
        out.append(consent)
    return out


def test_broken_extension_history(make_proxy, direct, seed, specs):
    """Both variants keep the response valid and break the chain newest -> previous.

    The created consents' ids are random, and the variant is drawn from the request, so each
    history is read with four client tokens: 20 draws, not 5. With 5 the two variants were both
    drawn only 15 times in 16 (main CI run 45728578506 failed on it)."""
    proxy = make_proxy(only("broken-extension-history"))
    client, _ = proxy
    variants = set()
    reads = [(consent, token) for consent in renewed_consents(direct, seed) for token in ("c1", "c2", "c3", "c4")]
    for consent, token in reads:
        url = f"{CONSENTS}/consents/{consent}/extensions"
        response = client.get(url, token)
        record = labels(proxy)[-1]
        assert record["defect_class"] == "broken-extension-history"
        validate(specs, "GET", url, client.last_headers, response)
        data = response.json()["data"]
        assert data[0]["previousExpirationDateTime"] != data[1]["expirationDateTime"] or \
            data[0]["expirationDateTime"] != "2027-09-12T12:00:00Z"
        variants.add(record["defect_variant"])
    assert variants == {"out-of-order", "wrong-previous"}


def test_extension_not_reflected(make_proxy, direct, seed, specs):
    """A renewed consent reads with the expiration it had before its last renewal; a consent
    never renewed is left clean."""
    proxy = make_proxy(only("extension-not-reflected"))
    client, _ = proxy
    consent = renewed_consents(direct, seed)[0]
    url = f"{CONSENTS}/consents/{consent}"
    response = client.get(url, "client")
    validate(specs, "GET", url, client.last_headers, response)
    assert response.json()["data"]["expirationDateTime"] == "2027-05-15T12:00:00Z"
    assert labels(proxy)[-1]["defect_class"] == "extension-not-reflected"
    plain = seed["customers"][0]["consents"][0]
    assert client.get(f"{CONSENTS}/consents/{plain}", "client").status_code == 200
    assert labels(proxy)[-1]["defect_class"] is None


def test_decisions_are_deterministic(make_proxy, seed):
    def run(defect_seed: int) -> list:
        proxy = make_proxy(parse_rates(None), seed=defect_seed)
        for url, token in walk(seed):
            proxy[0].get(url, token)
        return [(r["path"], r["defect_class"], r["defect_target"]) for r in labels(proxy)]

    first = run(42)
    assert first == run(42)
    assert first != run(43)
    assert any(c for _, c, _ in first)


def test_rates_are_respected():
    """Each class is drawn with probability equal to its rate (one draw over the applicable ones)."""
    rates = {**zero_rates(), "undeclared-field": 0.10, "missing-interaction-id": 0.05}
    hits = {k: 0 for k in rates}
    n = 20000
    for i in range(n):
        ex = Exchange(method="GET", path=f"{ACCOUNTS}/accounts/ACC-{i}", route="accounts.detail", query=[],
                      request_headers={}, status=200, headers={"x-fapi-interaction-id": "x"}, body={"data": {"a": 1}})
        chosen = choose(42, rates, ex)
        if chosen:
            hits[chosen[0].id] += 1
    assert abs(hits["undeclared-field"] / n - 0.10) < 0.01
    assert abs(hits["missing-interaction-id"] / n - 0.05) < 0.01
    assert sum(hits.values()) == hits["undeclared-field"] + hits["missing-interaction-id"]


def test_parse_rates():
    from defect_proxy.status_reports import STATUS_CATALOGUE
    assert parse_rates(None) == ({d.id: d.default_rate for d in CATALOGUE} | {d.id: 0.0 for d in LIMIT_CATALOGUE}
                                 | {d.id: 0.12 for d in STATUS_CATALOGUE})
    # The payment status classes are a draw of their own too (one per payment).
    with pytest.raises(ValueError):
        parse_rates('{"status-report-missing": 0.6, "status-report-late": 0.5}')
    assert parse_rates('{"invalid-format": 0.08}')["invalid-format"] == 0.08
    # The limit classes are a draw of their own: they add up to 1 apart from the others.
    assert parse_rates('{"early-traffic-limit": 0.5, "early-operational-limit": 0.5}')["early-traffic-limit"] == 0.5
    for bad in ['{"nope": 0.1}', '{"invalid-format": 1.5}', '{"invalid-format": 0.9}',
                '{"early-traffic-limit": 0.6, "early-operational-limit": 0.5}']:
        with pytest.raises(ValueError):
            parse_rates(bad)
    assert set(BY_ID) == {d.id for d in CATALOGUE} and len(CATALOGUE) == 26  # 15 data, 11 payments


def test_sink_keeps_records_when_a_write_fails():
    class Flaky(MemoryStore):
        fail = True

        def put(self, key, body):
            if self.fail:
                self.fail = False
                raise OSError("store down")
            super().put(key, body)

    store = Flaky()
    sink = LabelSink(store, run_id="r", max_buffer=2)
    assert sink.add({"n": 1}) is False and sink.add({"n": 2}) is True
    with pytest.raises(OSError):
        sink.flush()
    assert sink.flush() == 2 and sink.written == 2
    (key,) = store.objects
    assert key.startswith("labels/run=r/part-00002-") and key.endswith(".jsonl")
    assert [r["n"] for r in store.records()] == [1, 2]


def test_mock_endpoints_pass_through_unlabelled(make_proxy):
    proxy = make_proxy(parse_rates(None))
    assert proxy[0].client.get("/mock/seed").json()["seed"] == 42
    assert labels(proxy) == []


def test_the_server_organisation_follows_the_transmitter_listing(transmitter):
    """The transmitter changes organisation under a running proxy (make auth-deploy gives it the
    PKI's key after make proxy-smoke): the next listing read through the proxy, the validator's
    at the start of its walk, is the organisation of the server's reports from then on."""
    target = {"app": transmitter}

    async def switching(scope, receive, send):
        await target["app"](scope, receive, send)

    store = MemoryStore()
    app = create_app(httpx2.ASGITransport(app=switching), seed=42, rates=zero_rates(),
                     sink=LabelSink(store, run_id="test-run"), flush_seconds=3600)
    with TestClient(app) as test_client:
        client = Client(test_client)
        before = client.get("/mock/seed").json()
        client.get(f"/open-banking/consents/v3/consents/{before['customers'][0]['consents'][0]}",
                   token=before["customers"][0]["consents"][0])
        organisation = str(uuid.uuid4())
        target["app"] = create_transmitter(seed=42, customers=5, clock=lambda: NOW,
                                           signer=jws.Signer.generate(organisation, "transmitter-msg"))
        after = client.get("/mock/seed").json()
        assert after["organisationId"] == organisation != before["organisationId"]
        client.get(f"/open-banking/consents/v3/consents/{after['customers'][0]['consents'][0]}",
                   token=after["customers"][0]["consents"][0])
        test_client.post("/_proxy/flush")
    reports = [r["report"] for r in store.records("pcm/server/")]
    assert [r["serverOrgId"] for r in reports] == [before["organisationId"], organisation]


class _SlowTransmitter(httpx2.AsyncBaseTransport):
    """A transmitter that never answers in time (httpx2 raises the client's timeout)."""

    async def handle_async_request(self, request):
        raise httpx2.ReadTimeout("read timed out", request=request)


@pytest.mark.parametrize("path", ["/open-banking/accounts/v2/accounts", "/open-banking/consents/v3/consents/urn:x"])
def test_a_transmitter_timeout_is_a_504(specs, path):
    """The manual's gateway timeout: 504 in the specs' envelope, the interaction id echoed, the
    exchange labelled with no defect and reported to the PCM with its status."""
    store = MemoryStore()
    app = create_app(_SlowTransmitter(), seed=42, rates=zero_rates(), sink=LabelSink(store, run_id="r"),
                     flush_seconds=3600)
    interaction = str(uuid.uuid4())
    headers = {"x-fapi-interaction-id": interaction, "Authorization": "Bearer t"}
    with TestClient(app) as client:
        response = client.get(path, headers=headers)
        client.post("/_proxy/flush")
    assert response.status_code == 504 and response.headers["x-fapi-interaction-id"] == interaction
    assert response.json()["errors"][0]["code"] == "GATEWAY_TIMEOUT"
    validate(specs, "GET", path, headers, response)
    label = next(r for r in store.records("labels/") if r["interaction_id"] == interaction)
    assert label["status"] == 504 and label["upstream_status"] is None and label["defect_class"] is None
    report = next(r["report"] for r in store.records("pcm/") if r["report"].get("fapiInteractionId") == interaction)
    assert report["statusCode"] == 504


def test_a_timeout_outside_open_finance_is_a_bare_504():
    store = MemoryStore()
    app = create_app(_SlowTransmitter(), seed=42, rates=zero_rates(), sink=LabelSink(store, run_id="r"),
                     flush_seconds=3600)
    with TestClient(app) as client:
        assert client.get("/mock/seed").status_code == 504
        client.post("/_proxy/flush")
    assert [r for r in store.records("labels/") if r.get("path") == "/mock/seed"] == []


def test_the_institutions_profiles_are_valid_rates():
    """infra/institutions.json (decision 65): every profile is a DEFECT_RATES the proxy accepts, and
    `clean` turns off every class of the catalogue, payment status classes included."""
    import json
    from pathlib import Path

    from defect_proxy.status_reports import STATUS_CATALOGUE

    profiles = json.loads((Path(__file__).resolve().parents[3] / "infra/institutions.json").read_text())["profiles"]
    for name, rates in profiles.items():
        parse_rates(json.dumps(rates) if rates else None)
    clean = parse_rates(json.dumps(profiles["clean"]))
    assert all(clean[d.id] == 0 for d in [*CATALOGUE, *STATUS_CATALOGUE])


def test_payment_ids_are_read_from_any_message():
    """What the proxy compares to tell a payment the client was never served (decision 66)."""
    from defect_proxy.app import payment_ids

    message = {"data": [{"paymentId": "PAY-1", "consentId": "c"}, {"paymentId": "PAY-2"}], "links": {}}
    assert payment_ids(message) == {"PAY-1", "PAY-2"}
    assert payment_ids({"data": {"paymentId": "PAY-3"}}) == {"PAY-3"} and payment_ids(None) == set()
    assert payment_ids({"data": [{"consentId": "c"}]}) == set()
