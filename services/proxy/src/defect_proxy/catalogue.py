"""Defect catalogue: what the proxy can break, where, and which layer should notice.

Each class says when it applies to an exchange (route, status, body) and how it mutates the
response. Contract defects break the specification; business defects keep the response valid
against the specification and break a rule of the domain (docs/transmitter.md, Invariants), so
each layer is measured on its own. docs/defects.md describes every class.
"""

from __future__ import annotations

import copy
import random
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

ACCOUNTS = "/open-banking/accounts/v2"
CONSENTS = "/open-banking/consents/v3"

ROUTES = [
    ("GET", re.compile(rf"^{ACCOUNTS}/accounts$"), "accounts.list"),
    ("GET", re.compile(rf"^{ACCOUNTS}/accounts/[^/]+$"), "accounts.detail"),
    ("GET", re.compile(rf"^{ACCOUNTS}/accounts/[^/]+/balances$"), "accounts.balances"),
    ("GET", re.compile(rf"^{ACCOUNTS}/accounts/[^/]+/transactions$"), "accounts.transactions"),
    ("GET", re.compile(rf"^{ACCOUNTS}/accounts/[^/]+/transactions-current$"), "accounts.transactions-current"),
    ("GET", re.compile(rf"^{ACCOUNTS}/accounts/[^/]+/overdraft-limits$"), "accounts.overdraft-limits"),
    ("POST", re.compile(rf"^{CONSENTS}/consents$"), "consents.create"),
    ("POST", re.compile(rf"^{CONSENTS}/consents/[^/]+/extends$"), "consents.extend"),
    ("GET", re.compile(rf"^{CONSENTS}/consents/[^/]+/extensions$"), "consents.extensions"),
    ("GET", re.compile(rf"^{CONSENTS}/consents/[^/]+$"), "consents.read"),
    ("DELETE", re.compile(rf"^{CONSENTS}/consents/[^/]+$"), "consents.delete"),
]
# The Payments API's operations (decision 54): their classes are in payment_defects.py (decision
# 56), apart from ROUTES so the data classes keep to the data APIs.
PAYMENTS = "/open-banking/payments/v5"
PAYMENT_ROUTES = [
    ("POST", re.compile(rf"^{PAYMENTS}/consents$"), "payments.consents.create"),
    ("GET", re.compile(rf"^{PAYMENTS}/consents/[^/]+/pix/payments$"), "payments.consents.payments"),
    ("PATCH", re.compile(rf"^{PAYMENTS}/consents/[^/]+/pix/payments$"), "payments.consents.cancel"),
    ("GET", re.compile(rf"^{PAYMENTS}/consents/[^/]+$"), "payments.consents.read"),
    ("POST", re.compile(rf"^{PAYMENTS}/pix/payments$"), "payments.create"),
    ("GET", re.compile(rf"^{PAYMENTS}/pix/payments/[^/]+$"), "payments.read"),
    ("PATCH", re.compile(rf"^{PAYMENTS}/pix/payments/[^/]+$"), "payments.cancel"),
]
TRANSACTION_ROUTES = {"accounts.transactions", "accounts.transactions-current"}
PAGINATED_ROUTES = {"accounts.list"} | TRANSACTION_ROUTES
ACCOUNT_ROUTES = {name for _, _, name in ROUTES if name.startswith("accounts.")}
DATA_ROUTES = frozenset(name for _, _, name in ROUTES)
PAYMENT_ROUTE_NAMES = frozenset(name for _, _, name in PAYMENT_ROUTES)

# The 422s of the permission groups and of business customers (Consents 3.3.1, decision 53).
GROUP_CODES = ["PERMISSAO_PF_PJ_EM_CONJUNTO", "INFORMACOES_PJ_NAO_INFORMADAS", "PERMISSOES_PJ_INCORRETAS",
               "COMBINACAO_PERMISSOES_INCORRETA", "SEM_PERMISSOES_FUNCIONAIS_RESTANTES"]
PENDING = "STATUS_RESOURCE_PENDING_AUTHORISATION"
# The products chosen by grouping (credit operations, investments, exchange), always kept.
GROUPED_PREFIXES = ("LOANS_", "FINANCINGS_", "UNARRANGED_ACCOUNTS_OVERDRAFT_", "INVOICE_FINANCINGS_",
                    "BANK_FIXED_INCOMES_", "CREDIT_FIXED_INCOMES_", "FUNDS_", "VARIABLE_INCOMES_",
                    "TREASURE_TITLES_", "EXCHANGES_")

# Required fields per route, under /data (a list item for the list routes).
REQUIRED_FIELDS = {
    "accounts.list": ["accountId", "type", "number", "compeCode", "companyCnpj"],
    "accounts.detail": ["currency", "type", "subtype", "number"],
    "accounts.balances": ["availableAmount", "blockedAmount", "updateDateTime"],
    "accounts.transactions": ["transactionId", "creditDebitType", "transactionAmount", "transactionDateTime"],
    "accounts.transactions-current": ["transactionId", "creditDebitType", "transactionAmount", "transactionDateTime"],
    "consents.create": ["consentId", "status", "creationDateTime", "permissions"],
    "consents.read": ["consentId", "status", "creationDateTime", "permissions"],
    "consents.extend": ["consentId", "status", "creationDateTime", "permissions"],
    "consents.extensions": ["loggedUser", "requestDateTime"],
}


def route_of(method: str, path: str) -> str | None:
    """The route of a request: of the data APIs (ROUTES) or of the Payments API."""
    return next((name for m, pattern, name in ROUTES + PAYMENT_ROUTES if m == method and pattern.match(path)), None)


# The route a PCM report is made for: every route has its report.
reported_route_of = route_of


@dataclass
class Exchange:
    """One request through the proxy and the response it is about to return."""

    method: str
    path: str
    route: str | None
    query: list[tuple[str, str]]
    request_headers: dict[str, str]
    status: int
    headers: dict[str, str]  # lower-case names
    body: Any  # parsed JSON, or None
    upstream_status: int = 0
    request_body: Any = None  # parsed JSON, or None
    replaced: Callable[[str], Awaitable[tuple[int, dict[str, str], Any]]] | None = None
    # The Payments API (jws.py): the response's payload, claims included, when it is signed (a
    # defect changes it and the proxy signs it again); the request's message without claims;
    # bytes served as they are (the signature classes); what the proxy remembers of the run.
    message: dict | None = None
    request_message: dict | None = None
    raw: bytes | None = None
    memory: Any = None

    @property
    def token(self) -> str | None:
        value = self.request_headers.get("authorization", "")
        return value[7:].strip() if value.lower().startswith("bearer ") else None

    @property
    def consent(self) -> str | None:
        """The consent the request is made for: of the token's `consent:<id>` (caller.py)."""
        from .caller import consent_of
        return consent_of(self.token)

    def query_value(self, name: str) -> str | None:
        return next((v for k, v in self.query if k == name), None)

    @property
    def ok_json(self) -> bool:
        return 200 <= self.status < 300 and isinstance(self.body, dict) and "data" in self.body

    @property
    def error_codes(self) -> list[str]:
        errors = self.body.get("errors") if isinstance(self.body, dict) else None
        return [e.get("code") for e in errors if isinstance(e, dict)] if isinstance(errors, list) else []

    @property
    def request_data(self) -> dict:
        data = self.request_body.get("data") if isinstance(self.request_body, dict) else None
        return data if isinstance(data, dict) else {}

    def link(self, path: str) -> str:
        return f"http://{self.request_headers.get('host', 'transmitter')}{path}"


@dataclass
class Injection:
    variant: str
    target: str
    detail: str


@dataclass
class Context:
    """What some defects need besides the exchange: a token for the customer's authorised
    consent (the seeded consents, by customer), and a consent's renewal history at the
    transmitter."""

    substitute_token: Callable[["Exchange"], Awaitable[str | None]]
    extensions: Callable[[str], Awaitable[list[dict]]]
    # The consent as the transmitter has it (its read's data), or None.
    consent: Callable[[str], Awaitable[dict | None]]


@dataclass
class Defect:
    id: str
    layer: str  # contract | business
    description: str
    applies: Callable[[Exchange], bool]
    inject: Callable[[Exchange, random.Random, Context], Awaitable[Injection | None]]
    default_rate: float = 0.05
    tags: list[str] = field(default_factory=list)
    # The routes it can apply to (None: every route), for the check of the rates (selection.py).
    routes: frozenset[str] | None = None
    # Classes of one group never apply to the same response (their conditions exclude each
    # other): the check of the rates counts a group once, at its highest rate (selection.py).
    exclusive: str | None = None


def _items(ex: Exchange) -> list[tuple[str, dict]]:
    data = ex.body["data"]
    if isinstance(data, list):
        return [(f"/data/{i}", item) for i, item in enumerate(data) if isinstance(item, dict)]
    return [("/data", data)] if isinstance(data, dict) and data else []


# --- contract -------------------------------------------------------------------------------

def _missing_required_applies(ex: Exchange) -> bool:
    return ex.ok_json and ex.route in REQUIRED_FIELDS and any(
        name in item for _, item in _items(ex) for name in REQUIRED_FIELDS[ex.route]
    )


async def _missing_required(ex: Exchange, rng: random.Random, ctx: Context) -> Injection:
    candidates = [(p, item, n) for p, item in _items(ex) for n in REQUIRED_FIELDS[ex.route] if n in item]
    pointer, item, name = rng.choice(candidates)
    del item[name]
    return Injection("removed", f"{pointer}/{name}", f"required field {name} removed")


def _format_targets(ex: Exchange) -> list[tuple[str, dict, str]]:
    out: list[tuple[str, dict, str]] = []

    def walk(node: Any, pointer: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                here = f"{pointer}/{key}"
                if isinstance(value, str) and (key == "amount" or key.endswith("DateTime")):
                    out.append((here, node, key))
                else:
                    walk(value, here)
        elif isinstance(node, list):
            for i, value in enumerate(node):
                walk(value, f"{pointer}/{i}")

    walk(ex.body.get("data"), "/data")
    return out


def _invalid_format_applies(ex: Exchange) -> bool:
    return ex.ok_json and bool(_format_targets(ex))


async def _invalid_format(ex: Exchange, rng: random.Random, ctx: Context) -> Injection:
    pointer, parent, key = rng.choice(_format_targets(ex))
    before = parent[key]
    if key == "amount":
        parent[key] = before.replace(".", ",") if rng.random() < 0.5 else before[:-1]
        variant = "amount"
    else:
        parent[key] = before.replace("T", " ").rstrip("Z")
        variant = "datetime"
    return Injection(variant, pointer, f"{before!r} -> {parent[key]!r}")


def _missing_interaction_id_applies(ex: Exchange) -> bool:
    return ex.route in DATA_ROUTES and "x-fapi-interaction-id" in ex.headers


async def _missing_interaction_id(ex: Exchange, rng: random.Random, ctx: Context) -> Injection:
    del ex.headers["x-fapi-interaction-id"]
    return Injection("removed", "header:x-fapi-interaction-id", "response header removed")


def _undeclared_field_applies(ex: Exchange) -> bool:
    return ex.ok_json and bool(_items(ex))


async def _undeclared_field(ex: Exchange, rng: random.Random, ctx: Context) -> Injection:
    pointer, item = rng.choice(_items(ex))
    item["internalReference"] = f"{rng.getrandbits(48):012x}"
    return Injection("added", f"{pointer}/internalReference", "field not declared in the specification")


# --- business -------------------------------------------------------------------------------

def _inconsistent_balance_applies(ex: Exchange) -> bool:
    return ex.ok_json and ex.route == "accounts.balances" and "availableAmount" in ex.body["data"]


async def _inconsistent_balance(ex: Exchange, rng: random.Random, ctx: Context) -> Injection:
    amount = ex.body["data"]["availableAmount"]
    before = Decimal(amount["amount"])
    delta = Decimal(rng.randrange(1, 50000)) / 100 * rng.choice([1, -1])
    amount["amount"] = f"{before + delta:.2f}"
    return Injection("shifted", "/data/availableAmount/amount", f"{before} -> {amount['amount']} ({delta:+})")


def _pagination_variants(ex: Exchange) -> list[str]:
    if not (ex.ok_json and ex.route in PAGINATED_ROUTES and isinstance(ex.body["data"], list)):
        return []
    variants = []
    if len(ex.body["data"]) >= 2:
        variants.append("duplicate-item")
    if "next" in ex.body.get("links", {}):
        variants.append("missing-next")
    if ex.route == "accounts.list" and "totalRecords" in ex.body.get("meta", {}):
        variants.append("wrong-total")
    return variants


async def _broken_pagination(ex: Exchange, rng: random.Random, ctx: Context) -> Injection:
    variant = rng.choice(_pagination_variants(ex))
    if variant == "duplicate-item":
        data = ex.body["data"]
        data[-1] = copy.deepcopy(data[0])
        return Injection(variant, f"/data/{len(data) - 1}", "last item replaced by a copy of the first")
    if variant == "missing-next":
        del ex.body["links"]["next"]
        return Injection(variant, "/links/next", "next link removed although more pages exist")
    meta = ex.body["meta"]
    before = meta["totalRecords"]
    meta["totalRecords"] = before + rng.randrange(1, 6)
    return Injection(variant, "/meta/totalRecords", f"{before} -> {meta['totalRecords']}")


def _consent_not_enforced_applies(ex: Exchange) -> bool:
    return (ex.route or "").startswith("accounts.") and ex.status == 401 and ex.consent is not None and ex.replaced is not None


async def _consent_not_enforced(ex: Exchange, rng: random.Random, ctx: Context) -> Injection | None:
    substitute = await ctx.substitute_token(ex)
    if substitute is None:
        return None
    status, headers, body = await ex.replaced(substitute)
    if status != 200:
        return None
    ex.status, ex.headers, ex.body = status, headers, body
    return Injection("served", "status", f"401 for consent {ex.consent} replaced by the data it should not see")


def _window(ex: Exchange) -> tuple[date, date]:
    today = datetime.now(timezone.utc).date()
    raw_from, raw_to = ex.query_value("fromBookingDate"), ex.query_value("toBookingDate")
    return (date.fromisoformat(raw_from) if raw_from else today, date.fromisoformat(raw_to) if raw_to else today)


def _outside_window_applies(ex: Exchange) -> bool:
    if not (ex.ok_json and ex.route in TRANSACTION_ROUTES and ex.body["data"]):
        return False
    try:
        _window(ex)
    except ValueError:
        return False
    return True


async def _outside_window(ex: Exchange, rng: random.Random, ctx: Context) -> Injection:
    start, end = _window(ex)
    index = rng.randrange(len(ex.body["data"]))
    item = ex.body["data"][index]
    before = item["transactionDateTime"]
    day = start - timedelta(days=rng.randrange(1, 31)) if rng.random() < 0.5 else end + timedelta(days=rng.randrange(1, 31))
    item["transactionDateTime"] = day.isoformat() + before[10:]
    return Injection("moved", f"/data/{index}/transactionDateTime",
                     f"{before} -> {item['transactionDateTime']} (window {start}..{end})")


def _shift(value: str, rng: random.Random) -> str:
    """The same RFC 3339 date-time, 1 to 30 days earlier or later."""
    moment = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    days = rng.randrange(1, 31) * rng.choice([1, -1])
    return (moment + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _history_variants(ex: Exchange) -> list[str]:
    if not (ex.ok_json and ex.route == "consents.extensions" and isinstance(ex.body["data"], list)):
        return []
    data = [item for item in ex.body["data"] if isinstance(item, dict)]
    if len(data) < 2 or len(data) != len(ex.body["data"]):
        return []
    variants = ["out-of-order"]
    if any("previousExpirationDateTime" in item for item in data[:-1]):
        variants.append("wrong-previous")
    return variants


async def _broken_history(ex: Exchange, rng: random.Random, ctx: Context) -> Injection:
    """Newest first, each renewal replacing the expiration of the next one: the list is reversed,
    or a previousExpirationDateTime (not the oldest one's) stops matching."""
    variant = rng.choice(_history_variants(ex))
    data = ex.body["data"]
    if variant == "out-of-order":
        data.reverse()
        return Injection(variant, "/data", "renewals listed oldest first")
    index = rng.choice([i for i, item in enumerate(data[:-1]) if "previousExpirationDateTime" in item])
    before = data[index]["previousExpirationDateTime"]
    data[index]["previousExpirationDateTime"] = _shift(before, rng)
    return Injection(variant, f"/data/{index}/previousExpirationDateTime",
                     f"{before} -> {data[index]['previousExpirationDateTime']}")


def _not_reflected_applies(ex: Exchange) -> bool:
    return ex.ok_json and ex.route == "consents.read" and isinstance(ex.body["data"], dict) \
        and isinstance(ex.body["data"].get("consentId"), str)


async def _not_reflected(ex: Exchange, rng: random.Random, ctx: Context) -> Injection | None:
    """A renewed consent read with the expiration its last renewal replaced. Consents never
    renewed, or last renewed from an indeterminate term, are left alone."""
    data = ex.body["data"]
    history = await ctx.extensions(data["consentId"])
    previous = history[0].get("previousExpirationDateTime") if history else None
    if previous is None or data.get("expirationDateTime") == previous:
        return None
    before = data.get("expirationDateTime")
    data["expirationDateTime"] = previous
    return Injection("previous", "/data/expirationDateTime", f"{before} -> {previous} (before the last renewal)")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _served(ex: Exchange, data: dict, path: str, status: int = 200, meta: dict | None = None) -> None:
    """Replaces the response with a success of `data`, keeping the interaction id and version."""
    ex.status = status
    ex.headers = {k: v for k, v in ex.headers.items() if k in ("x-fapi-interaction-id", "x-v")}
    ex.headers["content-type"] = "application/json"
    ex.body = {"data": data, "links": {"self": ex.link(path)}, "meta": meta or {"requestDateTime": _now()}}


def _group_refusal(ex: Exchange) -> bool:
    return ex.route == "consents.create" and ex.status == 422 and any(c in GROUP_CODES for c in ex.error_codes)


def _requested(ex: Exchange) -> list[str]:
    permissions = ex.request_data.get("permissions")
    return [p for p in permissions if isinstance(p, str)] if isinstance(permissions, list) else []


async def _rule_ignored(ex: Exchange, rng: random.Random, ctx: Context) -> Injection | None:
    """A request the groups refuse answered as if it were valid: a consent created with what was asked."""
    asked = _requested(ex)
    if not asked:
        return None
    before = ",".join(ex.error_codes)
    consent_id = f"urn:transmitter:{uuid.UUID(int=rng.getrandbits(128), version=4)}"
    now = _now()
    data = {"consentId": consent_id, "creationDateTime": now, "status": "AWAITING_AUTHORISATION",
            "statusUpdateDateTime": now, "permissions": asked}
    expiration = ex.request_data.get("expirationDateTime")
    if isinstance(expiration, str):
        data["expirationDateTime"] = expiration
    _served(ex, data, f"{CONSENTS}/consents/{consent_id}", status=201)
    return Injection("created", "status", f"422 {before} replaced by 201 {consent_id}")


async def _wrong_error(ex: Exchange, rng: random.Random, ctx: Context) -> Injection | None:
    """One of the group codes swapped for another code of the enum (or ERRO_NAO_MAPEADO)."""
    present = ex.error_codes
    index = rng.choice([i for i, c in enumerate(present) if c in GROUP_CODES])
    variant = "unmapped" if rng.random() < 0.3 else "other-code"
    others = ["ERRO_NAO_MAPEADO"] if variant == "unmapped" else [c for c in GROUP_CODES if c not in present]
    if not others:
        return None
    error = ex.body["errors"][index]
    before, error["code"] = error["code"], rng.choice(others)
    return Injection(variant, f"/errors/{index}/code", f"{before} -> {error['code']}")


def _trim_variants(ex: Exchange) -> list[str]:
    if not (ex.ok_json and ex.route == "consents.create" and isinstance(ex.body["data"], dict)):
        return []
    granted = ex.body["data"].get("permissions")
    if not isinstance(granted, list):
        return []
    variants = []
    if set(_requested(ex)) - set(granted):
        variants.append("kept-not-offered")
    if any(isinstance(p, str) and p.startswith(GROUPED_PREFIXES) for p in granted):
        variants.append("dropped-grouped")
    return variants


async def _not_trimmed(ex: Exchange, rng: random.Random, ctx: Context) -> Injection:
    variant = rng.choice(_trim_variants(ex))
    data = ex.body["data"]
    before = list(data["permissions"])
    if variant == "kept-not-offered":
        data["permissions"] = _requested(ex)
        added = [p for p in data["permissions"] if p not in before]
        return Injection(variant, "/data/permissions", f"not offered, granted anyway: {','.join(added)}")
    data["permissions"] = [p for p in before if not p.startswith(GROUPED_PREFIXES)]
    dropped = [p for p in before if p not in data["permissions"]]
    return Injection(variant, "/data/permissions", f"grouped product removed: {','.join(dropped)}")


def _pending_applies(ex: Exchange) -> bool:
    return ex.route in ("accounts.detail", "accounts.balances") and ex.status == 403 and PENDING in ex.error_codes


async def _pending_served(ex: Exchange, rng: random.Random, ctx: Context) -> Injection:
    """An account still waiting for approvals served as if it were approved."""
    if ex.route == "accounts.balances":
        data = {"availableAmount": {"amount": f"{rng.randrange(1000, 2000000) / 100:.2f}", "currency": "BRL"},
                "blockedAmount": {"amount": "0.00", "currency": "BRL"},
                "automaticallyInvestedAmount": {"amount": "0.00", "currency": "BRL"}, "updateDateTime": _now()}
    else:
        data = {"compeCode": "999", "branchCode": f"{rng.randrange(1, 10000):04d}",
                "number": f"{rng.randrange(10**7, 10**10)}", "checkDigit": str(rng.randrange(10)),
                "type": "CONTA_DEPOSITO_A_VISTA", "subtype": "INDIVIDUAL", "currency": "BRL"}
    _served(ex, data, ex.path, meta={"totalRecords": 1, "totalPages": 1, "requestDateTime": _now()})
    return Injection("served", "status", f"403 {PENDING} replaced by the account's data")


def _approvals_applies(ex: Exchange) -> bool:
    return ex.route == "consents.extend" and ex.status == 422 and "DEPENDE_MULTIPLA_ALCADA" in ex.error_codes


async def _approvals_ignored(ex: Exchange, rng: random.Random, ctx: Context) -> Injection | None:
    """The renewal of a consent with multiple approvers answered as done (the transmitter's
    consent, with the expiration asked for)."""
    consent_id = ex.path[len(f"{CONSENTS}/consents/"):-len("/extends")]
    data = await ctx.consent(consent_id)
    if not data:
        return None
    data = {k: v for k, v in data.items() if k in ("consentId", "creationDateTime", "status", "statusUpdateDateTime",
                                                    "permissions", "expirationDateTime")}
    expiration = ex.request_data.get("expirationDateTime")
    if isinstance(expiration, str):
        data["expirationDateTime"] = expiration
    else:
        data.pop("expirationDateTime", None)
    _served(ex, data, f"{CONSENTS}/consents/{consent_id}", status=201)
    return Injection("renewed", "status", "422 DEPENDE_MULTIPLA_ALCADA replaced by 201")


CATALOGUE: list[Defect] = [
    Defect("missing-required-field", "contract", "A required field is removed from the body.",
           _missing_required_applies, _missing_required, routes=frozenset(REQUIRED_FIELDS)),
    Defect("invalid-format", "contract", "An amount or date-time breaks its pattern.",
           _invalid_format_applies, _invalid_format, routes=DATA_ROUTES),
    Defect("missing-interaction-id", "contract", "The x-fapi-interaction-id response header is dropped.",
           _missing_interaction_id_applies, _missing_interaction_id, routes=DATA_ROUTES),
    Defect("undeclared-field", "contract",
           "A field the specification does not declare is added (no schema sets additionalProperties: false).",
           _undeclared_field_applies, _undeclared_field, routes=DATA_ROUTES),
    Defect("inconsistent-balance", "business", "availableAmount no longer equals the signed sum of completed transactions.",
           _inconsistent_balance_applies, _inconsistent_balance, routes=frozenset({"accounts.balances"})),
    Defect("broken-pagination", "business", "A page repeats an item, loses its next link or misreports totalRecords.",
           lambda ex: bool(_pagination_variants(ex)), _broken_pagination, routes=frozenset(PAGINATED_ROUTES)),
    Defect("consent-not-enforced", "business", "An expired, revoked or unauthorised consent is served data instead of a 401.",
           _consent_not_enforced_applies, _consent_not_enforced, default_rate=0.5, routes=frozenset(ACCOUNT_ROUTES)),
    Defect("transaction-outside-window", "business", "A transaction is dated outside the requested booking window.",
           _outside_window_applies, _outside_window, routes=frozenset(TRANSACTION_ROUTES)),
    # Appended, so the classes above keep their bands of the draw (selection.py).
    Defect("broken-extension-history", "business",
           "The renewal history is out of order or a previousExpirationDateTime does not chain.",
           lambda ex: bool(_history_variants(ex)), _broken_history, routes=frozenset({"consents.extensions"})),
    Defect("extension-not-reflected", "business",
           "A renewed consent is read with the expiration from before its last renewal.",
           _not_reflected_applies, _not_reflected, routes=frozenset({"consents.read"})),
    # The consent rules (decision 53): they apply only to responses the earlier walk never had
    # (a refusal of the groups, a trimmed grant, a pending account, a renewal refused for
    # multiple approvers), so the draws of the earlier classes stay as they were. Their rate is
    # higher than the others': they apply to few exchanges of the walk.
    Defect("permission-rule-ignored", "business",
           "A consent request the permission groups refuse (422) is created instead.",
           _group_refusal, _rule_ignored, default_rate=0.2, routes=frozenset({"consents.create"})),
    Defect("wrong-permission-error", "business",
           "A refusal of the permission groups carries another code than the rule that applies.",
           _group_refusal, _wrong_error, default_rate=0.2, routes=frozenset({"consents.create"})),
    Defect("permissions-not-trimmed", "business",
           "A created consent grants a product not offered, or drops a grouped product that must be kept.",
           lambda ex: bool(_trim_variants(ex)), _not_trimmed, default_rate=0.2, routes=frozenset({"consents.create"})),
    Defect("pending-resource-served", "business",
           "An account still pending multiple approvals is served instead of a 403.",
           _pending_applies, _pending_served, default_rate=0.2,
           routes=frozenset({"accounts.detail", "accounts.balances"})),
    Defect("multiple-approval-ignored", "business",
           "The renewal of a consent with multiple approvers is done instead of a 422 DEPENDE_MULTIPLA_ALCADA.",
           _approvals_applies, _approvals_ignored, default_rate=0.2, routes=frozenset({"consents.extend"})),
]
# The Payments API's classes (decision 56), after the data classes: the draw walks the catalogue
# in order, so the data classes keep their draws. Imported here, at the end, because they are
# built from this module's Exchange, Injection and Defect.
from .payment_defects import PAYMENT_CATALOGUE  # noqa: E402

CATALOGUE += PAYMENT_CATALOGUE
BY_ID = {d.id: d for d in CATALOGUE}
