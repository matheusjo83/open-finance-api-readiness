"""The signed messages of the Payments API as the proxy handles them (decision 56).

Every Payments response but the errors other than 422 is a compact JWS signed by the
transmitter (PS256, `kid`, `typ` JWT; claims aud, iss, jti, iat around the message). The proxy
reads the payload without checking it, and a defect that changes a message signs it again with
the transmitter's own key (TRANSMITTER_SIGNING_KEY: the PKI's transmitter-signing.jwks.json),
so a business defect is a well-signed message and only the signature classes break the
signature.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

ALGORITHM = "PS256"
JWT = "application/jwt"
CLAIMS = ("aud", "iss", "jti", "iat")


def is_signed(content_type: str | None) -> bool:
    return (content_type or "").split(";")[0].strip().lower() == JWT


def decode(token: bytes | str | None) -> dict | None:
    """The payload of a compact JWS, unchecked; None if the body is not one."""
    if not token:
        return None
    text = token.decode("ascii", "replace") if isinstance(token, bytes) else token
    try:
        payload = jwt.decode(text.strip(), options={"verify_signature": False})
    except jwt.PyJWTError:
        return None
    return payload if isinstance(payload, dict) else None


def strip(payload: dict) -> dict:
    """The message without the JWT claims."""
    return {k: v for k, v in payload.items() if k not in CLAIMS}


def _segment(value: dict) -> str:
    raw = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def unsigned(payload: dict) -> str:
    """The payload as a JWS with `alg` none and no signature (RFC 7519, section 6)."""
    return f"{_segment({'alg': 'none', 'typ': 'JWT'})}.{_segment(payload)}."


@dataclass
class Signer:
    """The transmitter's signing key, as the proxy holds it."""

    kid: str
    key: Any

    @classmethod
    def load(cls, path: Path) -> Signer | None:
        """From transmitter-signing.jwks.json ({"organisation_id", "keys": [private JWK]})."""
        if not path.exists():
            return None
        entry = json.loads(path.read_text())
        jwk = entry["keys"][0]
        return cls(jwk["kid"], jwt.PyJWK(jwk).key)

    @staticmethod
    def other_key() -> Any:
        return rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def sign(self, payload: dict, kid: str | None = None, key: Any = None) -> str:
        return jwt.encode(payload, key or self.key, algorithm=ALGORITHM, headers={"kid": kid or self.kid, "typ": "JWT"})
