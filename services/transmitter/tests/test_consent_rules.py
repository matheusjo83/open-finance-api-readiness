"""The permission groups, business customers and multiple approvers (decision 53); every response
validated against the pinned specification (the `api` fixture)."""

from datetime import timedelta

import pytest

from transmitter import permissions as groups
from transmitter.app import ACCOUNTS, CONSENTS
from transmitter.dataset import is_valid_cnpj, is_valid_cpf

from .conftest import START
from .test_baseline import EXTENSION_HEADERS, all_pages

BALANCES = ["ACCOUNTS_READ", "ACCOUNTS_BALANCES_READ", "RESOURCES_READ"]
ACCOUNTS_ALL = ["ACCOUNTS_READ", "ACCOUNTS_BALANCES_READ", "ACCOUNTS_TRANSACTIONS_READ",
                "ACCOUNTS_OVERDRAFT_LIMITS_READ", "RESOURCES_READ"]
CARDS = ["CREDIT_CARDS_ACCOUNTS_READ", "CREDIT_CARDS_ACCOUNTS_LIMITS_READ", "RESOURCES_READ"]
PF = ["CUSTOMERS_PERSONAL_IDENTIFICATIONS_READ", "RESOURCES_READ"]
PJ = ["CUSTOMERS_BUSINESS_IDENTIFICATIONS_READ", "RESOURCES_READ"]
CREDIT = sorted(next(g for g in groups.GROUPS if g.category == "Operações de Crédito").permissions)
# What the conformance suite asks for (its Brazil plan, read from its log on 2026-11-28).
SUITE = ["CUSTOMERS_PERSONAL_IDENTIFICATIONS_READ", "RESOURCES_READ", "CUSTOMERS_PERSONAL_ADITTIONALINFO_READ",
         "ACCOUNTS_READ", "ACCOUNTS_BALANCES_READ", "ACCOUNTS_OVERDRAFT_LIMITS_READ", "ACCOUNTS_TRANSACTIONS_READ",
         "CREDIT_CARDS_ACCOUNTS_LIMITS_READ", "CREDIT_CARDS_ACCOUNTS_READ", "CREDIT_CARDS_ACCOUNTS_BILLS_READ",
         "CREDIT_CARDS_ACCOUNTS_TRANSACTIONS_READ", "CREDIT_CARDS_ACCOUNTS_BILLS_TRANSACTIONS_READ",
         *[p for p in CREDIT if p != "RESOURCES_READ"]]


def create(api, cpf: str, permissions: list[str], cnpj: str | None = None, days: int | None = 90):
    data: dict = {"loggedUser": {"document": {"identification": cpf, "rel": "CPF"}}, "permissions": permissions}
    if cnpj is not None:
        data["businessEntity"] = {"document": {"identification": cnpj, "rel": "CNPJ"}}
    if days is not None:
        data["expirationDateTime"] = (START + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return api.post(f"{CONSENTS}/consents", json={"data": data})


def codes(response) -> list[str]:
    assert response.status_code == 422, response.text
    return [e["code"] for e in response.json()["errors"]]


def unique(*parts: list[str]) -> list[str]:
    return list(dict.fromkeys(p for part in parts for p in part))


@pytest.mark.parametrize(("permissions", "business", "expected"), [
    (BALANCES, False, ()),
    (ACCOUNTS_ALL, False, ()),
    (unique(PF, BALANCES), False, ()),
    (unique(PJ, BALANCES), True, ()),
    (BALANCES, True, ()),
    (CREDIT, False, ()),
    (["ACCOUNTS_READ", "RESOURCES_READ"], False, ("COMBINACAO_PERMISSOES_INCORRETA",)),
    (["ACCOUNTS_BALANCES_READ", "RESOURCES_READ"], False, ("COMBINACAO_PERMISSOES_INCORRETA",)),
    (["ACCOUNTS_READ", "ACCOUNTS_BALANCES_READ"], False, ("COMBINACAO_PERMISSOES_INCORRETA",)),
    (["RESOURCES_READ"], False, ("COMBINACAO_PERMISSOES_INCORRETA",)),
    (CREDIT[:-1], False, ("COMBINACAO_PERMISSOES_INCORRETA",)),
    (unique(PF, PJ), True, ("PERMISSAO_PF_PJ_EM_CONJUNTO", "PERMISSOES_PJ_INCORRETAS")),
    (unique(PF, PJ), False, ("PERMISSAO_PF_PJ_EM_CONJUNTO", "INFORMACOES_PJ_NAO_INFORMADAS")),
    (PJ, False, ("INFORMACOES_PJ_NAO_INFORMADAS",)),
    (PF, True, ("PERMISSOES_PJ_INCORRETAS",)),
    (CARDS, False, ("SEM_PERMISSOES_FUNCIONAIS_RESTANTES",)),
    (unique(PJ, ["ACCOUNTS_READ"]), False, ("INFORMACOES_PJ_NAO_INFORMADAS", "COMBINACAO_PERMISSOES_INCORRETA")),
])
def test_the_groups_are_judged(permissions, business, expected):
    assert groups.judge(permissions, business).codes == expected


def test_granted_permissions_drop_the_products_not_offered_and_keep_the_grouped_ones():
    assert groups.judge(unique(BALANCES, CARDS), False).granted == tuple(BALANCES)
    assert set(groups.judge(SUITE, False).granted) == set(SUITE) - {
        p for p in SUITE if p.startswith("CREDIT_CARDS_")}
    assert set(groups.judge(CREDIT, False).granted) == set(CREDIT)  # not offered, kept


def test_every_permission_of_the_spec_is_in_a_group():
    from transmitter.app import PERMISSIONS

    assert frozenset().union(*(g.permissions for g in groups.GROUPS)) == PERMISSIONS


def test_creation_answers_the_groups(api, seed):
    cpf = seed["customers"][0]["cpf"]
    cnpj = seed["companies"][0]["cnpj"]
    suite = create(api, cpf, SUITE)
    assert suite.status_code == 201
    assert not any(p.startswith("CREDIT_CARDS_") for p in suite.json()["data"]["permissions"])
    assert create(api, cpf, unique(PJ, BALANCES), cnpj=cnpj).status_code == 201
    assert codes(create(api, cpf, ["ACCOUNTS_READ", "RESOURCES_READ"])) == ["COMBINACAO_PERMISSOES_INCORRETA"]
    assert codes(create(api, cpf, PJ)) == ["INFORMACOES_PJ_NAO_INFORMADAS"]
    assert codes(create(api, cpf, PF, cnpj=cnpj)) == ["PERMISSOES_PJ_INCORRETAS"]
    assert codes(create(api, cpf, CARDS)) == ["SEM_PERMISSOES_FUNCIONAIS_RESTANTES"]
    # Every error that applies, the expiration's too.
    assert codes(create(api, cpf, unique(PF, PJ), days=400)) == [
        "PERMISSAO_PF_PJ_EM_CONJUNTO", "INFORMACOES_PJ_NAO_INFORMADAS", "DATA_EXPIRACAO_INVALIDA"]
    # Unknown or repeated permissions stay a 400.
    assert create(api, cpf, ["ACCOUNTS_READ", "ACCOUNTS_READ"]).status_code == 400


def test_companies_in_the_dataset(seed):
    companies = seed["companies"]
    assert [c["approvers"] for c in companies] == [1, 2, 2]
    people = {c["cpf"] for c in seed["customers"]}
    for c in companies:
        assert is_valid_cnpj(c["cnpj"])
        assert len(c["representatives"]) == 2 and all(is_valid_cpf(r) for r in c["representatives"])
        assert not people & set(c["representatives"])
        assert [a["approvals"] for a in c["accounts"]][0] == 1
        assert {a["approvals"] for a in c["accounts"][1:]} == {c["approvers"]}
        assert [k.rsplit("-", 1)[1] for k in c["consents"]] == ["authorised", "awaiting"]


def test_people_draws_are_unchanged_by_the_companies(clock):
    from transmitter.dataset import build

    with_companies, without = build(42, START.date()), build(42, START.date(), companies=0)
    people = {k: (a.number, a.available_amount, len(a.transactions))
              for k, a in with_companies.accounts.items() if "-PJ" not in k}
    assert people == {k: (a.number, a.available_amount, len(a.transactions)) for k, a in without.accounts.items()}
    assert with_companies.customers == without.customers


def test_pending_accounts_until_a_second_representative_approves(api, seed):
    simple, multiple = seed["companies"][0], seed["companies"][1]
    token = multiple["consents"][0]
    first, *pending = [a["accountId"] for a in multiple["accounts"]]
    assert [a["accountId"] for a in all_pages(api, f"{ACCOUNTS}/accounts", token)] == [first]
    assert api.get(f"{ACCOUNTS}/accounts/{first}/balances", token=token).status_code == 200
    for account in pending:
        refused = api.get(f"{ACCOUNTS}/accounts/{account}/balances", token=token)
        assert refused.status_code == 403
        assert refused.json()["errors"][0]["code"] == "STATUS_RESOURCE_PENDING_AUTHORISATION"
        # The transactions' error schema has only requestDateTime in meta (no undeclared totals).
        history = api.get(f"{ACCOUNTS}/accounts/{account}/transactions", token=token)
        assert history.status_code == 403 and list(history.json()["meta"]) == ["requestDateTime"]
    # A company with a single approval shares every account at once.
    listed = all_pages(api, f"{ACCOUNTS}/accounts", simple["consents"][0])
    assert [a["accountId"] for a in listed] == [a["accountId"] for a in simple["accounts"]]
    # Another company's account, and a person's, are not the consent's.
    assert api.get(f"{ACCOUNTS}/accounts/{simple['accounts'][0]['accountId']}", token=token).status_code == 404
    assert api.get(f"{ACCOUNTS}/accounts/{seed['customers'][0]['accounts'][0]}", token=token).status_code == 404

    again = api.client.post(f"/mock/consents/{token}/authorise", json={"cpf": multiple["representatives"][0]})
    assert again.status_code == 409  # the same representative approves once
    second = api.client.post(f"/mock/consents/{token}/authorise", json={"cpf": multiple["representatives"][1]})
    assert second.status_code == 200 and second.json()["approvals"] == 2
    assert len(all_pages(api, f"{ACCOUNTS}/accounts", token)) == len(multiple["accounts"])
    assert all(api.get(f"{ACCOUNTS}/accounts/{a}/balances", token=token).status_code == 200 for a in pending)


def test_a_business_consent_is_approved_by_a_representative(api, seed):
    company, person = seed["companies"][0], seed["customers"][0]["cpf"]
    consent = create(api, company["representatives"][0], BALANCES, cnpj=company["cnpj"]).json()["data"]["consentId"]
    assert api.client.post(f"/mock/consents/{consent}/authorise", json={"cpf": person}).status_code == 403
    assert api.client.post(f"/mock/consents/{consent}/authorise", json={"cpf": company["representatives"][1]}).status_code == 200
    assert api.get(f"{CONSENTS}/consents/{consent}").json()["data"]["status"] == "AUTHORISED"
    # A company the transmitter does not hold: nobody represents it.
    other = create(api, person, BALANCES, cnpj="11222333000181").json()["data"]["consentId"]
    assert api.client.post(f"/mock/consents/{other}/authorise", json={"cpf": person}).status_code == 403


def renew(api, consent_id: str, cpf: str, cnpj: str | None = None, days: int = 380):
    data: dict = {"loggedUser": {"document": {"identification": cpf, "rel": "CPF"}},
                  "expirationDateTime": (START + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")}
    if cnpj is not None:
        data["businessEntity"] = {"document": {"identification": cnpj, "rel": "CNPJ"}}
    return api.post(f"{CONSENTS}/consents/{consent_id}/extends", token=consent_id, json={"data": data},
                    headers=EXTENSION_HEADERS)


def test_business_renewals(api, seed, clock):
    simple, multiple = seed["companies"][0], seed["companies"][1]
    clock.advance(days=30)  # the seeded consents run for about a year from ten days ago
    consent = simple["consents"][0]
    # Any representative of the company, not only the one who created it.
    assert renew(api, consent, simple["representatives"][1], cnpj=simple["cnpj"]).status_code == 201
    assert renew(api, consent, seed["customers"][0]["cpf"], days=390).status_code == 403
    assert renew(api, consent, simple["representatives"][0], cnpj=multiple["cnpj"], days=390).status_code == 403
    blocked = renew(api, multiple["consents"][0], multiple["representatives"][0], cnpj=multiple["cnpj"])
    assert codes(blocked) == ["DEPENDE_MULTIPLA_ALCADA"]
    awaiting = renew(api, multiple["consents"][1], multiple["representatives"][0])
    assert codes(awaiting) == ["ESTADO_CONSENTIMENTO_INVALIDO"]
