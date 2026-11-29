"""Fixtures: the pinned specifications (openapi-core), a controllable clock and a client that
validates every request and response against the specification of the API it calls.

The Payments API's bodies are signed JWTs (application/jwt), which openapi-core does not read:
its specification is loaded with application/jwt read as application/json, and the client
signs the requests and verifies the responses (signature, iss, aud), validating the messages
without their claims."""

from __future__ import annotations

import json as jsonlib
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import jwt as pyjwt
import pytest
import yaml
from fastapi.testclient import TestClient
from openapi_core import OpenAPI
from openapi_core.datatypes import RequestParameters
from werkzeug.datastructures import Headers, ImmutableMultiDict

from transmitter import jws
from transmitter.app import ACCOUNTS, CONSENTS, DEFAULT_RECEIVER, PAYMENTS, create_app

REPO = Path(__file__).resolve().parents[3]
SPECS = Path(os.environ.get("SPECS_DIR", REPO / "specs" / "upstream"))
SPEC_FILES = {CONSENTS: "consents-3.3.1.yml", ACCOUNTS: "accounts-2.4.2.yml", PAYMENTS: "payments-5.0.0.yml"}
JWT = "application/jwt"
# The specifications' production server; requests are validated as if sent there.
SPEC_HOST = "https://api.banco.com.br"
START = datetime(2026, 11, 16, 12, 0, 0, tzinfo=timezone.utc)


def load_spec(name: str) -> OpenAPI:
    path = SPECS / name
    if not path.exists():
        pytest.exit(f"{path} not found: run `make specs` at the repository root", returncode=2)
    with open(path, encoding="utf-8-sig") as f:  # the Consents file starts with a BOM
        return OpenAPI.from_dict(as_json(yaml.safe_load(f)))


def as_json(node):
    """The specification with application/jwt bodies read as JSON (their decoded messages)."""
    if isinstance(node, dict):
        return {("application/json" if k == JWT else k): as_json(v) for k, v in node.items()}
    if isinstance(node, list):
        return [as_json(v) for v in node]
    return node


@pytest.fixture(scope="session")
def specs() -> dict[str, OpenAPI]:
    return {prefix: load_spec(name) for prefix, name in SPEC_FILES.items()}


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs) -> None:
        self.now += timedelta(**kwargs)


class SpecRequest:
    def __init__(self, method: str, url: str, headers: dict, body: bytes | None, content_type: str) -> None:
        parts = urlsplit(url)
        self.host_url, self.path, self.method = SPEC_HOST, parts.path, method.lower()
        query = [tuple(p.split("=", 1)) for p in parts.query.split("&") if p]
        from urllib.parse import unquote_plus
        self.parameters = RequestParameters(
            query=ImmutableMultiDict([(unquote_plus(k), unquote_plus(v)) for k, v in query]),
            header=Headers(headers),
        )
        self.body, self.content_type = body, content_type


class SpecResponse:
    def __init__(self, response, message: dict | None = None) -> None:
        self.status_code = response.status_code
        self.headers = Headers(list(response.headers.items()))
        self.content_type = response.headers.get("content-type", "")
        self.data = response.content or None
        if message is not None:
            self.content_type, self.data = "application/json", jsonlib.dumps(message).encode()


class CheckedClient:
    """TestClient wrapper: every call to a specified path is validated against its spec."""

    def __init__(self, client: TestClient, specs: dict[str, OpenAPI], clock=None, receiver: jws.Signer | None = None,
                 transmitter: jws.Signer | None = None) -> None:
        self.client, self.specs = client, specs
        self.clock, self.receiver, self.transmitter = clock, receiver, transmitter
        self.last_message: dict | None = None

    def spec_for(self, path: str) -> OpenAPI | None:
        return next((spec for prefix, spec in self.specs.items() if path.startswith(prefix)), None)

    def call(self, method: str, url: str, token: str | None = "client-credentials", json=None,
             headers: dict | None = None, check_request: bool = True, signed: dict | None = None,
             raw: str | None = None):
        """`signed`: a Payments message, signed by the receiver for the URL called (or `raw`, a
        body sent as it is, as application/jwt)."""
        sent = {"x-fapi-interaction-id": str(uuid.uuid4())}
        if token is not None:
            sent["Authorization"] = f"Bearer {token}"
        if json is not None:
            sent["Content-Type"] = "application/json"
        content = None
        if signed is not None:
            raw = self.receiver.sign(signed, f"http://testserver{urlsplit(url).path}", self.clock())
        if raw is not None:
            sent["Content-Type"], content = JWT, raw
        sent.update(headers or {})
        sent = {k: v for k, v in sent.items() if v is not None}
        response = self.client.request(method, url, headers=sent, json=json, content=content)
        self.last_message = None
        spec = self.spec_for(urlsplit(url).path)
        if spec is not None:
            body = response.request.content or None
            content_type = sent.get("Content-Type", "")
            if signed is not None:
                body, content_type = jsonlib.dumps(signed).encode(), "application/json"
            request = SpecRequest(method, str(response.request.url), sent, body, content_type)
            if check_request:
                spec.validate_request(request)
            message = None
            if response.headers.get("content-type", "").startswith(JWT):
                message = self.verified(response.text)
                self.last_message = message
            spec.validate_response(request, SpecResponse(response, message))
            if "x-fapi-interaction-id" in sent and response.status_code != 400:
                assert response.headers["x-fapi-interaction-id"] == sent["x-fapi-interaction-id"]
        return response

    def get(self, url: str, **kwargs):
        return self.call("GET", url, **kwargs)

    def post(self, url: str, **kwargs):
        return self.call("POST", url, **kwargs)

    def delete(self, url: str, **kwargs):
        return self.call("DELETE", url, **kwargs)

    def patch(self, url: str, **kwargs):
        return self.call("PATCH", url, **kwargs)

    def verified(self, token: str) -> dict:
        """A response's message, signed by the transmitter for the receiver."""
        key = jws.Directory.from_jwks({self.transmitter.organisation_id: self.transmitter.public_jwks()})
        header = jws.header(token)
        assert header == {"alg": "PS256", "kid": self.transmitter.kid, "typ": "JWT"}
        claims = pyjwt.decode(token, key.key(self.transmitter.organisation_id, header["kid"]), algorithms=["PS256"],
                              audience=self.receiver.organisation_id, options={"verify_iat": False})
        assert claims["iss"] == self.transmitter.organisation_id
        assert jws.UUID4_RE.match(claims["jti"]) and abs(claims["iat"] - self.clock().timestamp()) <= 1
        return jws.strip(claims)


@pytest.fixture
def clock() -> Clock:
    return Clock(START)


@pytest.fixture(scope="session")
def keys() -> dict[str, jws.Signer]:
    """The receiver's (the stand-in's default organisation) and the transmitter's signing keys."""
    return {"receiver": jws.Signer.generate(DEFAULT_RECEIVER, "receiver-sig"),
            "transmitter": jws.Signer.generate(str(uuid.uuid4()), "transmitter-msg")}


@pytest.fixture
def app(clock, keys):
    directory = jws.Directory.from_jwks({DEFAULT_RECEIVER: keys["receiver"].public_jwks()})
    return create_app(seed=42, customers=5, clock=clock, signer=keys["transmitter"], directory=directory)


@pytest.fixture
def api(app, specs, clock, keys) -> CheckedClient:
    return CheckedClient(TestClient(app), specs, clock, keys["receiver"], keys["transmitter"])


@pytest.fixture
def seed(api) -> dict:
    return api.client.get("/mock/seed").json()
