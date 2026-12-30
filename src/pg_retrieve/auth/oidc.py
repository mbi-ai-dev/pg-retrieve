"""OIDC bearer tokens: discovery, keys and JWT checks (docs/spec.md 1.3, 1.12).

The issuer of a token is chosen by its `iss` among the configured issuers; nothing a
token names is ever fetched. Discovery documents and JWKS are fetched with httpx,
cached, and refetched at most once a minute per issuer. A verified token is remembered
until its `exp`, so its signature is checked once per token and process.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx
import jwt

from pg_retrieve.config import AuthConfig, IssuerConfig

log = logging.getLogger("pg_retrieve.auth.oidc")

REFETCH_INTERVAL_S = 60.0
WELL_KNOWN = "/.well-known/openid-configuration"

# the algorithms a key type can verify; HS* and none are never among them (1.12)
_KEY_ALGORITHMS = {
    "RSA": {"RS256", "RS384", "RS512", "PS256", "PS384", "PS512"},
    "EC": {"ES256", "ES384", "ES512", "ES256K"},
    "OKP": {"EdDSA"},
}


class InvalidTokenError(Exception):
    """The token is not a valid JWT of a configured issuer; the reason is for the log."""


class IssuerUnavailableError(Exception):
    """The token's issuer cannot be reached, so the token cannot be checked (503)."""

    def __init__(self, issuer: str) -> None:
        super().__init__(f"issuer {issuer} is unavailable")
        self.issuer = issuer


@dataclass(frozen=True)
class Verified:
    """A verified token: the issuer's configured name and the token's claims."""

    issuer: str
    claims: Mapping[str, Any]
    fresh: bool  # verified now rather than remembered: this request is a sign-in (1.12)


@dataclass
class Issuer:
    """One configured issuer with its discovery document and keys."""

    name: str
    config: IssuerConfig
    issuer_url: str = ""  # from discovery; until then derived from the discovery URL
    jwks_uri: str | None = None
    keys: dict[str, jwt.PyJWK] = field(default_factory=dict)
    loaded: bool = False
    last_fetch: float = -REFETCH_INTERVAL_S
    error: str | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def __post_init__(self) -> None:
        url = self.config.discovery
        self.issuer_url = url[: -len(WELL_KNOWN)] if url.endswith(WELL_KNOWN) else url

    @property
    def status(self) -> str:
        return "ok" if self.loaded and self.error is None else "unavailable"

    def can_fetch(self) -> bool:
        return time.monotonic() - self.last_fetch >= REFETCH_INTERVAL_S


class Verifier:
    """The `oidc` provider's checks, shared by every request of a process."""

    def __init__(self, auth: AuthConfig, transport: httpx.AsyncBaseTransport | None = None):
        self.issuers = {n: Issuer(n, c) for n, c in auth.issuers.items()}
        self.cache_size = auth.oidc_cache_size
        self._cache: OrderedDict[bytes, tuple[str, Mapping[str, Any], float]] = OrderedDict()
        self.client = httpx.AsyncClient(transport=transport, follow_redirects=False)

    async def close(self) -> None:
        await self.client.aclose()

    # discovery and keys ------------------------------------------------------------

    async def load_all(self) -> None:
        """Fetch every issuer's discovery document and keys; failures only warn."""
        await asyncio.gather(*(self._load(i, force=True) for i in self.issuers.values()))

    async def _load(self, issuer: Issuer, force: bool = False) -> None:
        async with issuer.lock:
            if not force and not issuer.can_fetch():
                return
            issuer.last_fetch = time.monotonic()
            timeout = issuer.config.timeout_ms / 1000
            try:
                if not issuer.loaded:
                    doc = await self._get_json(issuer.config.discovery, timeout)
                    issuer.issuer_url = _required(doc, "issuer")
                    issuer.jwks_uri = _required(doc, "jwks_uri")
                assert issuer.jwks_uri is not None
                jwks = await self._get_json(issuer.jwks_uri, timeout)
                issuer.keys = _keys(jwks)
                issuer.loaded = True
                issuer.error = None
            except (httpx.HTTPError, ValueError, jwt.PyJWKError) as exc:
                issuer.error = type(exc).__name__
                log.warning(
                    "oidc issuer unavailable",
                    extra={"issuer": issuer.name, "error": issuer.error},
                )

    async def _get_json(self, url: str, timeout: float) -> dict[str, Any]:
        r = await self.client.get(url, timeout=timeout)
        r.raise_for_status()
        data = r.json()
        if not isinstance(data, dict):
            raise ValueError(f"{url}: expected a JSON object")
        return data

    async def _issuer(self, iss: Any) -> Issuer:
        """The issuer a token names; one not read yet may turn out to be it (1.12)."""
        if (found := self._match(iss)) is None:
            unread = [i for i in self.issuers.values() if not i.loaded]
            await asyncio.gather(*(self._load(i) for i in unread))
            found = self._match(iss)
        if found is None:
            raise InvalidTokenError("unknown issuer")
        return found

    def _match(self, iss: Any) -> Issuer | None:
        for i in self.issuers.values():
            if i.issuer_url == iss:
                return i
        if isinstance(iss, str):
            for i in self.issuers.values():
                if not i.loaded and i.issuer_url.rstrip("/") == iss.rstrip("/"):
                    return i
        return None

    async def _key(self, issuer: Issuer, kid: str | None) -> jwt.PyJWK:
        if not issuer.loaded or (kid not in issuer.keys and issuer.can_fetch()):
            await self._load(issuer)
        if not issuer.loaded:
            raise IssuerUnavailableError(issuer.name)
        if kid is None:
            if len(issuer.keys) != 1:
                raise InvalidTokenError("no kid and not exactly one key")
            return next(iter(issuer.keys.values()))
        key = issuer.keys.get(kid)
        if key is None:
            raise InvalidTokenError("unknown kid")
        return key

    # tokens --------------------------------------------------------------------------

    async def verify(self, token: str) -> Verified:
        """The issuer and claims of a valid token, else one of the two errors above."""
        digest = hashlib.sha256(token.encode()).digest()
        hit = self._cache.get(digest)
        if hit is not None:
            name, claims, exp = hit
            if exp > time.time():
                self._cache.move_to_end(digest)
                return Verified(name, claims, fresh=False)
            del self._cache[digest]
        try:
            header = jwt.get_unverified_header(token)
            unverified = jwt.decode(token, options={"verify_signature": False})
        except jwt.PyJWTError as exc:
            raise InvalidTokenError(f"malformed: {type(exc).__name__}") from exc
        iss = unverified.get("iss")
        issuer = await self._issuer(iss)
        key = await self._key(issuer, header.get("kid"))
        cfg = issuer.config
        allowed = [a for a in cfg.algorithms if a in _KEY_ALGORITHMS.get(key.key_type or "", set())]
        if not allowed:
            raise InvalidTokenError("no configured algorithm fits the key")
        try:
            claims = jwt.decode(
                token,
                key.key,
                algorithms=allowed,
                audience=cfg.audiences,
                issuer=issuer.issuer_url,
                leeway=cfg.leeway,
                options={"require": ["exp", "iss", "sub", "aud"]},
            )
        except jwt.PyJWTError as exc:
            raise InvalidTokenError(type(exc).__name__) from exc
        if not isinstance(claims.get("sub"), str) or not claims["sub"]:
            raise InvalidTokenError("sub is not a string")
        if self.cache_size:
            self._cache[digest] = (issuer.name, claims, float(claims["exp"]))
            while len(self._cache) > self.cache_size:
                self._cache.popitem(last=False)
        return Verified(issuer.name, claims, fresh=True)

    def status(self) -> dict[str, str]:
        return {name: i.status for name, i in self.issuers.items()}


def looks_like_jwt(value: str) -> bool:
    parts = value.split(".")
    return len(parts) == 3 and all(parts)


def claim(claims: Mapping[str, Any], path: str) -> Any:
    """A claim by dotted path (`realm_access.roles`), or None."""
    value: Any = claims
    for part in path.split("."):
        if not isinstance(value, Mapping):
            return None
        value = value.get(part)
    return value


def claim_groups(claims: Mapping[str, Any], path: str, prefix: str) -> set[str]:
    """The group names under `path`, a list of strings or one string, with `prefix`."""
    value = claim(claims, path)
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return set()
    return {prefix + v for v in value if isinstance(v, str) and v}


def _required(doc: Mapping[str, Any], key: str) -> str:
    value = doc.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"discovery document without {key}")
    return value


def _keys(jwks: Mapping[str, Any]) -> dict[str, jwt.PyJWK]:
    """Signing keys by `kid`; keys for encryption or of unknown types are skipped."""
    out: dict[str, jwt.PyJWK] = {}
    raw = jwks.get("keys")
    if not isinstance(raw, list):
        raise ValueError("JWKS without keys")
    for i, data in enumerate(raw):
        if not isinstance(data, dict) or data.get("use", "sig") != "sig":
            continue
        try:
            key = jwt.PyJWK(data)
        except jwt.PyJWKError:
            continue
        out[str(data.get("kid", f"#{i}"))] = key
    return out
