"""Signed messages of the Payments API (portal, "[SV] Como Assinar o Payload" and "[SV]
Assinatura de Mensagem vs Idempotência", 2024-12-06; decision 54).

Every request and response body of the Payments API but the errors other than 422 is a JWS
(compact serialization) with header `alg` PS256, `kid` and `typ` JWT, whose payload carries the
claims `aud`, `iss`, `jti` and `iat` around the message's `data`:

- a request's `iss` is the organisationId of the client, its `aud` the URL of the endpoint called;
- a response's `iss` is the transmitter's organisationId, its `aud` the client's;
- `jti` is a version 4 UUID, unique for a client within 86,400 seconds (a reuse is a 403);
- `iat` is a NumericDate, accepted within 60 seconds of the transmitter's clock.

A signature that does not verify is a 400 BAD_SIGNATURE; claims that do not hold are a 403
INVALID_CLIENT, checked before idempotency.

The Directory, which publishes each organisation's keys, is a stand-in: a JSON object from
organisationId to its public JWKS (`directory.json`, made by the PKI of services/security).
"""

from __future__ import annotations

import json
import re
import threading
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

ALGORITHM = "PS256"
TYP = "JWT"
IAT_TOLERANCE = 60
JTI_WINDOW = timedelta(seconds=86_400)
UUID4_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$", re.IGNORECASE)
CLAIMS = ("aud", "iss", "jti", "iat")


class BadSignature(Exception):
    """The message is not a JWS signed by a key of its issuer: a 400 BAD_SIGNATURE."""


class InvalidClaims(Exception):
    """aud, iss, jti or iat do not hold: a 403 INVALID_CLIENT."""


def numeric(value) -> int | None:
    """iat as the portal's example writes it (a string) or as RFC 7519 does (a number)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"\d{1,12}", value):
        return int(value)
    return None


@dataclass
class Directory:
    """organisationId -> its signing keys by kid (the Directory's stand-in)."""

    keys: dict[str, dict[str, object]] = field(default_factory=dict)
    # The public JWKS as published (the keystore's application.jwks of each organisation).
    published: dict[str, dict] = field(default_factory=dict)

    @classmethod
    def from_jwks(cls, entries: dict[str, dict]) -> Directory:
        out = cls()
        for organisation, jwks in entries.items():
            out.add(organisation, jwks)
        return out

    @classmethod
    def load(cls, path: Path) -> Directory:
        return cls.from_jwks(json.loads(path.read_text())) if path.exists() else cls()

    def add(self, organisation: str, jwks: dict) -> None:
        found = {k["kid"]: jwt.PyJWK(k).key for k in jwks.get("keys", [])
                 if k.get("use", "sig") == "sig" and k.get("alg", ALGORITHM) == ALGORITHM}
        self.keys.setdefault(organisation, {}).update(found)
        public = [{k: v for k, v in key.items() if k not in ("d", "p", "q", "dp", "dq", "qi")} for key in jwks.get("keys", [])]
        self.published.setdefault(organisation, {"keys": []})["keys"].extend(public)

    def key(self, organisation: str, kid: str | None):
        return self.keys.get(organisation, {}).get(kid)


@dataclass
class Signer:
    """An organisation's private signing key."""

    organisation_id: str
    kid: str
    key: object

    @classmethod
    def generate(cls, organisation_id: str, kid: str) -> Signer:
        return cls(organisation_id, kid, rsa.generate_private_key(public_exponent=65537, key_size=2048))

    @classmethod
    def from_jwk(cls, organisation_id: str, jwk: dict) -> Signer:
        return cls(organisation_id, jwk["kid"], jwt.PyJWK(jwk).key)

    def public_jwks(self) -> dict:
        public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))
        return {"keys": [{**public, "kid": self.kid, "use": "sig", "alg": ALGORITHM}]}

    def sign(self, body: dict, audience: str, now: datetime, jti: str | None = None) -> str:
        claims = {"aud": audience, "iss": self.organisation_id, "jti": jti or str(uuid.uuid4()),
                  "iat": int(now.timestamp()), **body}
        return jwt.encode(claims, self.key, algorithm=ALGORITHM, headers={"kid": self.kid, "typ": TYP})


@dataclass
class Replays:
    """The jti seen per client within the window."""

    seen: dict[tuple[str, str], datetime] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def first_use(self, client: str, jti: str, now: datetime) -> bool:
        with self.lock:
            for k in [k for k, at in self.seen.items() if now - at > JTI_WINDOW]:
                del self.seen[k]
            if (client, jti) in self.seen:
                return False
            self.seen[(client, jti)] = now
            return True


def header(token: str) -> dict:
    try:
        return jwt.get_unverified_header(token)
    except jwt.PyJWTError:
        raise BadSignature("the body is not a JWS") from None


def verify(token: str, directory: Directory, issuer: str, audiences: Iterable[str], now: datetime,
           replays: Replays | None = None, client: str | None = None, skip: frozenset[str] = frozenset()) -> dict:
    """The payload of a request signed by `issuer` (the caller's organisation) for one of
    `audiences` (the endpoint's URLs). The signature first, then the claims. `skip`: the security
    layer's defects that leave a check out (`request-signature-unchecked`,
    `request-claims-unchecked`, `jti-replay-accepted`; security.py)."""
    head = header(token)
    if "request-signature-unchecked" in skip:
        try:
            payload = jwt.decode(token, options={"verify_signature": False})
        except jwt.PyJWTError as exc:
            raise BadSignature(f"the body is not a JWS: {exc}") from None
        if not isinstance(payload, dict):
            raise BadSignature("the payload is not a JSON object")
        return _claims(payload, head, issuer, audiences, now, replays, client, skip)
    if head.get("alg") != ALGORITHM:
        raise BadSignature(f"the message is not signed with {ALGORITHM}")
    key = directory.key(issuer, head.get("kid"))
    if key is None:
        raise BadSignature("the message is not signed by a key of the caller's organisation")
    try:
        payload = jwt.decode(token, key, algorithms=[ALGORITHM],
                             options={"verify_aud": False, "verify_iat": False, "verify_exp": False,
                                      "verify_nbf": False, "verify_iss": False})
    except jwt.PyJWTError as exc:
        raise BadSignature(f"the signature does not verify: {exc}") from None
    if not isinstance(payload, dict):
        raise BadSignature("the payload is not a JSON object")
    return _claims(payload, head, issuer, audiences, now, replays, client, skip)


def _claims(payload: dict, head: dict, issuer: str, audiences: Iterable[str], now: datetime,
            replays: Replays | None, client: str | None, skip: frozenset[str]) -> dict:
    if "request-claims-unchecked" in skip:
        return _replay(payload, issuer, now, replays, client, skip)
    missing = [c for c in CLAIMS if c not in payload]
    if missing:
        raise InvalidClaims(f"missing claims: {', '.join(missing)}")
    if head.get("typ") != TYP:
        raise InvalidClaims(f"typ must be {TYP}")
    if payload["iss"] != issuer:
        raise InvalidClaims("iss is not the caller's organisation")
    if payload["aud"] not in set(audiences):
        raise InvalidClaims("aud is not the endpoint called")
    iat = numeric(payload["iat"])
    if iat is None or abs(now.timestamp() - iat) > IAT_TOLERANCE:
        raise InvalidClaims("iat is not within 60 seconds of the transmitter's clock")
    if not (isinstance(payload["jti"], str) and UUID4_RE.match(payload["jti"])):
        raise InvalidClaims("jti must be a version 4 UUID")
    return _replay(payload, issuer, now, replays, client, skip)


def _replay(payload: dict, issuer: str, now: datetime, replays: Replays | None, client: str | None,
            skip: frozenset[str]) -> dict:
    jti = payload.get("jti")
    if (replays is not None and "jti-replay-accepted" not in skip and isinstance(jti, str)
            and not replays.first_use(client or issuer, jti, now)):
        raise InvalidClaims("jti was already used by the client")
    return payload


def strip(payload: dict) -> dict:
    """The message without the JWT claims (what the specification's schema describes)."""
    return {k: v for k, v in payload.items() if k not in CLAIMS}
