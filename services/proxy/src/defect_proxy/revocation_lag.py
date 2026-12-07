"""revocation-lag: a revoked consent still served for a while (backlog item 25, decision 73).

A resource server that caches the consent's state (or the responses) keeps serving after the
revocation. The class is timed, not drawn: it is off unless the scenario's mode sets it (POST
/_proxy/scenario {"revocation_lag": ...}, app.py), and then it applies to every consent revoked
through the proxy (DELETE /consents/{id} answered 204):

- `lag`: for that many seconds after the 204, an Accounts request with the consent's token that
  the transmitter refuses (401) is answered with the last 2XX the proxy served for the same
  request (method, path, query and consent), with the request's own x-fapi-interaction-id;
- `reopen_at`, `reopen_for`: besides, from `reopen_at` seconds after the 204 and for
  `reopen_for` seconds, the same again: access reopened after it was blocked.

Only a request served before the revocation can be served after it (there is nothing else to
serve), which is what the revocation scenario does: every endpoint read once first. The proxy's
clock is monotonic. Its label: defect_class `revocation-lag`, layer business, variant `lagging`
or `reopened`, detail the seconds since the 204.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field

ID = "revocation-lag"


@dataclass(frozen=True)
class LagDefect:
    """What the label needs of a class (catalogue.Defect's id and layer)."""

    id: str = ID
    layer: str = "business"


@dataclass(frozen=True)
class Injection:
    variant: str
    target: str
    detail: str


@dataclass
class Settings:
    lag: float = 0.0
    reopen_at: float | None = None
    reopen_for: float = 0.0

    @property
    def active(self) -> bool:
        return self.lag > 0 or (self.reopen_at is not None and self.reopen_for > 0)


def parse(raw: str | None) -> Settings:
    """The scenario's revocation_lag: empty (off), a number of seconds (`7`), or JSON
    (`{"lag": 1, "reopen_at": 3, "reopen_for": 1}`)."""
    if not raw or not raw.strip():
        return Settings()
    value = json.loads(raw)
    if isinstance(value, (int, float)):
        value = {"lag": value}
    if not isinstance(value, dict) or set(value) - {"lag", "reopen_at", "reopen_for"}:
        raise ValueError(f"revocation_lag: seconds or {{lag, reopen_at, reopen_for}}, got {raw!r}")
    settings = Settings(float(value.get("lag", 0)), value.get("reopen_at"), float(value.get("reopen_for", 0)))
    if settings.reopen_at is not None:
        settings.reopen_at = float(settings.reopen_at)
        if settings.reopen_at < settings.lag:
            raise ValueError("revocation_lag: reopen_at must come after the lag")
    if settings.lag < 0 or settings.reopen_for < 0:
        raise ValueError("revocation_lag: seconds must not be negative")
    return settings


@dataclass
class RevocationLag:
    settings: Settings
    clock: Callable[[], float] = time.monotonic
    revoked_at: dict[str, float] = field(default_factory=dict)
    # (consent, method, path, sorted query) -> (status, headers, body bytes) of the last 2XX served.
    served: dict[tuple, tuple[int, dict[str, str], bytes]] = field(default_factory=dict)

    @staticmethod
    def key(consent: str, method: str, path: str, query: list[tuple[str, str]]) -> tuple:
        return consent, method, path, tuple(sorted(query))

    def remember(self, consent: str | None, route: str | None, method: str, path: str, query, status: int,
                 headers: dict[str, str], content: bytes) -> None:
        """A response served to the client: kept when it is an Accounts 2XX."""
        if not self.settings.active or not consent or not route or not route.startswith("accounts."):
            return
        if 200 <= status < 300:
            self.served[self.key(consent, method, path, query)] = (status, dict(headers), content)

    def revoked(self, route: str | None, path: str, status: int) -> None:
        """DELETE /consents/{id} answered 204: the consent's revocation starts now."""
        if self.settings.active and route == "consents.delete" and status == 204:
            self.revoked_at.setdefault(path.rstrip("/").rsplit("/", 1)[-1], self.clock())

    def stale(self, consent: str | None, route: str | None, method: str, path: str, query, upstream_status: int,
              interaction_id: str | None) -> tuple[Injection, int, dict[str, str], bytes] | None:
        """The stale response for a refused request of a revoked consent, within the lag or the
        reopening; None otherwise."""
        if not self.settings.active or not consent or upstream_status != 401 or not route or not route.startswith("accounts."):
            return None
        start = self.revoked_at.get(consent)
        kept = self.served.get(self.key(consent, method, path, query))
        if start is None or kept is None:
            return None
        elapsed = self.clock() - start
        s = self.settings
        if elapsed < s.lag:
            variant = "lagging"
        elif s.reopen_at is not None and s.reopen_at <= elapsed < s.reopen_at + s.reopen_for:
            variant = "reopened"
        else:
            return None
        status, headers, content = kept
        headers = dict(headers)
        if interaction_id:
            headers["x-fapi-interaction-id"] = interaction_id
        return Injection(variant, "status", f"401 replaced by the 2XX served before the revocation, "
                                            f"{elapsed:.3f} s after it"), status, headers, content
