"""The validator through the proxy: no finding on the clean transmitter, every contract defect
found by the rule meant for it, business defects invisible to it, results joinable with the
labels, and the strict rule on its own."""

import json

import pytest

from contract_validator.results import MemoryStore, PartWriter
from contract_validator.rules import Exchange, check, undeclared_fields
from contract_validator.spec import spec_for
from contract_validator.walk import CLIENT_TOKEN, CLIENT_TOKEN_RENEWED
from defect_proxy.selection import parse_rates

from .conftest import only, zero_rates

CONTRACT = ["missing-required-field", "invalid-format", "missing-interaction-id", "undeclared-field",
            "bad-signature", "wrong-claims", "unsigned-response"]
BUSINESS = ["inconsistent-balance", "broken-pagination", "consent-not-enforced", "transaction-outside-window",
            "broken-extension-history", "extension-not-reflected", "permission-rule-ignored", "wrong-permission-error",
            "permissions-not-trimmed", "pending-resource-served", "multiple-approval-ignored",
            # The Payments API's (decision 56).
            "idempotency-ignored", "idempotency-conflict-accepted", "payment-diverges-accepted", "pending-approval-paid",
            "consent-not-consumed", "status-regression", "cancellation-wrongly-accepted", "settlement-not-reflected"]
# The rule each contract class must trip (it may trip others too).
EXPECTED_RULE = {
    "missing-required-field": "schema.body",
    "invalid-format": "schema.body",
    "missing-interaction-id": "interaction-id.echo",
    "undeclared-field": "strict.undeclared-field",
    "bad-signature": "signature.valid",
    "wrong-claims": "signature.claims",
    "unsigned-response": "signature.present",
}


def test_clean_transmitter_has_no_findings(validate):
    result = validate(zero_rates())
    assert result.results, "the walk made no Open Finance call"
    flagged = [(r["method"], r["path"], r["findings"]) for r in result.results if r["findings"]]
    assert flagged == []
    assert result.summary["verdicts"] == {"pass": len(result.results)}
    # The walk covers every implemented operation, error paths included.
    operations = {r["operation"] for r in result.results}
    assert len(operations) == 18 and None not in operations  # Consents 5, Accounts 6, Payments 7
    assert {401, 403, 404, 422, 200, 201, 204} <= {r["status"] for r in result.results}


def test_one_result_and_one_exchange_per_label(validate):
    result = validate(zero_rates())
    assert result.summary["run_id"] == "test-run"
    assert len(result.results) == len(result.exchanges) == len(result.labels) == result.summary["exchanges"]
    assert {r["interaction_id"] for r in result.results} == set(result.label_of)
    exchange = next(e for e in result.exchanges if e["operation"] == "accountsGetAccountsAccountIdBalances")
    assert json.loads(exchange["response_body"])["data"]["availableAmount"]
    assert exchange["consent"] and "authorization" not in exchange["request_headers"]


def test_every_consent_is_read_twice_before_use(validate):
    """Before its first use, each consent has been read with both client tokens (decision 33)."""
    result = validate(zero_rates())
    reads: dict[str, set[str]] = {}
    used = 0
    for e in sorted(result.exchanges, key=lambda e: e["seq"]):
        if e["operation"] == "consentsGetConsentsConsentId":
            reads.setdefault(e["path"].rsplit("/", 1)[1], set()).add(e["consent"])
        elif e["operation"].startswith("accountsGet") and e["path"].rsplit("/", 1)[1] != "unknown-account":
            assert reads.get(e["consent"]) == {CLIENT_TOKEN, CLIENT_TOKEN_RENEWED}, e["path"]
            used += 1
    assert used


def test_renewals(validate):
    """Per customer: two renewals (201), the history read with both client tokens, the consent
    read again with the later date, and the two refusals (422)."""
    result = validate(zero_rates())
    by_op: dict[str, list[dict]] = {}
    for e in sorted(result.exchanges, key=lambda e: e["seq"]):
        by_op.setdefault(e["operation"], []).append(e)
    customers = len({e["path"] for e in by_op["consentsGetConsentsConsentIdExtensions"]})
    assert customers == 5
    all_renewals = by_op["consentsPostConsentsConsentIdExtends"]
    # The customers' renewals (the companies' come with their businessEntity, in test_business).
    renewals = [e for e in all_renewals if "businessEntity" not in e["request_body"]]
    assert sorted(e["status"] for e in renewals) == [201] * 10 + [422] * 10
    histories = by_op["consentsGetConsentsConsentIdExtensions"]
    assert len(histories) == 10 and {e["consent"] for e in histories} == {CLIENT_TOKEN, CLIENT_TOKEN_RENEWED}
    history = json.loads(histories[0]["response_body"])["data"]
    assert [h["expirationDateTime"][:10] for h in history] == ["2027-09-12", "2027-05-15"]
    assert history[0]["previousExpirationDateTime"] == history[1]["expirationDateTime"]
    codes = {json.loads(e["response_body"])["errors"][0]["code"] for e in renewals if e["status"] == 422}
    assert codes == {"ESTADO_CONSENTIMENTO_INVALIDO", "DATA_EXPIRACAO_INVALIDA"}


def test_second_consent_read_is_a_draw_of_its_own(validate):
    """At a rate of one half, some consent gets a defect on one read and not on the other."""
    result = validate({**zero_rates(), "missing-required-field": 0.5})
    outcomes: dict[str, set[bool]] = {}
    for e in result.exchanges:
        if e["operation"] == "consentsGetConsentsConsentId":
            label = result.label_of[e["interaction_id"]]
            outcomes.setdefault(e["path"], set()).add(label["defect_class"] is not None)
    assert any(o == {True, False} for o in outcomes.values())


@pytest.mark.parametrize("defect_id", CONTRACT)
def test_contract_defects_are_found(defect_id, validate):
    result = validate(only(defect_id))
    injected = [(r, label) for r, label in result.joined() if label["defect_class"] == defect_id]
    assert injected, f"{defect_id} never applied in the walk"
    for r, label in injected:
        assert EXPECTED_RULE[defect_id] in r["rules"], (label, r["findings"])
    clean = [r for r, label in result.joined() if label["defect_class"] is None]
    assert all(not r["findings"] for r in clean)


def test_undeclared_field_points_at_the_injected_field(validate):
    result = validate(only("undeclared-field"))
    for r, label in result.joined():
        if label["defect_class"]:
            pointers = [f["pointer"] for f in r["findings"] if f["rule"] == "strict.undeclared-field"]
            assert pointers == [label["defect_target"]]
            assert r["verdict"] == "warn"


def test_missing_interaction_id_needs_the_echo_rule(validate):
    """The schema requires the response header only on Accounts success responses; on Consents
    and on Accounts errors only the echo rule sees it gone."""
    result = validate(only("missing-interaction-id"))
    seen = set()
    for r, label in result.joined():
        if label["defect_class"]:
            accounts_ok = r["api"] == "accounts-2.4.2" and 200 <= r["status"] < 300
            expected = {"interaction-id.echo", "schema.header"} if accounts_ok else {"interaction-id.echo"}
            assert set(r["rules"]) == expected, (r["api"], r["status"], r["rules"])
            seen.add((r["api"], accounts_ok))
    assert seen == {("accounts-2.4.2", True), ("accounts-2.4.2", False), ("consents-3.3.1", False)}


@pytest.mark.parametrize("defect_id", BUSINESS)
def test_business_defects_pass_the_contract(defect_id, validate):
    result = validate(only(defect_id))
    injected = [r for r, label in result.joined() if label["defect_class"] == defect_id]
    assert injected, f"{defect_id} never applied in the walk"
    assert all(not r["findings"] for r, _ in result.joined())


PAYMENT_CONTRACT = ["bad-signature", "wrong-claims", "unsigned-response"]
PAYMENT_BUSINESS = BUSINESS[BUSINESS.index("idempotency-ignored"):]


@pytest.mark.parametrize("seed", [42, 7])
def test_payment_classes_together_keep_the_layers_apart(seed, validate):
    """All the payment classes on at once (as in a campaign): a jti repeated by wrong-claims is
    one the walk saw signed, not one served as JSON by unsigned-response."""
    rates = {**zero_rates(), **{c: 0.1 for c in PAYMENT_CONTRACT}, **{c: 0.15 for c in PAYMENT_BUSINESS},
             "settlement-not-reflected": 1.0}
    result = validate(rates, seed=seed)
    seen = set()
    for r, label in result.joined():
        seen.add(label["defect_class"])
        assert bool(r["findings"]) == (label["defect_class"] in PAYMENT_CONTRACT), (label, r["findings"])
    assert set(PAYMENT_CONTRACT) <= seen and "settlement-not-reflected" in seen


def test_default_rates_contract_layer_is_exact(validate):
    """With the default catalogue: every contract defect found, nothing else flagged."""
    result = validate(parse_rates(None))
    seen = {label["defect_class"] for _, label in result.joined()}
    assert seen & set(CONTRACT)
    for r, label in result.joined():
        assert bool(r["findings"]) == (label["defect_layer"] == "contract"), (label, r["findings"])


def test_strict_rule(specs):
    spec = spec_for(specs, "/open-banking/accounts/v2/accounts")
    schema = {"type": "object", "properties": {
        "a": {"type": "object", "properties": {"b": {"type": "string"}}},
        "free": {"type": "object"},
        "closed": {"type": "object", "properties": {"x": {}}, "additionalProperties": False},
        "map": {"type": "object", "properties": {"x": {}}, "additionalProperties": {"type": "object", "properties": {"v": {}}}},
        "list": {"type": "array", "items": {"allOf": [{"properties": {"p": {}}}, {"properties": {"q": {}}}]}},
    }}
    value = {"a": {"b": "1", "c": 2}, "free": {"any": 1}, "closed": {"y": 1}, "map": {"k": {"v": 1, "w": 2}},
             "list": [{"p": 1, "q": 2}, {"r": 3}], "z/~": 0}
    assert undeclared_fields(spec, schema, value) == ["/a/c", "/map/k/w", "/list/1/r", "/z~1~0"]


def test_operation_and_status_outside_the_spec(specs):
    path = "/open-banking/accounts/v2/accounts/x/unknown"
    ex = Exchange(method="GET", path=path, query="", request_headers={"x-fapi-interaction-id": "i"},
                  request_body=None, status=200, headers={"x-fapi-interaction-id": "i"}, body=b"")
    op, findings = check(spec_for(specs, path), ex)
    assert op is None and [f.rule for f in findings] == ["schema.operation"]


def test_part_writer():
    store = MemoryStore()
    writer = PartWriter(store, "contract/run=r/", "w1", part_size=2)
    for n in range(5):
        writer.add({"n": n})
    writer.flush()
    assert sorted(store.objects) == [f"contract/run=r/part-0000{i}-w1.jsonl" for i in (1, 2, 3)]
    assert [r["n"] for r in store.records()] == list(range(5)) and writer.written == 5


def test_business(validate):
    """The consent rules' part of the walk on the clean transmitter: each creation request as the
    groups say, the companies' consents with their pending accounts until the second approval,
    and the business renewals."""
    from contract_validator.walk import CREATION_CASES

    result = validate(zero_rates())
    ordered = sorted(result.exchanges, key=lambda e: e["seq"])
    # Up to the payments, which come last and create data consents of their own.
    first_payment = next(i for i, e in enumerate(ordered) if e["path"].startswith("/open-banking/payments/"))
    creates = [e for e in ordered[:first_payment] if e["operation"] == "consentsPostConsents"]

    def codes(e):
        return sorted(x["code"] for x in json.loads(e["response_body"])["errors"]) if e["status"] == 422 else []
    # The catalogue comes after every customer's creations, in its own order.
    n, companies = len(CREATION_CASES), 3
    tail = creates[-(companies * n + 2):]
    # Once per company: the same answers each time on the clean transmitter.
    rounds = [tail[i * n:(i + 1) * n] for i in range(companies)]
    assert len({tuple((e["status"], tuple(codes(e))) for e in r) for r in rounds}) == 1
    catalogue, business = rounds[0], tail[companies * n:]
    assert [(e["status"], codes(e)) for e in catalogue] == [
        (201, []), (201, []), (201, []), (201, []),
        (422, ["COMBINACAO_PERMISSOES_INCORRETA"]), (422, ["COMBINACAO_PERMISSOES_INCORRETA"]),
        (422, ["INFORMACOES_PJ_NAO_INFORMADAS", "PERMISSAO_PF_PJ_EM_CONJUNTO"]),
        (422, ["INFORMACOES_PJ_NAO_INFORMADAS"]), (422, ["PERMISSOES_PJ_INCORRETAS"]),
        (422, ["SEM_PERMISSOES_FUNCIONAIS_RESTANTES"])]
    trimmed = json.loads(catalogue[1]["response_body"])["data"]["permissions"]
    assert not any(p.startswith("CREDIT_CARDS_") for p in trimmed)
    assert [e["status"] for e in business] == [201, 201]  # the two companies with multiple approvers

    pending = [e for e in ordered if e["status"] == 403 and "STATUS_RESOURCE_PENDING_AUTHORISATION" in (e["response_body"] or "")]
    # Two companies with multiple approvers, each read before (seeded consent) and before the
    # Per pending account: detail, balances and history with the seeded consent, detail and
    # balances with the new one before its second approval.
    assert pending and len(pending) % 5 == 0
    renewals = [e for e in ordered if e["operation"] == "consentsPostConsentsConsentIdExtends"
                and "businessEntity" in e["request_body"]]
    assert [(e["status"], codes(e)) for e in renewals] == [
        (201, []), (422, ["DEPENDE_MULTIPLA_ALCADA"]), (422, ["DEPENDE_MULTIPLA_ALCADA"])]
    # After the second approval every account of the company is listed and served.
    new_consent = json.loads(business[-1]["response_body"])["data"]["consentId"]
    last_list = [e for e in ordered if e["operation"] == "accountsGetAccounts" and e["consent"] == new_consent][-1]
    after = [e for e in ordered if e["seq"] > last_list["seq"] and e["consent"] == new_consent]
    assert after and all(e["status"] == 200 for e in after)


class _GivesUpOnce:
    """The walk's client, giving up (a timeout) on the first call to a path that matches."""

    def __init__(self, client, fragment: str) -> None:
        self.client, self.fragment, self.done = client, fragment, False

    def request(self, method, url, **kwargs):
        import httpx2

        if not self.done and self.fragment in url:
            self.done = True
            raise httpx2.ReadTimeout("timed out")
        return self.client.request(method, url, **kwargs)

    def __getattr__(self, name):
        return getattr(self.client, name)


def test_a_call_the_client_gives_up_on_is_a_408(specs, signing):
    """No response to judge: the result is skipped, the exchange kept as a 408, the client's PCM
    report says 408 (requirements.json `timeout`), and the walk goes on."""
    import httpx2
    from starlette.testclient import TestClient

    from contract_validator.validate import run
    from defect_proxy.app import create_app as create_proxy
    from defect_proxy.labels import LabelSink
    from defect_proxy.labels import MemoryStore as LabelStore

    from .conftest import RUN_ID, make_transmitter, make_walker, proxy_signer

    proxy = create_proxy(httpx2.ASGITransport(app=make_transmitter(signing)), seed=42, rates=zero_rates(),
                         sink=LabelSink(LabelStore(), run_id=RUN_ID), flush_seconds=3600, signer=proxy_signer(signing))
    store = MemoryStore()
    with TestClient(proxy) as inner:
        client = _GivesUpOnce(inner, "/balances")
        summary = run(client, specs, store, walker=make_walker(client, signing))
    results = store.records("contract/")
    skipped = [r for r in results if r["verdict"] == "skip"]
    assert len(skipped) == 1 and skipped[0]["status"] == 408 and skipped[0]["path"].endswith("/balances")
    assert skipped[0]["operation"] == "accountsGetAccountsAccountIdBalances" and skipped[0]["rules"] == []
    interaction = skipped[0]["interaction_id"]
    exchange = next(e for e in store.records("exchanges/") if e["interaction_id"] == interaction)
    assert exchange["status"] == 408 and exchange["response_body"] is None
    report = next(r["report"] for r in store.records("pcm/client/") if r["report"].get("fapiInteractionId") == interaction)
    assert report["statusCode"] == 408 and "errorCodes" not in report.get("additionalInfo", {})
    # The walk went on: every other result passes, as on a clean run.
    assert summary["verdicts"] == {"pass": len(results) - 1, "skip": 1}


def _stack(signing, run_id: str):
    import httpx2
    from starlette.testclient import TestClient

    from defect_proxy.app import create_app as create_proxy
    from defect_proxy.labels import LabelSink
    from defect_proxy.labels import MemoryStore as LabelStore

    from .conftest import make_transmitter, proxy_signer

    labels = LabelStore()
    proxy = create_proxy(httpx2.ASGITransport(app=make_transmitter(signing)), seed=42, rates=zero_rates(),
                         sink=LabelSink(labels, run_id=run_id), flush_seconds=3600, signer=proxy_signer(signing))
    return TestClient(proxy), labels


def test_one_run_walks_every_institution(specs, signing):
    """Decision 66: a walk per institution, in one run; every record names its institution, and
    each proxy's labels too."""
    from contract_validator.validate import Target, run_institutions

    from .conftest import make_walker

    (a, labels_a), (b, labels_b) = _stack(signing, "r1"), _stack(signing, "r1")
    store = MemoryStore()
    with a, b:
        summary = run_institutions([Target(make_walker(a, signing), a, "alfa"), Target(make_walker(b, signing), b, "beta")],
                                   specs, store)
        a.post("/_proxy/flush"), b.post("/_proxy/flush")
    walks = summary["walks"]
    assert [w["institution"] for w in walks] == ["alfa", "beta"] and walks[0]["walk_id"] != walks[1]["walk_id"]
    assert summary["run_id"] == "r1" and summary["exchanges"] == sum(w["exchanges"] for w in walks) > 0
    for prefix in ("contract/", "exchanges/"):
        records = store.records(prefix)
        assert {r["walk_id"] for r in records} == {w["walk_id"] for w in walks}
        assert all(r["server_org_id"] == walks[0]["server_org_id"] for r in records) and walks[0]["server_org_id"]
    for labels in (labels_a, labels_b):
        assert all(r["server_org_id"] == walks[0]["server_org_id"] for r in labels.records("labels/"))


def test_a_proxy_on_another_run_stops_the_walk(specs, signing):
    from contract_validator.validate import RunMismatch, Target, run_institutions

    from .conftest import make_walker

    (a, _), (b, _) = _stack(signing, "r1"), _stack(signing, "r2")
    with a, b, pytest.raises(RunMismatch):
        run_institutions([Target(make_walker(a, signing), a, "alfa"), Target(make_walker(b, signing), b, "beta")],
                         specs, MemoryStore())


def test_the_directory_gives_each_institution_its_realm_gateway_and_proxy():
    from contract_validator import directory

    def org(name, org_id, servers, stand_in=None):
        out = {"OrganisationId": org_id, "Status": "Active", "OrganisationName": name, "AuthorisationServers": servers}
        return out | ({"OfarStandIn": stand_in} if stand_in else {})

    server = {"Status": "Active", "Issuer": "https://keycloak.security.svc/realms/ofb-beta", "ApiResources": [
        {"ApiFamilyType": "consents", "ApiDiscoveryEndpoints": [
            {"ApiEndpoint": "https://gateway-beta.security.svc:8443/open-banking/consents/v3/consents"}]},
        {"ApiFamilyType": "accounts", "ApiDiscoveryEndpoints": [
            {"ApiEndpoint": "https://gateway-beta.security.svc:8443/open-banking/accounts/v2/accounts"}]}]}
    listed = directory.institutions([
        org("Beta", "b", [server], {"slug": "beta", "proxy": "http://proxy-beta.ofb.svc"}),
        org("Receiver", "r", []),
        org("Retired", "x", [server | {"Status": "Inactive"}], {"slug": "x", "proxy": "http://x"})])
    assert listed == [directory.Institution(name="Beta", organisation_id="b", slug="beta",
                                            issuer="https://keycloak.security.svc/realms/ofb-beta",
                                            base="https://gateway-beta.security.svc:8443",
                                            internal="http://proxy-beta.ofb.svc")]
