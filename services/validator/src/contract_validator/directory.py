"""The transmitting institutions as the Directory's stand-in lists them (backlog item 22,
decision 66): GET <directory>/participants, in the shape of the Open Finance Brasil Directory's
participants listing. For each organisation with an authorisation server: its issuer (the realm
the walk logs in to), the base URL of its APIs (from an ApiDiscoveryEndpoints entry: its gateway's
door to its proxy) and, from the stand-in's own field `OfarStandIn`, its defect proxy's URL (the
run id, the seed listing, the flush).
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Institution:
    name: str
    organisation_id: str
    slug: str
    issuer: str
    base: str
    internal: str


def institutions(participants: list[dict]) -> list[Institution]:
    out = []
    for org in participants:
        servers = [s for s in org.get("AuthorisationServers") or [] if s.get("Status") == "Active"]
        if org.get("Status") != "Active" or not servers:
            continue
        server = servers[0]
        endpoints = [e["ApiEndpoint"] for r in server.get("ApiResources") or [] if r.get("ApiFamilyType") == "accounts"
                     for e in r.get("ApiDiscoveryEndpoints") or []]
        if not endpoints:
            raise ValueError(f"{org['OrganisationName']}: no accounts endpoint in the Directory")
        parts = urlsplit(endpoints[0])
        stand_in = org.get("OfarStandIn") or {}
        out.append(Institution(name=org["OrganisationName"], organisation_id=org["OrganisationId"],
                               slug=stand_in.get("slug", org["OrganisationId"]), issuer=server["Issuer"],
                               base=f"{parts.scheme}://{parts.netloc}", internal=stand_in["proxy"]))
    return out


def read(client, url: str) -> list[Institution]:
    """`client`: an HTTP client (httpx2) reaching the Directory's stand-in."""
    response = client.get(f"{url.rstrip('/')}/participants")
    response.raise_for_status()
    return institutions(response.json())
