"""The OpenID conformance suite's configuration for the Open Finance Brasil plan against our
Keycloak, with the browser automation that logs the test users in.

Plan and variant as Keycloak's OAuth SIG runs it for FAPI-BR v2 (kc-sig-fapi,
conformance-tests-env/conformance-suite/fapi-conformance-suite-configs/of-br-fapi1-advanced,
Apache-2.0): fapi1-advanced-final-test-plan, private_key_jwt, openbanking_brazil, PAR, plain
response mode. The per-module browser overrides are theirs, with Keycloak's URLs replaced by ours.
"""

import json
from pathlib import Path

from . import realm

PLAN = "fapi1-advanced-final-test-plan"
# The plan's two flavours: the accounts (the Accounts API as the resource) and the payments
# (`payments` in the clients' scope: signed payment consents and Pix payments as the resource,
# their signed responses checked against the transmitter's keys in the Directory's keystore).
FLAVOURS = ("accounts", "payments")
PAYMENTS = "/open-banking/payments/v5"
# The transmitter's stand-in of the Directory's keystore (`<base><organisationId>/application.jwks`).
KEYSTORE = "http://transmitter.ofb.svc/mock/keystore/"
CREDITOR_ACCOUNT = {"ispb": "12345678", "issuer": "1774", "number": "1234567890", "accountType": "CACC"}
INITIATOR = "12345678000195"
# One real (1.00) per module: the suite makes about seventy payments a run.
AMOUNT = "1.00"
VARIANT = {"client_auth_type": "private_key_jwt", "fapi_profile": "openbanking_brazil",
           "fapi_auth_request_method": "pushed", "fapi_response_mode": "plain_response"}


PAR_401 = ("Keycloak 26.8.2 answers a client assertion it rejects at the PAR endpoint with 401 and "
           "error invalid_request; RFC 6749 5.2 wants 400 for invalid_request (401 only for invalid_client)")
AUD_ARRAY = ("Keycloak 26.8.2 accepts only the issuer as the audience of a client assertion (its fix of "
             "CVE-2025-27370, since 26.2); the suite still expects an array to be accepted. Keycloak's "
             "OAuth SIG turns the check off to pass; the realm keeps it on")
TYP = ("Keycloak 26.8.2 puts typ (\"ID\") in every id_token, and the suite warns on any claim it did not "
       "ask for. The claims of profile and email, which it warned on too, are only sent when asked for "
       "(the realm's optional client scopes)")
# Outcomes of the clean baseline that are expected, with the conditions that must be the only
# failures (or warnings) of the module and why. Anything else that does not pass is unexpected.
KNOWN = {
    "fapi1-advanced-final": ({"EnsureIdTokenDoesNotContainNonRequestedClaims"}, TYP),
    **{f"fapi1-advanced-final-par-ensure-client-assertion-with-{case}-fails":
       ({"CheckParEndpointHttpStatusIs400Allowing401ForInvalidClientError"}, PAR_401)
       for case in ("wrong-aud", "wrong-iss", "wrong-sub", "invalid-signature")},
    "fapi1-advanced-final-test-array-as-audience-for-client-JWT-assertion":
        ({"CheckPAREndpointResponse201WithNoError"}, AUD_ARRAY),
}


KEYSTORE_NOTE = ("With payments in the scope the suite checks that directory.keystore is the Brazilian sandbox "
                 "Directory's (FAPIBrazilCheckDirectoryKeystore, a certification rule, not a requirement of the "
                 "server); ours is the transmitter's stand-in, which the rest of the module uses to verify the "
                 "signed responses")
# The payments flavour's own expected outcomes, measured on its clean baseline (2026-11-30): the
# accounts flavour's, and the keystore check in the module that makes it.
KNOWN_PAYMENTS: dict[str, tuple[set[str], str]] = {
    "fapi1-advanced-final": ({"EnsureIdTokenDoesNotContainNonRequestedClaims", "FAPIBrazilCheckDirectoryKeystore"},
                             f"{TYP}. {KEYSTORE_NOTE}"),
}


def known(flavour: str) -> dict[str, tuple[set[str], str]]:
    """The expected outcomes of the clean baseline of a flavour of the plan."""
    return {**KNOWN, **KNOWN_PAYMENTS} if flavour == "payments" else KNOWN


def plan_name(modules: list[str] | None = None) -> str:
    name = PLAN + "".join(f"[{k}={v}]" for k, v in VARIANT.items())
    return name + (":" + ",".join(modules) if modules else "")


def _login(user: str, password: str, *, accept: bool, auth: str, suite_base: str) -> list[dict]:
    actions = f"{auth.rsplit('/protocol/', 1)[0]}/login-actions"
    return [{
        "match": f"{auth}*",
        "tasks": [
            {"task": "Initial login", "match": f"{actions}/authenticate*", "optional": accept,
             # On a second authentication in the same session Keycloak shows the user name read-only
             # and asks only for the password, so the user name is optional.
             "commands": [["text", "id", "username", user, "optional"], ["text", "id", "password", password],
                          ["click", "name", "login"]]},
            {"task": "Authorize client", "match": f"{actions}/required-action*", "optional": accept,
             "commands": [["click", "name", "accept" if accept else "cancel"]]},
            {"task": "Verify complete", "match": f"{suite_base}/test/a/{realm.ALIAS}/callback*",
             "commands": [["wait", "id", "submission_complete", 10]]},
        ],
    }]


def _error_page(auth: str, xpath: str, task: str = "Verify complete") -> list[dict]:
    return [{"match": f"{auth}*", "tasks": [{"task": task, "match": f"{auth}*",
                                              "commands": [["wait", "xpath", xpath, 10]]}]}]


def _first(visit: list[dict]) -> list[dict]:
    """Only the first visit of the authorisation endpoint (the suite's match-limit)."""
    return [{**entry, "match-limit": 1} for entry in visit]


def _open_only(auth: str) -> list[dict]:
    """Loads the login page and stops there, without logging in."""
    return [{"match": f"{auth}*", "tasks": [{"task": "Open the login page only", "match": "*",
                                              "commands": [["wait", "id", "username", 10]]}]}]


def payment_consent(cpf: str) -> dict:
    """The payment consent the suite signs and sends (Payments API 5.0.0, an immediate Pix; the
    suite sets `payment.date` to today in Brasília)."""
    return {"data": {
        "loggedUser": {"document": {"identification": cpf, "rel": "CPF"}},
        "creditor": {"personType": "PESSOA_NATURAL", "cpfCnpj": "58764789000", "name": "Marco Antonio de Brito"},
        "payment": {"type": "PIX", "currency": "BRL", "amount": AMOUNT,
                    "details": {"localInstrument": "MANU", "creditorAccount": dict(CREDITOR_ACCOUNT)}},
    }}


def pix_payment() -> dict:
    """The Pix the suite signs and sends under the consent (it adds the endToEndId)."""
    return {"data": [{"localInstrument": "MANU", "payment": {"amount": AMOUNT, "currency": "BRL"},
                      "creditorAccount": dict(CREDITOR_ACCOUNT), "cnpjInitiator": INITIATOR}]}


def build(manifest: dict, pki_dir: Path, *, issuer: str, suite_base: str, resource_base: str,
          cpf: str, flavour: str = "accounts") -> dict:
    """The plan's configuration. `flavour` payments: the payer (realm.PAYER) logs in, the clients
    ask for `payments`, the resource is the Pix initiation."""
    if flavour not in FLAVOURS:
        raise ValueError(f"unknown flavour {flavour}")
    payments = flavour == "payments"
    auth = f"{issuer}/protocol/openid-connect/auth"
    users = list(realm.USERS.items())
    invalid_request = _error_page(auth, "//p[text()='Invalid Request']")
    login = _login(*(realm.PAYER if payments else users[0]), accept=True, auth=auth, suite_base=suite_base)
    scope = "openid payments" if payments else "openid accounts"

    def client(name: str) -> dict:
        entry = manifest["clients"][name]
        jwks = json.loads((pki_dir / entry["jwks"]).read_text())
        out = {"client_id": entry["client_id"], "scope": scope, "jwks": jwks}
        if payments:
            # The organisation's signing keys (private), which sign the payment messages: the
            # client's `-sig` key, the one the Directory's stand-in publishes for its organisation.
            out["org_jwks"] = {"keys": [k for k in jwks["keys"] if k.get("use") == "sig"]}
        return out

    def mtls(name: str) -> dict:
        entry = manifest["clients"][name]
        return {"cert": (pki_dir / entry["cert"]).read_text(), "key": (pki_dir / entry["key"]).read_text(),
                "ca": (pki_dir / manifest["ca"]).read_text()}

    return {
        "alias": realm.ALIAS,
        "description": "FAPI-BR v2.2.0: the transmitter's Keycloak (PAR, private_key_jwt, PS256)"
                       + (", the payments flavour" if payments else ""),
        "server": {"discoveryUrl": f"{issuer}/.well-known/openid-configuration"},
        "client": client("client1"),
        "client2": client("client2"),
        "mtls": mtls("client1"),
        "mtls2": mtls("client2"),
        "resource": {
            "resourceUrl": f"{resource_base}/open-banking/accounts/v2/accounts",
            "consentUrl": f"{resource_base}/open-banking/consents/v3/consents",
            "brazilCpf": cpf,
        } if not payments else {
            "resourceUrl": f"{resource_base}{PAYMENTS}/pix/payments",
            "consentUrl": f"{resource_base}{PAYMENTS}/consents",
            "brazilCpf": realm.PAYER_CPF,
            "brazilOrganizationId": manifest["resource_server"]["organisation_id"],
            "brazilPaymentConsent": payment_consent(realm.PAYER_CPF),
            "brazilPixPayment": pix_payment(),
        },
        **({"directory": {"keystore": KEYSTORE}} if payments else {}),
        "consent": {"productType": "personal"},
        "browser": login,
        "override": {
            "fapi1-advanced-final-user-rejects-authentication":
                {"browser": _login(*users[1], accept=False, auth=auth, suite_base=suite_base)},
            "fapi1-advanced-final-ensure-registered-redirect-uri":
                {"browser": _error_page(auth, "//p[text()='Invalid parameter: redirect_uri']")},
            "fapi1-advanced-final-ensure-matching-key-in-authorization-request":
                {"browser": _error_page(auth, "//*", "Expect an immediate redirect back with an error")},
            "fapi1-advanced-final-ensure-authorization-request-without-request-object-fails":
                {"browser": invalid_request},
            "fapi1-advanced-final-ensure-redirect-uri-in-authorization-request":
                {"browser": _error_page(auth, "//*", "Expect the redirect uri mismatch page")},
            "fapi1-advanced-final-ensure-signed-request-object-with-RS256-fails": {"browser": invalid_request},
            "fapi1-advanced-final-ensure-request-object-with-invalid-signature-fails": {"browser": invalid_request},
            "fapi1-advanced-final-ensure-request-object-signature-algorithm-is-not-none": {"browser": invalid_request},
            # The first use of a request_uri logs in; its reuse must end on an error page.
            "fapi1-advanced-final-par-attempt-reuse-request_uri":
                {"browser": _first(login) + invalid_request},
            # The page is only opened with the request_uri, then the same request_uri logs in.
            "fapi1-advanced-final-par-ensure-reused-request-uri-prior-to-auth-completion-succeeds":
                {"browser": _first(_open_only(auth)) + login},
            "fapi1-advanced-final-par-attempt-to-use-expired-request_uri": {"browser": invalid_request},
            "fapi1-advanced-final-par-attempt-to-use-request_uri-for-different-client": {"browser": invalid_request},
        },
    }
