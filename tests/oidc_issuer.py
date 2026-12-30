"""A test OIDC issuer: generated keys, discovery and JWKS behind an httpx mock (1.12)."""

from __future__ import annotations

import json
import time
from typing import Any

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

ISSUER = "https://sso.test/realms/test"
DISCOVERY = f"{ISSUER}/.well-known/openid-configuration"
JWKS = f"{ISSUER}/certs"


class TestIssuer:
    __test__ = False  # not a test class

    def __init__(self) -> None:
        self.keys: dict[str, rsa.RSAPrivateKey] = {}
        self.add_key("k1")
        self.down = False
        self.issuer = ISSUER  # `iss`, which need not match the discovery URL
        self.requests: list[str] = []
        self.transport = httpx.MockTransport(self._handle)

    def add_key(self, kid: str) -> None:
        self.keys[kid] = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requests.append(url)
        if self.down:
            raise httpx.ConnectError("down", request=request)
        if url == DISCOVERY:
            return httpx.Response(
                200,
                json={
                    "issuer": self.issuer,
                    "jwks_uri": JWKS,
                    "authorization_endpoint": f"{ISSUER}/auth",
                    "token_endpoint": f"{ISSUER}/token",
                    "end_session_endpoint": f"{ISSUER}/logout",
                },
            )
        if url == JWKS:
            keys = []
            for kid, key in self.keys.items():
                jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
                keys.append({**jwk, "kid": kid, "use": "sig", "alg": "RS256"})
            return httpx.Response(200, json={"keys": keys})
        return httpx.Response(404)

    def token(self, kid: str = "k1", alg: str = "RS256", **claims: Any) -> str:
        now = int(time.time())
        body: dict[str, Any] = {
            "iss": self.issuer,
            "sub": "alice-sub",
            "aud": "pg-retrieve",
            "iat": now,
            "exp": now + 300,
            "preferred_username": "alice",
            "name": "Alice Example",
            "email": "alice@example.org",
            "groups": ["delphi", "ops"],
        }
        body.update(claims)
        body = {k: v for k, v in body.items() if v is not None}
        return jwt.encode(body, self.keys[kid], algorithm=alg, headers={"kid": kid})


def issuer_config(**extra: Any) -> dict[str, Any]:
    return {
        "discovery": DISCOVERY,
        "audiences": ["pg-retrieve"],
        "groups": [{"source": "claim", "path": "groups", "prefix": "sso:"}],
        **extra,
    }
