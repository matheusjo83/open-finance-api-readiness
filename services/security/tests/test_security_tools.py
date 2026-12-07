"""The PKI, the realm against FAPI-BR v2.2.0 and the conformance suite's plan configuration."""

import json
import re

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives import hashes
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from security_tools import institutions, pki, providers, realm, suite
from security_tools.__main__ import CPF, ISSUER, RESOURCE_BASE, SUITE_BASE, render

SUITE = "https://conformance.security.svc"


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    out = tmp_path_factory.mktemp("security")
    render(out)
    return out, json.loads((out / "pki/manifest.json").read_text())


def cert(path):
    return x509.load_pem_x509_certificate(path.read_bytes())


def test_every_certificate_is_signed_by_the_ca(built):
    out, manifest = built
    ca = cert(out / "pki/ca.pem")
    names = ([s["cert"] for s in manifest["servers"].values()] + [c["cert"] for c in manifest["clients"].values()]
             + [manifest["resource_server"]["cert"]])
    for name in names:
        c = cert(out / "pki" / name)
        c.verify_directly_issued_by(ca)
        assert c.not_valid_after_utc > c.not_valid_before_utc


def test_server_certificates_name_the_in_cluster_services(built):
    out, manifest = built
    for server, entry in manifest["servers"].items():
        san = cert(out / "pki" / entry["cert"]).extensions.get_extension_for_class(x509.SubjectAlternativeName)
        assert f"{server}.security.svc" in san.value.get_values_for_type(x509.DNSName)


def test_client_certificates_carry_the_organisation_and_software_ids(built):
    out, manifest = built
    for entry in manifest["clients"].values():
        c = cert(out / "pki" / entry["cert"])
        assert c.subject.get_attributes_for_oid(NameOID.ORGANIZATIONAL_UNIT_NAME)[0].value == entry["organisation_id"]
        assert c.subject.get_attributes_for_oid(NameOID.USER_ID)[0].value == entry["software_id"]
        eku = c.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
        assert ExtendedKeyUsageOID.CLIENT_AUTH in eku


def test_the_clients_differ_in_every_key(built):
    # The suite's ensure-matching-key-in-authorization-request needs two different keys; the
    # walk is a receiver of its own.
    out, manifest = built
    keys = [{k["n"] for k in json.loads((out / "pki" / c["jwks"]).read_text())["keys"]}
            for c in manifest["clients"].values()]
    assert len(keys) == 4 and all(a.isdisjoint(b) for i, a in enumerate(keys) for b in keys[i + 1:])
    assert len({c["organisation_id"] for c in manifest["clients"].values()}) == 4


def test_the_walk_has_its_redirect_and_secrets(built):
    out, manifest = built
    walker = next(c for c in realm_of(built)["clients"] if c["clientId"] == "ofar-walker")
    assert realm.WALK_REDIRECT in walker["redirectUris"]
    for name in ("keycloak-admin-password", "walker-user-password"):
        assert len((out / name).read_text()) >= 24


def test_public_jwks_have_no_private_part_and_match_the_private_ones(built):
    out, manifest = built
    for entry in manifest["clients"].values():
        private = json.loads((out / "pki" / entry["jwks"]).read_text())["keys"]
        public = entry["public_jwks"]["keys"]
        assert [{k: v for k, v in p.items() if k in ("kty", "kid", "use", "alg", "n", "e")} for p in private] == public
        assert all("d" not in k for k in public)
        assert {(k["use"], k["alg"]) for k in public} == {("sig", "PS256"), ("enc", "RSA-OAEP")}


def test_a_signing_key_signs_and_verifies(built):
    out, manifest = built
    entry = manifest["clients"]["client1"]
    key = json.loads((out / "pki" / entry["jwks"]).read_text())["keys"][0]

    def number(s):
        import base64
        return int.from_bytes(base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)), "big")

    from cryptography.hazmat.primitives.asymmetric import rsa
    pub = rsa.RSAPublicNumbers(number(key["e"]), number(key["n"]))
    priv = rsa.RSAPrivateNumbers(number(key["p"]), number(key["q"]), number(key["d"]), number(key["dp"]),
                                 number(key["dq"]), number(key["qi"]), pub).private_key()
    pss = padding.PSS(padding.MGF1(hashes.SHA256()), 32)
    pub.public_key().verify(priv.sign(b"x", pss, hashes.SHA256()), b"x", pss, hashes.SHA256())


def test_the_directory_publishes_every_organisations_signing_key(built):
    """The Directory's stand-in of the Payments API's signed messages (decision 54): the clients'
    -sig keys and every institution's own (decision 65), public only, by organisationId."""
    out, manifest = built
    directory = json.loads((out / "pki" / manifest["directory"]).read_text())
    expected = ({c["organisation_id"] for c in manifest["clients"].values()}
                | {i["organisation_id"] for i in manifest["institutions"].values()})
    assert set(directory) == expected
    for entry in manifest["clients"].values():
        assert directory[entry["organisation_id"]]["keys"] == [k for k in entry["public_jwks"]["keys"] if k["use"] == "sig"]
    for rs in manifest["institutions"].values():
        signing = json.loads((out / "pki" / rs["signing"]).read_text())
        assert signing["organisation_id"] == rs["organisation_id"]
        public = [{k: v for k, v in key.items() if k in ("kty", "kid", "use", "alg", "n", "e")} for key in signing["keys"]]
        assert directory[rs["organisation_id"]]["keys"] == public and "d" in signing["keys"][0]
    assert all("d" not in k for keys in directory.values() for k in keys["keys"])


def test_each_institution_has_its_own_keys_and_gateway(built):
    """The first keeps v3's names and organisationId (the security layer's target); every one has
    its own introspection client, signing key and gateway certificate (decision 65)."""
    out, manifest = built
    first, *others = institutions.load()
    assert manifest["resource_server"] == manifest["institutions"][first.slug]
    assert first.organisation_id == pki.Client("transmitter").organisation_id and first.gateway == "gateway"
    entries = [manifest["institutions"][i.slug] for i in [first, *others]]
    assert len({e["organisation_id"] for e in entries}) == len({e["cert"] for e in entries}) == len(entries)
    keys = [json.loads((out / "pki" / e["signing"]).read_text())["keys"][0]["n"] for e in entries]
    assert len(set(keys)) == len(keys)
    for i in others:
        names = cert(out / "pki" / manifest["servers"][i.gateway]["cert"]).extensions.get_extension_for_class(
            x509.SubjectAlternativeName).value.get_values_for_type(x509.DNSName)
        assert f"gateway-{i.slug}.security.svc" in names and i.realm == f"ofb-{i.slug}"
        assert manifest["institutions"][i.slug]["client_id"] == f"ofar-transmitter-{i.slug}"


def test_the_pki_is_kept_when_rendered_again(built, tmp_path):
    out, manifest = built
    before = (out / "pki/client1.pem").read_bytes()
    render(out)
    assert (out / "pki/client1.pem").read_bytes() == before


def test_a_kept_pki_without_the_resource_server_is_made_again(built, tmp_path):
    out, manifest = built
    old = {k: v for k, v in manifest.items() if k != "resource_server"}
    (tmp_path / "pki").mkdir()
    (tmp_path / "pki/manifest.json").write_text(json.dumps(old))
    render(tmp_path)
    assert pki.current(json.loads((tmp_path / "pki/manifest.json").read_text()))


def test_the_resource_server_has_a_client_certificate_and_a_signing_key(built):
    out, manifest = built
    entry = manifest["resource_server"]
    eku = cert(out / "pki" / entry["cert"]).extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert ExtendedKeyUsageOID.CLIENT_AUTH in eku
    keys = json.loads((out / "pki" / entry["jwks"]).read_text())["keys"]
    assert [(k["use"], k["alg"]) for k in keys] == [("sig", "PS256")] and "d" in keys[0]
    assert all("d" not in k for k in entry["public_jwks"]["keys"])


def realm_of(built):
    return realm.build(built[1], SUITE, CPF)


def receivers(r):
    return [c for c in r["clients"] if c["clientId"] != "ofar-transmitter"]


def test_every_client_follows_fapi_br(built):
    r = realm_of(built)
    assert len(receivers(r)) == 4
    for c in receivers(r):
        a = c["attributes"]
        assert c["clientAuthenticatorType"] == "client-jwt"                  # private_key_jwt (5.1 item 2)
        assert a["require.pushed.authorization.requests"] == "true"         # PAR (5.1 item 3)
        assert a["pkce.code.challenge.method"] == "S256"                     # PKCE (5.1 item 18)
        assert a["tls.client.certificate.bound.access.tokens"] == "true"
        for key in ("token.endpoint.auth.signing.alg", "request.object.signature.alg",
                    "access.token.signed.response.alg", "id.token.signed.response.alg"):
            assert a[key] == "PS256"                                         # JWS: PS256 (6.2)
        assert (a["id.token.encrypted.response.alg"], a["id.token.encrypted.response.enc"]) == ("RSA-OAEP", "A256GCM")  # 5.1.1, 6.3
        assert json.loads(a["acr.loa.map"]) == {realm.LOA2: "1"}             # loa2 (5.1 item 6)
        assert c["implicitFlowEnabled"]                                      # code id_token (5.1 item 12)
        assert "consent" in c["optionalClientScopes"]
        # No customer data in the id_token unless asked for.
        assert not {"profile", "email"} & set(c["defaultClientScopes"])
        assert all(u.startswith(f"{SUITE}/test/a/{realm.ALIAS}/callback") or u == realm.WALK_REDIRECT
                   for u in c["redirectUris"])
        jwks = json.loads(a["jwks.string"])["keys"]
        assert jwks and all("d" not in k for k in jwks)
    # Only the probes' client lives shorter than the realm's tokens (its own fixture).
    lifespans = {c["clientId"]: c["attributes"].get("access.token.lifespan") for c in receivers(r)}
    assert lifespans == {"ofar-client1": None, "ofar-client2": None, "ofar-walker": None,
                         realm.PROBE_CLIENT: str(realm.PROBE_TOKEN_SECONDS)}


def test_the_realm_follows_fapi_br(built):
    r = realm_of(built)
    assert 300 <= r["accessTokenLifespan"] <= 900                            # 5.1 item 11
    assert int(r["attributes"]["parRequestUriLifespan"]) >= 120              # 5.1 item 16
    assert r["revokeRefreshToken"] is False                                  # no rotation (5.1 item 13)
    # Refresh tokens end with the user session: it lasts at least a consent (8.1 item 11).
    assert r["ssoSessionIdleTimeout"] >= 365 * 24 * 3600 and r["ssoSessionMaxLifespan"] >= 365 * 24 * 3600
    profile = r["clientProfiles"]["profiles"][0]
    assert {e["executor"] for e in profile["executors"]} == {"pkce-enforcer", "suppress-refresh-token-rotation"}
    policy = r["clientPolicies"]["policies"][0]
    assert policy["enabled"] and policy["profiles"] == ["fapi-1-advanced", profile["name"]]
    consent = next(s for s in r["clientScopes"] if s["name"] == "consent")
    assert consent["attributes"]["is.parameterized.scope"] == "true"         # consent:<id> (section 7)
    names = {s["name"] for s in r["clientScopes"]}
    assert {"basic", "acr", "profile"} <= names       # Keycloak's own defaults kept
    assert set(realm.PRODUCT_SCOPES) <= names                                # 5.1 item 23


def test_the_consent_scope_approves_the_consent_at_the_transmitter(built, tmp_path):
    r = realm_of(built)
    consent = next(s for s in r["clientScopes"] if s["name"] == "consent")
    (mapper,) = consent["protocolMappers"]
    assert mapper["protocolMapper"] == providers.MAPPER_ID == "script-authorise-consent.js"
    # On the access token only: the suite checks the id_token for claims it did not ask for.
    assert mapper["config"]["access.token.claim"] == "true" and mapper["config"]["id.token.claim"] == "false"
    cpfs = {u["username"]: u["attributes"]["cpf"] for u in r["users"]}
    assert cpfs == {**{u: [CPF] for u in realm.USERS}, realm.PAYER[0]: [realm.PAYER_CPF]}
    import zipfile
    jar = zipfile.ZipFile(providers.build(tmp_path))
    descriptor = json.loads(jar.read("META-INF/keycloak-scripts.json"))
    assert descriptor["mappers"][0]["fileName"] == providers.FILE_NAME
    script = jar.read(providers.FILE_NAME).decode()
    assert "/mock/consents/" in script and "getServiceAccountClientLink" in script
    # The same script gives the same jar (the pod rolls only on a change).
    assert providers.build(tmp_path).read_bytes() == providers.build(tmp_path).read_bytes()


def test_the_resource_server_only_introspects(built):
    r = realm_of(built)
    assert built[1]["resource_server"]["client_id"] == realm.RESOURCE_SERVER_CLIENT
    rs = next(c for c in r["clients"] if c["clientId"] == realm.RESOURCE_SERVER_CLIENT)
    # Every receiver's access tokens name the transmitter as audience (Keycloak introspects them
    # only for a client in it), and their id_tokens do not.
    for c in receivers(r):
        (aud,) = c["protocolMappers"]
        assert aud["config"]["included.client.audience"] == realm.RESOURCE_SERVER_CLIENT
        assert (aud["config"]["access.token.claim"], aud["config"]["id.token.claim"]) == ("true", "false")
    assert rs["clientAuthenticatorType"] == "client-jwt"
    assert not any(rs[k] for k in ("standardFlowEnabled", "implicitFlowEnabled", "directAccessGrantsEnabled",
                                   "serviceAccountsEnabled", "publicClient"))


def test_the_suite_plan_is_the_open_finance_one():
    assert suite.plan_name() == ("fapi1-advanced-final-test-plan[client_auth_type=private_key_jwt]"
                                 "[fapi_profile=openbanking_brazil][fapi_auth_request_method=pushed]"
                                 "[fapi_response_mode=plain_response]")


def test_the_suite_configuration_points_at_our_services(built):
    out, manifest = built
    plan = json.loads((out / "plan.json").read_text())
    assert plan["alias"] == realm.ALIAS
    assert plan["server"]["discoveryUrl"] == f"{ISSUER}/.well-known/openid-configuration"
    assert plan["resource"]["consentUrl"].startswith(RESOURCE_BASE)
    for client, mtls, name in (("client", "mtls", "client1"), ("client2", "mtls2", "client2")):
        entry = manifest["clients"][name]
        assert plan[client]["client_id"] == entry["client_id"]
        assert all("d" in k for k in plan[client]["jwks"]["keys"])
        assert plan[mtls]["cert"] == (out / "pki" / entry["cert"]).read_text()
    login = plan["browser"][0]
    assert login["match"].startswith(f"{ISSUER}/protocol/openid-connect/auth")
    assert login["tasks"][-1]["match"].startswith(f"{SUITE_BASE}/test/a/{realm.ALIAS}/callback")
    rejects = plan["override"]["fapi1-advanced-final-user-rejects-authentication"]["browser"][0]["tasks"]
    assert rejects[1]["commands"] == [["click", "name", "cancel"]]
    users = [t["commands"][0][3] for t in (login["tasks"][0], rejects[0])]
    assert users == list(realm.USERS)


def browser_log(*, filled=False, completed=True, at_callback=False):
    log = [{"result": "REVIEW", "src": "ExpectInvalidRequestUriErrorPage", "upload": "ph1"},
           {"src": "WebRunner", "msg": "Scripted browser HTTP response", "response_status_code": 302,
            "response_content": ""},
           {"src": "WebRunner", "msg": "Scripted browser HTTP response", "response_status_code": 400,
            "response_status_text": "Bad Request",
            "response_content": "<html><head><style>p{}</style><script>x()</script></head>"
                                "<body><h1>We are sorry...</h1><p>Invalid Request</p></body></html>"}]
    if completed:
        url = ("https://conformance.security.svc/test/a/ofar/callback#state=x" if at_callback
               else "https://keycloak.security.svc/realms/ofb/protocol/openid-connect/auth?client_id=c"
                    "&redirect_uri=https://conformance.security.svc/test/a/ofar/callback")
        log.append({"src": "WebRunner", "msg": "Completed processing of webpage", "url": url})
    if filled:
        log.append({"upload": "ph1", "img": "data:image/png;base64,AA=="})
    return log


def test_evidence_waits_for_the_browser_and_takes_its_last_response():
    from security_tools import evidence
    [(placeholder, response)] = evidence.pending(browser_log())
    assert placeholder == "ph1" and response["response_status_code"] == 400
    assert evidence.visible_text(response["response_content"]) == "We are sorry... Invalid Request"
    assert evidence.pending(browser_log(completed=False)) == []   # the browser is still on the page
    assert evidence.pending(browser_log(filled=True)) == []       # already filled
    # Back at the suite's callback: the server accepted the request, there is no error page.
    assert evidence.pending(browser_log(at_callback=True)) == []


def test_evidence_skips_a_first_visit_that_ended_at_the_callback():
    # Reuse of a request_uri: the first visit logs in and ends at the callback, the second ends
    # on the server's error page; the evidence is the second one's response.
    from security_tools import evidence
    log = browser_log(completed=False)
    log.insert(1, {"src": "WebRunner", "msg": "Completed processing of webpage",
                   "url": "https://conformance.security.svc/test/a/ofar/callback#state=x"})
    log.append({"src": "WebRunner", "msg": "Completed processing of webpage",
                "url": "https://keycloak.security.svc/realms/ofb/protocol/openid-connect/auth?x"})
    [(_, response)] = evidence.pending(log)
    assert response["response_status_code"] == 400


def test_evidence_waits_past_a_page_the_server_answered_with_success():
    # A long nonce, a request_uri used again before the first login completed: the server may
    # accept the request and show its login page (200). The browser logs in and goes on; filling
    # the placeholder there would end the module and the callback would interrupt it.
    from security_tools import evidence
    login = {"src": "WebRunner", "msg": "Scripted browser HTTP response", "response_status_code": 200,
             "response_content": "<html><body>Sign in to your account</body></html>"}
    on_server = {"src": "WebRunner", "msg": "Completed processing of webpage",
                 "url": "https://keycloak.security.svc/realms/ofb/protocol/openid-connect/auth?x"}
    log = [{"result": "REVIEW", "src": "ExpectLoginPage", "upload": "ph1"}, login, on_server]
    assert evidence.pending(log) == []
    # Then on to the callback: still nothing to show.
    assert evidence.pending(log + [{"src": "WebRunner", "msg": "Completed processing of webpage",
                                    "url": "https://conformance.security.svc/test/a/ofar/callback#state=x"}]) == []
    # Or on to an error page after the login page: that one is the evidence.
    error = {"src": "WebRunner", "msg": "Scripted browser HTTP response", "response_status_code": 400,
             "response_content": "<html><body>Invalid Request</body></html>"}
    [(_, response)] = evidence.pending(log + [error, on_server])
    assert response is error


def test_evidence_is_a_png_that_says_it_is_not_a_screenshot():
    import base64, io
    from PIL import Image
    from security_tools import evidence
    uri = evidence.render([evidence.HEADER, "HTTP 400", "x" * 300])
    assert uri.startswith("data:image/png;base64,")
    image = Image.open(io.BytesIO(base64.b64decode(uri.split(",", 1)[1])))
    assert image.format == "PNG" and image.height > 16 * 4   # the long line wrapped
    assert evidence.HEADER.startswith("Not a screenshot")


def test_results_take_the_plan_id():
    from security_tools import results
    assert results.plan_id("x\nCreated test plan, new id: ab12CD\nCreated test plan, new id: Zz9\n") == "Zz9"
    assert results.plan_id("nothing") is None


def record(module, status="FINISHED", result="PASSED", failures=(), warnings=()):
    return {"module": module, "status": status, "result": result,
            "failures": [{"condition": c} for c in failures], "warnings": [{"condition": c} for c in warnings]}


def test_outcomes_against_the_known_failures():
    from security_tools import results
    known = {"m": ({"A"}, "why")}
    assert results.outcome(record("x"), known) == "passed"
    assert results.outcome(record("x", result="SKIPPED"), known) == "skipped"
    assert results.outcome(record("x", result="REVIEW"), known) == "review"
    assert results.outcome(record("m", result="FAILED", failures=["A"]), known) == "known"
    assert results.outcome(record("m", status="INTERRUPTED", result="FAILED", failures=["A"]), known) == "known"
    assert results.outcome(record("m", result="WARNING", warnings=["A"]), known) == "known"
    # Another condition, another module, or nothing to show for it: unexpected.
    assert results.outcome(record("m", result="FAILED", failures=["A", "B"]), known) == "unexpected"
    assert results.outcome(record("x", result="FAILED", failures=["A"]), known) == "unexpected"
    assert results.outcome(record("m", status="INTERRUPTED", result=None), known) == "unexpected"
    assert results.outcome(record("m", result="REVIEW", failures=["A"]), known) == "known"
    # A warning in a module that passed does not count.
    assert results.outcome(record("x", warnings=["B"]), known) == "passed"


def test_summary_lists_what_breaks_the_gate():
    from security_tools import results
    rs = results.judge([record("a"), record("b", result="REVIEW"), record("c", result="FAILED", failures=["Z"])], {})
    s = results.summary(rs)
    assert s["unexpected"] == ["c"] and s["review"] == ["b"] and s["by_outcome"]["passed"] == 1


def test_every_known_failure_names_its_conditions_and_reason():
    from security_tools import suite
    # Stage 2: the transmitter refuses unbound and revoked tokens, so only Keycloak's own remain.
    assert len(suite.KNOWN) == 6
    for module, (conditions, reason) in suite.KNOWN.items():
        assert module.startswith("fapi1-advanced-final") and conditions and len(reason) > 40


def test_each_variant_breaks_its_requirement_and_nothing_else(built):
    from security_tools import variants
    clean = realm_of(built)
    before = json.dumps(clean, sort_keys=True)
    for v in variants.VARIANTS.values():
        patched, flags = variants.apply(clean, v.id)
        assert json.dumps(clean, sort_keys=True) == before, f"{v.id} changed the clean realm"
        assert v.layer in (variants.AS, variants.RS) and v.requirement and v.description
        if v.layer == variants.RS:
            assert patched == clean and flags == v.transmitter
            continue
        assert patched != clean and flags == ""
    get = lambda r, name: next(c for c in r["clients"] if c["clientId"] == name)  # noqa: E731
    attrs = lambda vid: get(variants.apply(clean, vid)[0], "ofar-client1")["attributes"]  # noqa: E731
    assert attrs("par-optional")["require.pushed.authorization.requests"] == "false"
    assert "pkce.code.challenge.method" not in attrs("pkce-optional")
    assert attrs("id-token-rs256")["id.token.signed.response.alg"] == "RS256"
    assert "id.token.encrypted.response.alg" not in attrs("id-token-unencrypted")
    assert variants.apply(clean, "long-access-token")[0]["accessTokenLifespan"] == 1800
    assert variants.apply(clean, "request-uri-60s")[0]["attributes"]["parRequestUriLifespan"] == "60"
    rotation = variants.apply(clean, "refresh-rotation")[0]
    assert rotation["revokeRefreshToken"] is True
    assert "suppress-refresh-token-rotation" not in {e["executor"] for e in rotation["clientProfiles"]["profiles"][0]["executors"]}
    # The resource server's client is never patched.
    for vid in variants.VARIANTS:
        assert get(variants.apply(clean, vid)[0], realm.RESOURCE_SERVER_CLIENT) == get(clean, realm.RESOURCE_SERVER_CLIENT)


def test_a_variant_is_rendered_and_labelled(tmp_path, built):
    import shutil
    shutil.copytree(built[0] / "pki", tmp_path / "pki")
    render(tmp_path, "foreign-consent")
    assert (tmp_path / "transmitter-defects").read_text() == "foreign-consent"
    assert (tmp_path / "variant").read_text() == "foreign-consent"
    render(tmp_path)
    assert (tmp_path / "transmitter-defects").read_text() == "" and (tmp_path / "variant").read_text() == ""


def conformance_line(variant, unexpected=(), noise=(), conditions=()):
    return "CONFORMANCE " + json.dumps({"variant": variant, "unexpected": list(unexpected), "noise": list(noise),
                                        "unexpected_conditions": list(conditions)})


def probes_line(variant, failed=(), error=()):
    from security_tools import probes
    return "PROBES " + json.dumps({"variant": variant, "probes": [
        {"probe": p, "outcome": "failed" if p in failed else "error" if p in error else "passed"}
        for p in probes.PROBES]})


def test_the_report_tells_what_detected_each_variant():
    from security_tools import report
    lines = [conformance_line(None), probes_line(None),
             conformance_line("long-access-token", ["fapi1-advanced-final"], conditions=["FAPIBrazilValidateExpiresIn"]),
             probes_line("long-access-token"),
             conformance_line("par-optional"), probes_line("par-optional", failed=["par-required"]),
             # CI's runs of the suite's gaps: the probes alone.
             probes_line("request-uri-60s", failed=["request-uri-lifespan"]),
             probes_line("expired-token")]
    runs = report.parse(lines)
    assert [(r.variant, r.conformance is not None, r.probes is not None) for r in runs] == [
        (None, True, True), ("long-access-token", True, True), ("par-optional", True, True),
        ("request-uri-60s", False, True), ("expired-token", False, True)]
    assert [report.verdict(r) for r in runs] == ["clean", "detected", "detected", "detected", "masked, as expected"]
    j = report.judge(runs)
    assert j["gate"] and j["failures"] == []
    assert (j["observable_runs"], j["detected"]) == (3, 3)
    assert (j["with_suite"], j["suite_alone"], j["probes_alone"], j["together"]) == (2, 1, 1, 2)
    md = report.markdown(runs, "t")
    assert "Gate: **ok**" in md
    assert "| `par-optional` | authorisation-server | 5.1 item 3: PAR is required | no | **`par-required`** | detected |" in md
    assert "| `request-uri-60s` |" in md and "| not run | **`request-uri-lifespan`** | detected |" in md
    assert "| `par-required` | 5.1 item 3: PAR is required | `par-optional` | `par-optional` |" in md


def test_the_report_gate_fails_on_what_it_cannot_vouch_for():
    from security_tools import report
    def failures(*lines):
        return report.judge(report.parse(list(lines)))["failures"]
    assert failures(probes_line("par-optional", failed=["par-required"])) == ["no baseline run"]
    base = [conformance_line(None), probes_line(None)]
    # A variant nothing caught; a masked one something did; a probe without a result.
    assert failures(*base, conformance_line("foreign-consent"), probes_line("foreign-consent")) == [
        "run 2 (foreign-consent): missed"]
    assert failures(*base, probes_line("expired-token", failed=["expired-token-refused"])) == [
        "run 2 (expired-token): detected, though masked"]
    assert failures(*base, probes_line("par-optional", failed=["par-required"], error=["own-consents-only"])) == [
        "run 2 (par-optional): probes without a result: own-consents-only"]
    # The baseline is strict: an interrupted module or a failed probe is not clean.
    assert failures(conformance_line(None, ["a"], noise=["a"]), probes_line(None)) == ["run 1 (baseline): not clean"]
    assert failures(conformance_line(None), probes_line(None, failed=["par-required"])) == ["run 1 (baseline): not clean"]
    assert failures(conformance_line(None)) == ["run 1 (baseline): no probes"]
    # The suite's noise on a variant is not its detection.
    assert failures(*base, conformance_line("foreign-consent", ["x"], noise=["x"]), probes_line("foreign-consent")) == [
        "run 2 (foreign-consent): missed"]


def test_every_gap_has_its_probe_and_every_probe_a_gap():
    from security_tools import probes, variants
    assert {p.gap for p in probes.PROBES.values()} == {
        "par-optional", "request-uri-60s", "expired-token", "foreign-consent",
        "request-claims-unchecked", "jti-replay-accepted", "payments-scope-unchecked", "payment-consent-unbound"}
    assert set(probes.CHECKS) == set(probes.PROBES)
    assert all(p.gap in variants.VARIANTS for p in probes.PROBES.values())
    assert [v for v in variants.VARIANTS.values() if v.masked_by] == [variants.VARIANTS["expired-token"]]


def test_a_probe_signs_ps256_with_its_own_key(tmp_path):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    from security_tools import pki, probes
    manifest = pki.build(tmp_path)
    entry = next(k for k in json.loads((tmp_path / manifest["clients"]["probe"]["jwks"]).read_text())["keys"]
                 if k["use"] == "sig")
    key = probes.rsa_key(entry)
    token = probes.ps256({"iss": "ofar-probe"}, key, entry["kid"])
    head, body, sig = token.split(".")
    assert json.loads(probes.base64.urlsafe_b64decode(head + "==")) == {"alg": "PS256", "typ": "JWT", "kid": entry["kid"]}
    assert probes.claims_of(token) == {"iss": "ofar-probe"}
    key.public_key().verify(probes.base64.urlsafe_b64decode(sig + "=" * (-len(sig) % 4)), f"{head}.{body}".encode(),
                            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32), hashes.SHA256())


class Answer:
    def __init__(self, status, location="", text=""):
        self.status_code, self.headers, self.text = status, {"location": location}, text


def test_the_authorisation_endpoint_refuses_with_an_error_not_a_login_page():
    from security_tools import probes, realm
    assert probes.refused(Answer(400))[0]
    assert probes.refused(Answer(302, f"{realm.WALK_REDIRECT}#error=invalid_request&state=x")) == (
        True, "redirect with error=invalid_request")
    assert probes.refused(Answer(302, f"{realm.WALK_REDIRECT}?error=invalid_request"))[0]
    assert probes.refused(Answer(200, text='<form id="kc-form-login">')) == (False, "HTTP 200 (the login page)")
    assert not probes.refused(Answer(302, "https://keycloak.security.svc/realms/ofb/login-actions/authenticate"))[0]
    # A code back at the client is not a refusal either.
    assert not probes.refused(Answer(302, f"{realm.WALK_REDIRECT}#code=abc"))[0]


def test_a_probe_whose_control_fails_has_no_result():
    from security_tools import probes
    def control_fails(_):
        raise probes.ProbeError("control: its own consent: 401")
    checks = {p: (lambda _: (True, "ok")) for p in probes.PROBES}
    checks["own-consents-only"] = control_fails
    results = {r["probe"]: r for r in probes.run_all(object(), checks)}
    assert results["own-consents-only"]["outcome"] == "error"
    assert "control" in results["own-consents-only"]["observed"]
    assert {r["outcome"] for p, r in results.items() if p != "own-consents-only"} == {"passed"}


def test_an_interrupted_module_is_noise_not_a_detection():
    from security_tools import results
    rs = results.judge([record("a", status="INTERRUPTED", result="FAILED", failures=["a"]),
                        record("b", result="FAILED", failures=["ValidateIdTokenEncrypted"])], {})
    s = results.summary(rs)
    assert s["unexpected"] == ["a", "b"] and s["noise"] == ["a"]
    assert s["unexpected_conditions"] == ["ValidateIdTokenEncrypted"]


def test_the_user_profile_keeps_the_cpf(built):
    """Keycloak's declarative user profile drops undeclared attributes: without `cpf` declared
    the consent mapper sent the transmitter none, and its check of the customer never ran."""
    import json as _json

    rendered = realm_of(built)
    (provider,) = rendered["components"]["org.keycloak.userprofile.UserProfileProvider"]
    config = _json.loads(provider["config"]["kc.user.profile.config"][0])
    names = [a["name"] for a in config["attributes"]]
    assert names[:4] == ["username", "email", "firstName", "lastName"] and "cpf" in names
    assert all(u["attributes"]["cpf"] for u in rendered["users"])


def test_the_payments_flavour_points_at_the_payments_api(built):
    out, manifest = built
    accounts = json.loads((out / "plan.json").read_text())
    plan = json.loads((out / "plan-payments.json").read_text())
    assert plan["client"]["scope"] == plan["client2"]["scope"] == "openid payments"
    assert accounts["client"]["scope"] == "openid accounts" and "directory" not in accounts
    resource = plan["resource"]
    assert resource["resourceUrl"] == f"{RESOURCE_BASE}/open-banking/payments/v5/pix/payments"
    assert resource["consentUrl"] == f"{RESOURCE_BASE}/open-banking/payments/v5/consents"
    assert resource["brazilOrganizationId"] == manifest["resource_server"]["organisation_id"]
    assert plan["directory"]["keystore"] == "http://transmitter.ofb.svc/mock/keystore/"
    consent = resource["brazilPaymentConsent"]["data"]
    assert consent["loggedUser"]["document"]["identification"] == realm.PAYER_CPF
    assert consent["payment"]["amount"] == resource["brazilPixPayment"]["data"][0]["payment"]["amount"]
    # The suite adds the endToEndId and the date; consentId would not match its consent.
    assert "consentId" not in resource["brazilPixPayment"]["data"][0] and "date" not in consent["payment"]
    login = plan["browser"][0]["tasks"][0]["commands"]
    assert login[0][3] == realm.PAYER[0]
    with pytest.raises(ValueError):
        suite.build(manifest, out / "pki", issuer=ISSUER, suite_base=SUITE_BASE, resource_base=RESOURCE_BASE,
                    cpf=CPF, flavour="insurance")


def test_the_payment_variants_are_the_transmitters_and_take_the_payments_flavour():
    from security_tools import variants
    payments = [v for v in variants.VARIANTS.values() if v.flavours == ("payments",)]
    assert [v.id for v in payments] == [
        "request-signature-unchecked", "request-claims-unchecked", "jti-replay-accepted", "response-wrong-key",
        "response-claims-wrong", "payments-scope-unchecked", "payment-consent-unbound"]
    assert all(v.layer == "resource-server" and v.transmitter == v.id and v.patch is None for v in payments)
    assert all(v.flavours == ("accounts",) for v in variants.VARIANTS.values() if v not in payments)
    assert suite.known("payments").keys() >= suite.known("accounts").keys()


def flavoured(variant, flavour, unexpected=(), conditions=()):
    record = json.loads(conformance_line(variant, unexpected, conditions=conditions).split(" ", 1)[1])
    return "CONFORMANCE " + json.dumps({**record, "flavour": flavour})


def test_the_report_takes_a_run_per_variant_with_its_flavours():
    from security_tools import report
    lines = [flavoured(None, "accounts"), flavoured(None, "payments"), probes_line(None),
             flavoured("response-wrong-key", "payments", ["fapi1-advanced-final"],
                       conditions=["ValidateResourceResponseSignature"]),
             probes_line("response-wrong-key"),
             flavoured(None, "accounts"), flavoured(None, "payments", ["fapi1-advanced-final"]), probes_line(None)]
    runs = report.parse(lines)
    assert [(r.variant, len(r.conformances)) for r in runs] == [(None, 2), ("response-wrong-key", 1), (None, 2)]
    assert runs[1].suite_found == ["payments:fapi1-advanced-final"]
    assert [report.verdict(r) for r in runs] == ["clean", "detected", "not clean"]
    md = report.markdown(runs, "t")
    assert "| yes (payments), 1 module: `ValidateResourceResponseSignature` |" in md
    assert "| 1 | clean (accounts and payments) | all passed | clean |" in md
    # The lines of before the flavours are the accounts flavour's.
    (old,) = report.parse([conformance_line(None)])
    assert old.conformance["flavours"] == ["accounts"]


class FakeResponse:
    def __init__(self, status: int, text: str = ""):
        self.status_code, self.text = status, text


class PaymentsTarget:
    """A stand-in for probes.Target: the transmitter's answers, with or without a defect."""

    def __init__(self, defect=None):
        self.defect, self.gateway, self.calls, self.seen = defect, "https://gw", [], set()

    def client_token(self, scope="consents"):
        return scope

    def signed(self, message, audience, jti=None):
        import uuid as _uuid
        return json.dumps({"aud": audience, "jti": jti or str(_uuid.uuid4()), **message})

    def payment_consent(self, token=None):
        self.calls.append("consent")
        return f"c{len(self.calls)}"

    def customer_token(self, consent):
        return f"token-{consent}"

    def payments(self, path, token, body):
        message = json.loads(body)
        if path == "/consents":
            if token != "payments" and self.defect != "payments-scope-unchecked":
                return FakeResponse(403)
            if not message["aud"].endswith("/consents") and self.defect != "request-claims-unchecked":
                return FakeResponse(403)
            if message["jti"] in self.seen and self.defect != "jti-replay-accepted":
                return FakeResponse(403)
            self.seen.add(message["jti"])
            return FakeResponse(201)
        named = message["data"][0]["consentId"]
        if token != f"token-{named}" and self.defect != "payment-consent-unbound":
            return FakeResponse(422)
        return FakeResponse(201)


@pytest.mark.parametrize("defect", [None, "request-claims-unchecked", "jti-replay-accepted", "payments-scope-unchecked",
                                    "payment-consent-unbound"])
def test_each_payment_probe_fails_on_its_gap_only(defect):
    from security_tools import probes
    payment_probes = [p for p in probes.PROBES.values() if p.id.startswith("payment")]
    checks = {p.id: probes.CHECKS[p.id] for p in payment_probes}
    outcomes = {}
    for probe in payment_probes:
        passed, _ = checks[probe.id](PaymentsTarget(defect))
        outcomes[probe.gap] = passed
    assert outcomes == {gap: gap != defect for gap in outcomes}


def test_the_payment_messages_are_the_transmitters_today():
    import re
    from security_tools import probes
    consent = probes.payment_consent_message()["data"]
    pix = probes.pix_message("urn:c")["data"][0]
    assert consent["loggedUser"]["document"]["identification"] == realm.PAYER_CPF
    assert re.fullmatch(r"E\d{8}\d{12}[a-zA-Z0-9]{11}", pix["endToEndId"])
    from datetime import datetime, timezone
    stamp = datetime.strptime(pix["endToEndId"][9:21], "%Y%m%d%H%M").replace(tzinfo=timezone.utc)
    assert abs((datetime.now(timezone.utc) - stamp).total_seconds()) < 120
    assert pix["consentId"] == "urn:c" and pix["payment"]["amount"] == consent["payment"]["amount"]


def test_the_keystore_check_is_expected_only_in_the_payments_flavour():
    from security_tools import results
    main = {"module": "fapi1-advanced-final", "status": "FINISHED", "result": "FAILED",
            "failures": [{"condition": "FAPIBrazilCheckDirectoryKeystore"}],
            "warnings": [{"condition": "EnsureIdTokenDoesNotContainNonRequestedClaims"}]}
    assert results.outcome(main, suite.known("payments")) == "known"
    assert results.outcome(main, suite.known("accounts")) == "unexpected"
    other = {**main, "failures": [{"condition": "ValidateResourceResponseSignature"}]}
    assert results.outcome(other, suite.known("payments")) == "unexpected"


def test_a_detection_shows_only_the_conditions_not_expected():
    from security_tools import results
    known = suite.known("payments")
    rs = results.judge([record("fapi1-advanced-final", result="FAILED",
                               failures=["FAPIBrazilCheckDirectoryKeystore", "ValidateResourceResponseSignature"])], known)
    s = results.summary(rs, known)
    assert s["unexpected"] == ["fapi1-advanced-final"]
    assert s["unexpected_conditions"] == ["ValidateResourceResponseSignature"]


def test_ci_takes_fapis_gaps_and_their_probes_and_every_probe_at_the_baseline():
    from security_tools import probes, report
    assert [p.id for p in probes.selected("fapi")] == [
        "par-required", "request-uri-lifespan", "expired-token-refused", "own-consents-only"]
    assert len(probes.selected("all")) == 8
    with pytest.raises(ValueError):
        probes.selected("some")
    checks = {p: (lambda _: (True, "ok")) for p in probes.PROBES}
    assert len(probes.run_all(object(), checks, probe_set="fapi")) == 4
    fapi_only = "PROBES " + json.dumps({"variant": None, "probes": [
        {"probe": p.id, "outcome": "passed"} for p in probes.selected("fapi")]})
    gap = "PROBES " + json.dumps({"variant": "par-optional", "probes": [
        {"probe": p.id, "outcome": "failed" if p.id == "par-required" else "passed"} for p in probes.selected("fapi")]})
    assert report.judge(report.parse([conformance_line(None), fapi_only]))["failures"] == [
        "run 1 (baseline): not every probe ran"]
    assert report.judge(report.parse([gap, conformance_line(None), probes_line(None)]))["gate"]


def test_each_other_institution_has_a_realm_of_its_own(built):
    """Decision 65: ofb-<slug>, with the walk's client (its tokens for that institution's
    transmitter) and the transmitter's introspection client only; the same FAPI-BR policy."""
    out, manifest = built
    first = json.loads((out / "realm.json").read_text())
    for i in institutions.load()[1:]:
        r = json.loads((out / f"realm-{i.slug}.json").read_text())
        assert r["realm"] == f"ofb-{i.slug}" and r["users"] == []
        assert sorted(c["clientId"] for c in r["clients"]) == sorted(["ofar-walker", f"ofar-transmitter-{i.slug}"])
        walker = next(c for c in r["clients"] if c["clientId"] == "ofar-walker")
        assert walker["protocolMappers"][0]["config"]["included.client.audience"] == f"ofar-transmitter-{i.slug}"
        rs = next(c for c in r["clients"] if c["clientId"] == f"ofar-transmitter-{i.slug}")
        assert rs["attributes"]["jwks.string"] == json.dumps(manifest["institutions"][i.slug]["public_jwks"])
        assert r["clientPolicies"] == first["clientPolicies"] and r["clientProfiles"] == first["clientProfiles"]
        assert r["accessTokenLifespan"] == first["accessTokenLifespan"]
    assert first["realm"] == "ofb" and "ofar-client1" in {c["clientId"] for c in first["clients"]}


def test_the_consent_mapper_approves_at_the_realms_own_transmitter():
    script = providers.SCRIPT.read_text()
    assert '"http://transmitter" + realm.getName().substring("ofb".length) + ".ofb.svc"' in script


def test_the_directory_lists_every_institution_in_the_official_shape(built):
    """participants.json: the real listing's fields (a subset), one authorisation server per
    institution with the four API families at its gateway, the receiver with none; the keystore
    serves each organisation's public signing keys."""
    from security_tools import directory

    out, manifest = built
    participants = json.loads((out / "directory" / "participants.json").read_text())
    every = institutions.load()
    receiver = manifest["clients"]["walker"]["organisation_id"]
    assert [p["OrganisationId"] for p in participants] == [i.organisation_id for i in every] + [receiver]
    for p, i in zip(participants, every):
        assert p["RegistrationNumber"] == i.cnpj and p["RegistrationId"] == i.cnpj_root and len(i.cnpj) == 14
        assert {r["Role"] for r in p["OrgDomainRoleClaims"]} == {"DADOS", "PAGTO"}
        (server,) = p["AuthorisationServers"]
        assert server["Issuer"] == f"https://keycloak.security.svc/realms/{i.realm}" and server["SupportsDCR"] is False
        assert server["OpenIDDiscoveryDocument"] == server["Issuer"] + "/.well-known/openid-configuration"
        families = {r["ApiFamilyType"]: r for r in server["ApiResources"]}
        assert set(families) == {"consents", "accounts", "payments-consents", "payments-pix"}
        assert families["consents"]["ApiVersion"] == "3.3.1" and families["payments-pix"]["ApiVersion"] == "5.0.0"
        endpoints = [e["ApiEndpoint"] for r in server["ApiResources"] for e in r["ApiDiscoveryEndpoints"]]
        assert all(e.startswith(f"https://{i.gateway}.security.svc:8443/open-banking/") for e in endpoints)
        assert f"https://{i.gateway}.security.svc:8443/open-banking/payments/v5/pix/payments" in endpoints
        assert len(endpoints) == 4 + 6 + 2 + 3  # the pinned specs' paths
        keystore = json.loads((out / "directory" / i.organisation_id / "application.jwks").read_text())
        signing = json.loads((out / "pki" / manifest["institutions"][i.slug]["signing"]).read_text())
        assert keystore["keys"][0]["n"] == signing["keys"][0]["n"] and "d" not in keystore["keys"][0]
    assert participants[-1]["AuthorisationServers"] == [] and (out / "directory" / receiver / "application.jwks").exists()
    assert directory.BASE == "http://directory.ofb.svc"


def test_the_other_institutions_objects_are_the_firsts_renamed(built):
    """make institutions-apply's objects (k8s.py): each other institution's transmitter, proxy and
    gateway with its own names, realm, seeds, rates and Secrets; the first's are not in them; the
    Directory lists what is deployed."""
    from security_tools import k8s

    out, _ = built
    deployed = k8s.render(out, "all", {"transmitter": "t1", "proxy": "p1"})
    profiles = institutions.profiles()
    assert sorted(p.name for p in (out / "k8s").iterdir()) == sorted(
        ["directory.yaml"] + [f"institution-{i.slug}.yaml" for i in deployed[1:]])
    for i in deployed[1:]:
        text = (out / "k8s" / f"institution-{i.slug}.yaml").read_text()
        names = re.findall(r"^  name: (\S+)$", text, re.M)
        assert sorted(names) == sorted([f"transmitter-security-{i.slug}", f"proxy-security-{i.slug}", f"gateway-tls-{i.slug}",
                                        f"gateway-nginx-{i.slug}", f"transmitter-{i.slug}", f"transmitter-{i.slug}",
                                        f"proxy-{i.slug}", f"proxy-{i.slug}", f"gateway-{i.slug}", f"gateway-{i.slug}"])
        assert f'realms/ofb-{i.slug}"' in text and f"value: ofar-transmitter-{i.slug} }}" in text
        assert f'TRANSMITTER_SEED, value: "{i.data_seed}"' in text and f'DEFECT_SEED, value: "{i.seed}"' in text
        assert f'"http://transmitter-{i.slug}.ofb.svc"' in text and f"https://gateway-{i.slug}.security.svc:8443" in text
        line = next(l for l in text.splitlines() if "{ name: DEFECT_RATES, value: " in l)
        value = json.loads(line.split("value: ", 1)[1].removesuffix(" }"))
        assert (json.loads(value) if value else {}) == profiles[i.profile]
        assert "name: transmitter\n" not in text and "name: proxy\n" not in text and "name: gateway\n" not in text
        assert f"proxy_pass http://transmitter-{i.slug}.ofb.svc;" in text.replace("\\n", "\n")
    participants = json.loads((out / "directory-all" / "participants.json").read_text())
    assert len([p for p in participants if p["AuthorisationServers"]]) == len(deployed)
    ci = k8s.render(out, "ci", {"transmitter": "t1", "proxy": "p1"})
    assert [i.slug for i in ci] == [i.slug for i in institutions.load() if i.ci]
    participants = json.loads((out / "directory-ci" / "participants.json").read_text())
    assert len([p for p in participants if p["AuthorisationServers"]]) == len(ci)
