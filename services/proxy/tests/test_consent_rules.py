"""The consent rules' classes (decision 53): each keeps the response valid against the
specification and breaks the rule it names."""

import uuid

from defect_proxy.catalogue import ACCOUNTS, CONSENTS

from .conftest import validate
from .test_proxy import labels, only

BALANCES = ["ACCOUNTS_READ", "ACCOUNTS_BALANCES_READ", "RESOURCES_READ"]
CARDS = ["CREDIT_CARDS_ACCOUNTS_READ", "CREDIT_CARDS_ACCOUNTS_LIMITS_READ", "RESOURCES_READ"]
CREDIT = ["LOANS_READ", "LOANS_WARRANTIES_READ", "LOANS_SCHEDULED_INSTALMENTS_READ", "LOANS_PAYMENTS_READ",
          "FINANCINGS_READ", "FINANCINGS_WARRANTIES_READ", "FINANCINGS_SCHEDULED_INSTALMENTS_READ", "FINANCINGS_PAYMENTS_READ",
          "UNARRANGED_ACCOUNTS_OVERDRAFT_READ", "UNARRANGED_ACCOUNTS_OVERDRAFT_WARRANTIES_READ",
          "UNARRANGED_ACCOUNTS_OVERDRAFT_SCHEDULED_INSTALMENTS_READ", "UNARRANGED_ACCOUNTS_OVERDRAFT_PAYMENTS_READ",
          "INVOICE_FINANCINGS_READ", "INVOICE_FINANCINGS_WARRANTIES_READ", "INVOICE_FINANCINGS_SCHEDULED_INSTALMENTS_READ",
          "INVOICE_FINANCINGS_PAYMENTS_READ", "RESOURCES_READ"]


def post(client, url: str, body: dict, token: str = "client", extra: dict | None = None):
    headers = {"x-fapi-interaction-id": str(uuid.uuid4()), "Authorization": f"Bearer {token}", **(extra or {})}
    client.last_headers = headers
    return client.client.post(url, headers=headers, json=body)


def create(client, cpf: str, permissions: list[str], cnpj: str | None = None):
    data = {"loggedUser": {"document": {"identification": cpf, "rel": "CPF"}}, "permissions": permissions,
            "expirationDateTime": "2027-02-14T12:00:00Z"}
    if cnpj:
        data["businessEntity"] = {"document": {"identification": cnpj, "rel": "CNPJ"}}
    return post(client, f"{CONSENTS}/consents", {"data": data})


def test_permission_rule_ignored(make_proxy, seed, specs):
    proxy = make_proxy(only("permission-rule-ignored"))
    client, _ = proxy
    asked = ["ACCOUNTS_READ", "RESOURCES_READ"]
    response = create(client, seed["customers"][0]["cpf"], asked)
    validate(specs, "POST", f"{CONSENTS}/consents", client.last_headers, response)
    record = labels(proxy)[-1]
    assert (record["upstream_status"], response.status_code, record["defect_class"]) == (422, 201, "permission-rule-ignored")
    data = response.json()["data"]
    assert data["permissions"] == asked and data["status"] == "AWAITING_AUTHORISATION"
    assert response.headers["x-fapi-interaction-id"] == client.last_headers["x-fapi-interaction-id"]
    # A valid request is left alone.
    assert create(client, seed["customers"][0]["cpf"], BALANCES).status_code == 201
    assert labels(proxy)[-1]["defect_class"] is None


def test_wrong_permission_error(make_proxy, seed, specs):
    proxy = make_proxy(only("wrong-permission-error"))
    client, _ = proxy
    variants = set()
    for n in range(12):
        response = create(client, seed["customers"][n % 5]["cpf"], ["ACCOUNTS_READ", "RESOURCES_READ"])
        validate(specs, "POST", f"{CONSENTS}/consents", client.last_headers, response)
        record = labels(proxy)[-1]
        if record["defect_class"]:
            code = response.json()["errors"][0]["code"]
            assert response.status_code == 422 and code != "COMBINACAO_PERMISSOES_INCORRETA"
            variants.add(record["defect_variant"])
    assert variants == {"other-code", "unmapped"}


def test_permissions_not_trimmed(make_proxy, seed, specs):
    proxy = make_proxy(only("permissions-not-trimmed"))
    client, _ = proxy
    cpf = seed["customers"][0]["cpf"]
    kept = create(client, cpf, BALANCES + CARDS[:2])
    validate(specs, "POST", f"{CONSENTS}/consents", client.last_headers, kept)
    assert labels(proxy)[-1]["defect_variant"] == "kept-not-offered"
    assert set(CARDS) <= set(kept.json()["data"]["permissions"])
    dropped = create(client, cpf, BALANCES[:2] + CREDIT)
    validate(specs, "POST", f"{CONSENTS}/consents", client.last_headers, dropped)
    assert labels(proxy)[-1]["defect_variant"] == "dropped-grouped"
    assert not any(p.startswith("LOANS_") for p in dropped.json()["data"]["permissions"])
    # Nothing to break when the grant is what was asked, with nothing grouped.
    assert create(client, cpf, BALANCES).status_code == 201 and labels(proxy)[-1]["defect_class"] is None


def test_pending_resource_served(make_proxy, seed, specs):
    proxy = make_proxy(only("pending-resource-served"))
    client, _ = proxy
    company = seed["companies"][1]
    token = company["consents"][0]
    pending = [a["accountId"] for a in company["accounts"] if a["approvals"] > 1]
    for suffix in ("", "/balances"):
        url = f"{ACCOUNTS}/accounts/{pending[0]}{suffix}"
        response = client.get(url, token)
        validate(specs, "GET", url, client.last_headers, response)
        record = labels(proxy)[-1]
        assert (record["upstream_status"], response.status_code, record["defect_class"]) == (403, 200, "pending-resource-served")
    # An approved account, and an account of another consent's holder, are left alone.
    first = company["accounts"][0]["accountId"]
    assert client.get(f"{ACCOUNTS}/accounts/{first}/balances", token).status_code == 200
    assert labels(proxy)[-1]["defect_class"] is None
    assert client.get(f"{ACCOUNTS}/accounts/{seed['customers'][0]['accounts'][0]}", token).status_code == 404


def test_multiple_approval_ignored(make_proxy, seed, specs):
    proxy = make_proxy(only("multiple-approval-ignored"))
    client, _ = proxy
    company = seed["companies"][1]
    consent = company["consents"][0]
    body = {"data": {"loggedUser": {"document": {"identification": company["representatives"][1], "rel": "CPF"}},
                     "businessEntity": {"document": {"identification": company["cnpj"], "rel": "CNPJ"}},
                     "expirationDateTime": "2027-11-10T12:00:00Z"}}
    url = f"{CONSENTS}/consents/{consent}/extends"
    response = post(client, url, body, token=consent,
                    extra={"x-fapi-customer-ip-address": "203.0.113.7", "x-customer-user-agent": "test"})
    validate(specs, "POST", url, client.last_headers, response)
    record = labels(proxy)[-1]
    assert (record["upstream_status"], response.status_code, record["defect_class"]) == (422, 201, "multiple-approval-ignored")
    data = response.json()["data"]
    assert data["consentId"] == consent and data["expirationDateTime"] == "2027-11-10T12:00:00Z"
