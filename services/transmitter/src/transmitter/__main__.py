"""Entry point: python -m transmitter (settings from the environment)."""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import uvicorn

from . import jws
from .app import create_app
from .security import KeycloakClient, Settings, Verifier, parse_defects


def verifier() -> Verifier | None:
    """The resource server's checks, when TRANSMITTER_ISSUER is set. The Secret with its
    credentials may come after the pod (make security-deploy restarts it then)."""
    issuer = os.environ.get("TRANSMITTER_ISSUER")
    if not issuer:
        return None
    client_id = os.environ.get("TRANSMITTER_CLIENT_ID", "ofar-transmitter")
    keycloak = KeycloakClient(Settings(issuer, client_id, Path(os.environ.get("TRANSMITTER_SECURITY_DIR", "/security"))))
    return Verifier(issuer=issuer, audience=client_id, jwks=keycloak.jwks, introspect=keycloak.introspect,
                    clock=lambda: datetime.now(timezone.utc),
                    defects=parse_defects(os.environ.get("TRANSMITTER_DEFECTS")))


def security_dir() -> Path:
    return Path(os.environ.get("TRANSMITTER_SECURITY_DIR", "/security"))


def signer() -> jws.Signer | None:
    """The transmitter's signing key of the Payments API (transmitter-signing.jwks.json, made by
    the PKI); without it, one made on the spot (the tests in process, a cluster before
    make auth-deploy)."""
    path = security_dir() / "transmitter-signing.jwks.json"
    if not path.exists():
        return None
    entry = json.loads(path.read_text())
    return jws.Signer.from_jwk(entry["organisation_id"], entry["keys"][0])


def main() -> None:
    app = create_app(
        seed=int(os.environ.get("TRANSMITTER_SEED", "42")),
        customers=int(os.environ.get("TRANSMITTER_CUSTOMERS", "5")),
        companies=int(os.environ.get("TRANSMITTER_COMPANIES", "3")),
        limits=os.environ.get("TRANSMITTER_LIMITS"),
        verifier=verifier(),
        seed_client=os.environ.get("TRANSMITTER_SEED_CLIENT") or None,
        signer=signer(),
        directory=jws.Directory.load(security_dir() / "directory.json"),
        settlement=timedelta(seconds=float(os.environ.get("TRANSMITTER_SETTLEMENT_SECONDS", "2"))),
        audiences=tuple(a.strip() for a in os.environ.get("TRANSMITTER_PAYMENT_AUDIENCES", "").split(",") if a.strip()),
    )
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), log_level="info")


if __name__ == "__main__":
    main()
