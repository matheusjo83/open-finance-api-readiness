"""The signed messages of the Payments API, as a receiver signs and checks them (decision 54;
portal, "[SV] Como Assinar o Payload").

The walk signs every request body with its organisation's key (PS256, `kid`, `typ` JWT; the
claims `aud`: the URL called, `iss`: its organisationId, `jti`: a version 4 UUID, `iat`). Every
response the specification declares as `application/jwt` is checked by three contract rules:

- signature.present: the response is a JWS (a JSON body where the specification says a signed
  message is not one);
- signature.valid: a compact JWS, PS256, signed by a key of the transmitter's organisation in the
  directory (the Directory's stand-in, `directory.json`), with `kid` and `typ` JWT;
- signature.claims: `iss` the transmitter's organisationId, `aud` the walk's, `iat` within 60
  seconds of the walk's clock, `jti` a version 4 UUID not seen before in the walk.

The message the schema rules validate is the payload without its claims.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import jwt

ALGORITHM = "PS256"
CLAIMS = ("aud", "iss", "jti", "iat")
IAT_TOLERANCE = 60
UUID4_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$", re.IGNORECASE)
JWT = "application/jwt"


def load_directory(path: Path) -> dict[str, dict]:
    """organisationId -> public JWKS, as directory.json writes it (empty without the file)."""
    return json.loads(path.read_text()) if path.exists() else {}


def keys_of(jwks: dict) -> dict[str, Any]:
    return {k["kid"]: jwt.PyJWK(k).key for k in jwks.get("keys", [])
            if k.get("use", "sig") == "sig" and k.get("alg", ALGORITHM) == ALGORITHM}


def decode(token: str) -> dict | None:
    """The payload of a compact JWS, unchecked (for the exchange log); None if it is not one."""
    try:
        payload = jwt.decode(token, options={"verify_signature": False})
    except jwt.PyJWTError:
        return None
    return payload if isinstance(payload, dict) else None


def strip(payload: dict) -> dict:
    return {k: v for k, v in payload.items() if k not in CLAIMS}


def numeric(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"\d{1,12}", value):
        return int(value)
    return None


@dataclass
class Signer:
    organisation_id: str
    kid: str
    key: Any

    @classmethod
    def from_jwk(cls, organisation_id: str, jwk: dict) -> Signer:
        return cls(organisation_id, jwk["kid"], jwt.PyJWK(jwk).key)

    def sign(self, body: dict, audience: str, now: datetime) -> str:
        claims = {"aud": audience, "iss": self.organisation_id, "jti": str(uuid.uuid4()), "iat": int(now.timestamp()), **body}
        return jwt.encode(claims, self.key, algorithm=ALGORITHM, headers={"kid": self.kid, "typ": "JWT"})


@dataclass
class Check:
    """What the signature rules found on one response: (rule, message) pairs, and the message
    without its claims when the body could be read as a JWS."""

    problems: list[tuple[str, str]]
    message: dict | None


@dataclass
class Messages:
    """The walk's signer and what it checks responses against. `transmitter`: the
    organisationId the responses must come from (the seed's, set when the walk starts)."""

    signer: Signer
    directory: dict[str, dict]
    clock: Callable[[], datetime]
    transmitter: str | None = None
    seen: set[str] = field(default_factory=set)

    def sign(self, body: dict, audience: str) -> str:
        return self.signer.sign(body, audience, self.clock())

    def check(self, body: bytes) -> Check:
        token = body.decode("ascii", "replace").strip()
        problems: list[tuple[str, str]] = []
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            return Check([("signature.valid", "the body is not a compact JWS")], None)
        payload = decode(token)
        if payload is None:
            return Check([("signature.valid", "the payload is not a JSON object")], None)
        if header.get("alg") != ALGORITHM:
            problems.append(("signature.valid", f"alg is {header.get('alg')}, not {ALGORITHM}"))
        if header.get("typ") != "JWT":
            problems.append(("signature.valid", f"typ is {header.get('typ')}, not JWT"))
        key = keys_of(self.directory.get(self.transmitter or "", {})).get(header.get("kid"))
        if key is None:
            problems.append(("signature.valid", f"kid {header.get('kid')} is not a key of the transmitter's organisation"))
        elif header.get("alg") == ALGORITHM:
            try:
                jwt.decode(token, key, algorithms=[ALGORITHM], options={
                    "verify_aud": False, "verify_iat": False, "verify_exp": False, "verify_nbf": False, "verify_iss": False})
            except jwt.PyJWTError as exc:
                problems.append(("signature.valid", f"the signature does not verify: {exc}"))
        missing = [c for c in CLAIMS if c not in payload]
        if missing:
            problems.append(("signature.claims", f"missing claims: {', '.join(missing)}"))
        if "iss" in payload and payload["iss"] != self.transmitter:
            problems.append(("signature.claims", f"iss {payload['iss']} is not the transmitter's organisation"))
        if "aud" in payload and payload["aud"] != self.signer.organisation_id:
            problems.append(("signature.claims", f"aud {payload['aud']} is not the receiver's organisation"))
        if "iat" in payload:
            iat = numeric(payload["iat"])
            if iat is None or abs(self.clock().timestamp() - iat) > IAT_TOLERANCE:
                problems.append(("signature.claims", f"iat {payload['iat']} is not within 60 seconds of the receiver's clock"))
        if "jti" in payload:
            jti = payload["jti"]
            if not (isinstance(jti, str) and UUID4_RE.match(jti)):
                problems.append(("signature.claims", "jti is not a version 4 UUID"))
            elif jti in self.seen:
                problems.append(("signature.claims", f"jti {jti} was already used"))
            else:
                self.seen.add(jti)
        return Check(problems, strip(payload))
