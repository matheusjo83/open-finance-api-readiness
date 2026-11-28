"""The permission groups of a consent request and what the transmitter makes of them (Consents
3.3.1; portal "Orientações - [DC] Consentimento", page 219480491, version 31 of 2026-11-26;
decision 53).

A request asks for whole groups: its permissions must be exactly a union of the groups below.
The answer, in this order of checks (each a 422 of its own; every one that applies is returned):

- PERMISSAO_PF_PJ_EM_CONJUNTO: PF and PJ registration permissions together;
- INFORMACOES_PJ_NAO_INFORMADAS: PJ registration permissions without `businessEntity`;
- PERMISSOES_PJ_INCORRETAS: `businessEntity` with PF registration permissions;
- COMBINACAO_PERMISSOES_INCORRETA: permissions that are not a union of groups;
- SEM_PERMISSOES_FUNCIONAIS_RESTANTES: nothing functional left once the groups of products the
  transmitter does not offer, and whose resources are chosen one by one, are removed.

A request that passes is granted its permissions without those groups (credit cards here). The
groups chosen by product or by resource grouping (credit operations, investments, exchange) are
kept even though the transmitter offers none of them, as the rules say.
"""

from __future__ import annotations

from dataclasses import dataclass

RESOURCES = "RESOURCES_READ"


@dataclass(frozen=True)
class Group:
    category: str
    name: str
    permissions: frozenset[str]
    # "resource": chosen one by one (removed when the product is not offered); "product" or
    # "resources": by grouping (always kept).
    selection: str


def _group(category: str, name: str, selection: str, *permissions: str) -> Group:
    return Group(category, name, frozenset((*permissions, RESOURCES)), selection)


GROUPS: tuple[Group, ...] = (
    _group("Cadastro", "Dados Cadastrais PF", "resource", "CUSTOMERS_PERSONAL_IDENTIFICATIONS_READ"),
    _group("Cadastro", "Informações complementares PF", "resource", "CUSTOMERS_PERSONAL_ADITTIONALINFO_READ"),
    _group("Cadastro", "Dados Cadastrais PJ", "resource", "CUSTOMERS_BUSINESS_IDENTIFICATIONS_READ"),
    _group("Cadastro", "Informações complementares PJ", "resource", "CUSTOMERS_BUSINESS_ADITTIONALINFO_READ"),
    _group("Contas", "Saldos", "resource", "ACCOUNTS_READ", "ACCOUNTS_BALANCES_READ"),
    _group("Contas", "Limites", "resource", "ACCOUNTS_READ", "ACCOUNTS_OVERDRAFT_LIMITS_READ"),
    _group("Contas", "Extratos", "resource", "ACCOUNTS_READ", "ACCOUNTS_TRANSACTIONS_READ"),
    _group("Cartão de Crédito", "Limites", "resource", "CREDIT_CARDS_ACCOUNTS_READ", "CREDIT_CARDS_ACCOUNTS_LIMITS_READ"),
    _group("Cartão de Crédito", "Transações", "resource", "CREDIT_CARDS_ACCOUNTS_READ",
           "CREDIT_CARDS_ACCOUNTS_TRANSACTIONS_READ"),
    _group("Cartão de Crédito", "Faturas", "resource", "CREDIT_CARDS_ACCOUNTS_READ", "CREDIT_CARDS_ACCOUNTS_BILLS_READ",
           "CREDIT_CARDS_ACCOUNTS_BILLS_TRANSACTIONS_READ"),
    _group("Operações de Crédito", "Dados do Contrato", "product",
           "LOANS_READ", "LOANS_WARRANTIES_READ", "LOANS_SCHEDULED_INSTALMENTS_READ", "LOANS_PAYMENTS_READ",
           "FINANCINGS_READ", "FINANCINGS_WARRANTIES_READ", "FINANCINGS_SCHEDULED_INSTALMENTS_READ",
           "FINANCINGS_PAYMENTS_READ", "UNARRANGED_ACCOUNTS_OVERDRAFT_READ",
           "UNARRANGED_ACCOUNTS_OVERDRAFT_WARRANTIES_READ", "UNARRANGED_ACCOUNTS_OVERDRAFT_SCHEDULED_INSTALMENTS_READ",
           "UNARRANGED_ACCOUNTS_OVERDRAFT_PAYMENTS_READ", "INVOICE_FINANCINGS_READ",
           "INVOICE_FINANCINGS_WARRANTIES_READ", "INVOICE_FINANCINGS_SCHEDULED_INSTALMENTS_READ",
           "INVOICE_FINANCINGS_PAYMENTS_READ"),
    _group("Investimento", "Dados da Operação", "product", "BANK_FIXED_INCOMES_READ", "CREDIT_FIXED_INCOMES_READ",
           "FUNDS_READ", "VARIABLE_INCOMES_READ", "TREASURE_TITLES_READ"),
    # Câmbio's three groups (Listar, Detalhes da Operação, Eventos) are the same permissions.
    _group("Câmbio", "Dados da Operação", "resources", "EXCHANGES_READ"),
)

# The products the synthetic transmitter offers among those chosen one by one (decision 53).
OFFERED = frozenset({"Cadastro", "Contas"})

PERSONAL = frozenset({"CUSTOMERS_PERSONAL_IDENTIFICATIONS_READ", "CUSTOMERS_PERSONAL_ADITTIONALINFO_READ"})
BUSINESS = frozenset({"CUSTOMERS_BUSINESS_IDENTIFICATIONS_READ", "CUSTOMERS_BUSINESS_ADITTIONALINFO_READ"})

MESSAGES = {
    "PERMISSAO_PF_PJ_EM_CONJUNTO": ("Permissões PF e PJ em conjunto",
                                    "O pedido mistura permissões de dados cadastrais de pessoa natural e jurídica."),
    "INFORMACOES_PJ_NAO_INFORMADAS": ("Informações PJ não informadas",
                                      "Permissões CUSTOMERS_BUSINESS sem o bloco businessEntity."),
    "PERMISSOES_PJ_INCORRETAS": ("Permissões PJ incorretas",
                                 "O bloco businessEntity veio com permissões CUSTOMERS_PERSONAL."),
    "COMBINACAO_PERMISSOES_INCORRETA": ("Combinação de permissões incorreta",
                                        "As permissões não formam agrupamentos completos da tabela de agrupamentos."),
    "SEM_PERMISSOES_FUNCIONAIS_RESTANTES": ("Sem permissões funcionais restantes",
                                            "Nenhuma permissão funcional resta após remover os produtos não oferecidos."),
}


@dataclass(frozen=True)
class Judgement:
    """The 422 codes that apply, in the order of the checks, and, when none does, the
    permissions granted (in the order requested)."""

    codes: tuple[str, ...]
    granted: tuple[str, ...]


def groups_within(permissions: frozenset[str]) -> list[Group]:
    return [g for g in GROUPS if g.permissions <= permissions]


def judge(permissions: list[str], business: bool) -> Judgement:
    """`permissions`: known and without repeats (checked before, a 400 otherwise);
    `business`: the request has a `businessEntity`."""
    asked = frozenset(permissions)
    codes = []
    if asked & PERSONAL and asked & BUSINESS:
        codes.append("PERMISSAO_PF_PJ_EM_CONJUNTO")
    if asked & BUSINESS and not business:
        codes.append("INFORMACOES_PJ_NAO_INFORMADAS")
    if business and asked & PERSONAL:
        codes.append("PERMISSOES_PJ_INCORRETAS")
    within = groups_within(asked)
    covered = frozenset().union(*(g.permissions for g in within))
    if covered != asked:
        codes.append("COMBINACAO_PERMISSOES_INCORRETA")
    if codes:
        return Judgement(tuple(codes), ())
    kept = [g for g in within if g.selection != "resource" or g.category in OFFERED]
    keep = frozenset().union(*(g.permissions for g in kept))
    if not keep - {RESOURCES}:
        return Judgement(("SEM_PERMISSOES_FUNCIONAIS_RESTANTES",), ())
    return Judgement((), tuple(p for p in permissions if p in keep))
