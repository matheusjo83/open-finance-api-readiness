"""The Directory's stand-in (backlog item 22, decision 65): what the walk reads to find the
transmitting institutions, in the shape of the Open Finance Brasil Directory's participants
listing (https://data.directory.openbankingbrasil.org.br/participants, read 2026-12-01), and the
keystore of every organisation's signing keys.

- `participants.json`: an array of organisations (OrganisationId, Status, OrganisationName,
  RegistrationNumber, RegistrationId, AuthorisationServers, OrgDomainClaims, OrgDomainRoleClaims),
  a subset of the real fields. Each institution has one authorisation server (its realm: Issuer,
  OpenIDDiscoveryDocument, PayloadSigningCertLocationUri, SupportsDCR false) whose ApiResources
  list the four API families we serve (consents 3.3.1, accounts 2.4.2, payments-consents and
  payments-pix 5.0.0), each with its ApiDiscoveryEndpoints: one URL per path of the pinned
  specification, at the institution's gateway (its door to the proxy). The receiver is listed
  too, with no authorisation server. One field is ours, not the Directory's: `OfarStandIn`, an
  institution's slug and its defect proxy's in-cluster URL (the walk's run id, seed listing and
  flush; decision 66).
- `<organisationId>/application.jwks`: the organisation's public signing keys, as the real
  keystore serves them (keystore.directory.openbankingbrasil.org.br/<id>/application.jwks).

No software statements and no dynamic client registration: the receiver's clients are made in
each realm beforehand.
"""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path

from . import institutions as inst

NAMESPACE = "ofb"
BASE = f"http://directory.{NAMESPACE}.svc"
KEYCLOAK = "https://keycloak.security.svc"
DOOR = 8443  # the gateway's door to the proxy (the walk's), 443 being the suite's to the transmitter
ID_NAMESPACE = uuid.UUID("2b9f4c1e-7d3a-4e8f-b6a5-0c9d8e7f6a51")
# services/security/src/security_tools/directory.py -> the repository root.
SPECS = Path(__file__).resolve().parents[4] / "specs/upstream"
# (ApiFamilyType, ApiVersion, the pinned file, which of its paths).
FAMILIES = [
    ("consents", "3.3.1", "consents-3.3.1.yml", lambda p: True),
    ("accounts", "2.4.2", "accounts-2.4.2.yml", lambda p: True),
    ("payments-consents", "5.0.0", "payments-5.0.0.yml", lambda p: "/pix/" not in p + "/"),
    ("payments-pix", "5.0.0", "payments-5.0.0.yml", lambda p: "/pix/" in p + "/"),
]
ROLES = ("DADOS", "PAGTO")
RECEIVER_NAME = "OFAR Receptor Sintetico S.A."
RECEIVER_CNPJ_ROOT = "99000111"


def spec_paths(file: Path) -> tuple[str, list[str]]:
    """The base path of the spec's first server and its paths, read as text (no YAML here)."""
    text = file.read_text(encoding="utf-8-sig")
    server = re.search(r"^servers:\s*\n\s*- url: '?([^'\n]+)'?", text, re.M).group(1)
    base = "/" + server.split("://", 1)[1].split("/", 1)[1]
    return base, [p for p in re.findall(r"^  '?(/[^':\n]*)'?:\s*$", text, re.M)]


def _id(*parts: str) -> str:
    return str(uuid.uuid5(ID_NAMESPACE, "|".join(parts)))


def organisation(org_id: str, name: str, root: str, servers: list[dict]) -> dict:
    return {
        "OrganisationId": org_id, "Status": "Active", "OrganisationName": name, "LegalEntityName": name,
        "CountryOfRegistration": "BR", "CompanyRegister": "Cadastro Nacional da Pessoa Jurídica",
        "RegistrationNumber": inst.cnpj(root), "RegistrationId": root, "RegisteredName": name,
        "AuthorisationServers": servers,
        "OrgDomainClaims": [{"AuthorisationDomainName": "Open Banking", "AuthorityName": "Banco Central do Brasil",
                             "RegistrationId": root, "Status": "Active"}],
        "OrgDomainRoleClaims": [{"Status": "Active", "AuthorisationDomain": "Open Banking", "Role": role,
                                 "RegistrationId": f"{root}-OBB-{role}", "RoleType": "Federation", "Exclusive": False}
                                for role in ROLES],
    }


def authorisation_server(institution: inst.Institution, specs: Path = SPECS) -> dict:
    issuer = f"{KEYCLOAK}/realms/{institution.realm}"
    gateway = f"https://{institution.gateway}.security.svc:{DOOR}"
    resources = []
    for family, version, file, keep in FAMILIES:
        base, paths = spec_paths(specs / file)
        resources.append({
            "ApiResourceId": _id(institution.slug, family), "ApiVersion": version, "ApiFamilyType": family,
            "FamilyComplete": True, "Status": "Active",
            "ApiDiscoveryEndpoints": [{"ApiDiscoveryId": _id(institution.slug, family, path),
                                       "ApiEndpoint": f"{gateway}{base}{path}"} for path in paths if keep(path)]})
    return {
        "AuthorisationServerId": _id(institution.slug, "authorisation-server"),
        "OrganisationId": institution.organisation_id, "CustomerFriendlyName": institution.name,
        "Issuer": issuer, "OpenIDDiscoveryDocument": f"{issuer}/.well-known/openid-configuration",
        "PayloadSigningCertLocationUri": f"{issuer}/protocol/openid-connect/certs",
        "SupportsDCR": False, "SupportsCiba": False, "SupportsRedirect": True, "Status": "Active",
        "ApiResources": resources,
    }


def build(out: Path, manifest: dict, institutions: list[inst.Institution], specs: Path = SPECS) -> list[dict]:
    """Writes participants.json and the keystore under out/, from the PKI's manifest (the
    receiver is the walk's client) and its directory.json (every organisation's public keys)."""
    out.mkdir(parents=True, exist_ok=True)
    receiver = manifest["clients"]["walker"]
    participants = [organisation(i.organisation_id, i.name, i.cnpj_root, [authorisation_server(i, specs)])
                    | {"OfarStandIn": {"slug": i.slug, "proxy": f"http://{i.proxy}.{NAMESPACE}.svc"}}
                    for i in institutions]
    participants.append(organisation(receiver["organisation_id"], RECEIVER_NAME, RECEIVER_CNPJ_ROOT, []))
    (out / "participants.json").write_text(json.dumps(participants, indent=1, ensure_ascii=False))
    keys = json.loads((out.parent / "pki" / manifest["directory"]).read_text())
    for org_id in [*(i.organisation_id for i in institutions), receiver["organisation_id"]]:
        (out / org_id).mkdir(exist_ok=True)
        (out / org_id / "application.jwks").write_text(json.dumps(keys[org_id], indent=1))
    return participants
