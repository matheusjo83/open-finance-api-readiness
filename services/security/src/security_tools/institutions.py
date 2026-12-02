"""The transmitting institutions (infra/institutions.json; backlog item 22, decision 65) and what
each is called in the cluster. The first keeps the names of v3 (realm `ofb`; the Services
`transmitter`, `proxy` and `gateway`) and its organisationId, so the security layer, which runs
against it, is unchanged; the others add `-<slug>` to each name.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from pathlib import Path

# services/security/src/security_tools/institutions.py -> the repository root.
FILE = Path(__file__).resolve().parents[4] / "infra/institutions.json"
# pki.ID_NAMESPACE (not imported: pki imports this module).
ID_NAMESPACE = uuid.UUID("6f1d3c55-8a0e-4f1b-9a52-3c1d2b7e9f10")
PROFILES = ("clean", "default", "business-boosted")


def cnpj(root: str, branch: str = "0001") -> str:
    """A CNPJ with its two check digits (the head office, branch 0001)."""
    digits = [int(c) for c in root + branch]
    for weights in ([5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2], [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]):
        rest = sum(d * w for d, w in zip(digits, weights)) % 11
        digits.append(0 if rest < 2 else 11 - rest)
    return "".join(map(str, digits))


@dataclass(frozen=True)
class Institution:
    slug: str
    name: str
    cnpj_root: str
    profile: str
    seed: int
    ci: bool
    first: bool
    data_seed: int = 42

    @property
    def suffix(self) -> str:
        return "" if self.first else f"-{self.slug}"

    @property
    def realm(self) -> str:
        return f"ofb{self.suffix}"

    @property
    def transmitter(self) -> str:
        return f"transmitter{self.suffix}"

    @property
    def proxy(self) -> str:
        return f"proxy{self.suffix}"

    @property
    def gateway(self) -> str:
        return f"gateway{self.suffix}"

    @property
    def client_id(self) -> str:
        """The transmitter's client of its realm (token introspection)."""
        return f"ofar-{self.transmitter}"

    @property
    def organisation_id(self) -> str:
        # The first: pki.Client("transmitter").organisation_id, as in v3.
        return str(uuid.uuid5(ID_NAMESPACE, f"organisation-{self.transmitter}"))

    @property
    def cnpj(self) -> str:
        return cnpj(self.cnpj_root)


def load(path: Path = FILE, ci_only: bool = False) -> list[Institution]:
    entries = json.loads(path.read_text())["institutions"]
    out = [Institution(slug=e["slug"], name=e["name"], cnpj_root=e["cnpj_root"], profile=e["profile"],
                       seed=int(e["seed"]), ci=bool(e["ci"]), first=i == 0, data_seed=int(e.get("data_seed", 42)))
           for i, e in enumerate(entries)]
    slugs = [i.slug for i in out]
    if len(set(slugs)) != len(slugs) or any(not s.isalnum() or not s.islower() for s in slugs):
        raise ValueError(f"institution slugs must be distinct lowercase letters and digits: {slugs}")
    if any(i.profile not in PROFILES for i in out):
        raise ValueError(f"profiles must be among {PROFILES}")
    return [i for i in out if i.ci or not ci_only]


def profiles(path: Path = FILE) -> dict[str, dict[str, float]]:
    """Each profile's DEFECT_RATES for the proxy (empty: the catalogue's defaults)."""
    return json.loads(path.read_text())["profiles"]
