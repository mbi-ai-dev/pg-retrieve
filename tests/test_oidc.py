"""The OIDC verifier without a database (docs/spec.md 1.12)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Coroutine
from typing import Any

import jwt
import pytest
from oidc_issuer import DISCOVERY, ISSUER, JWKS, TestIssuer, issuer_config

from pg_retrieve.auth.oidc import (
    InvalidTokenError,
    IssuerUnavailableError,
    Verifier,
    claim_groups,
    looks_like_jwt,
)
from pg_retrieve.config import AuthConfig


def run[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


def verifier(idp: TestIssuer, **extra: Any) -> Verifier:
    auth = AuthConfig.model_validate(
        {"providers": ["token", "oidc"], "issuers": {"test": issuer_config(**extra)}}
    )
    return Verifier(auth, idp.transport)


def test_valid_token_is_verified_once() -> None:
    idp = TestIssuer()
    v = verifier(idp)

    async def go() -> None:
        await v.load_all()
        first = await v.verify(idp.token())
        assert first.issuer == "test"
        assert first.fresh
        assert first.claims["sub"] == "alice-sub"
        fetched = len(idp.requests)
        again = await v.verify(idp.token(jti="other"))
        assert again.fresh  # a different token string is a new sign-in
        assert len(idp.requests) == fetched  # keys were cached

    run(go())


def test_remembered_token_is_not_a_sign_in() -> None:
    idp = TestIssuer()
    v = verifier(idp)
    token = idp.token()

    async def go() -> None:
        assert (await v.verify(token)).fresh
        assert not (await v.verify(token)).fresh

    run(go())
    assert idp.requests == [DISCOVERY, JWKS]  # loaded on demand, once


@pytest.mark.parametrize(
    "claims",
    [
        {"aud": "someone-else"},
        {"exp": int(time.time()) - 3600},
        {"iss": "https://elsewhere.test"},
        {"sub": None},
        {"nbf": int(time.time()) + 3600},
    ],
)
def test_invalid_claims_are_rejected(claims: dict[str, Any]) -> None:
    idp = TestIssuer()
    v = verifier(idp)
    with pytest.raises(InvalidTokenError):
        run(v.verify(idp.token(**claims)))


def test_audience_list_and_leeway() -> None:
    idp = TestIssuer()
    v = verifier(idp, audiences=["ui", "pg-retrieve"])
    run(v.verify(idp.token(aud=["agent", "pg-retrieve"], exp=int(time.time()) - 30)))


def test_symmetric_and_unsigned_tokens_are_refused() -> None:
    idp = TestIssuer()
    v = verifier(idp)
    claims = {"iss": ISSUER, "sub": "x", "aud": "pg-retrieve", "exp": int(time.time()) + 60}
    hs = jwt.encode(claims, "a-shared-secret-of-enough-length-32b", algorithm="HS256",
                    headers={"kid": "k1"})  # fmt: skip
    unsigned = jwt.encode(claims, "", algorithm="none", headers={"kid": "k1"})
    for token in (hs, unsigned):
        with pytest.raises(InvalidTokenError):
            run(v.verify(token))
    with pytest.raises(ValueError, match="refused algorithms"):
        AuthConfig.model_validate({"issuers": {"t": issuer_config(algorithms=["HS256"])}})


def test_key_rotation_is_picked_up_but_not_hammered(monkeypatch: pytest.MonkeyPatch) -> None:
    idp = TestIssuer()
    v = verifier(idp)
    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])  # the module oidc uses

    async def go() -> None:
        await v.load_all()
        idp.add_key("k2")
        clock[0] += 61
        assert (await v.verify(idp.token(kid="k2"))).fresh  # one refetch finds k2
        fetched = len(idp.requests)
        bogus = idp.token(kid="k2").split(".")
        header = jwt.utils.base64url_encode(b'{"alg":"RS256","kid":"nope"}').decode()
        for _ in range(5):
            with pytest.raises(InvalidTokenError):
                await v.verify(".".join([header, bogus[1], bogus[2]]))
        assert len(idp.requests) == fetched  # within the minute: no refetch

    run(go())


def test_unreachable_issuer_is_unavailable_not_invalid() -> None:
    idp = TestIssuer()
    idp.down = True
    v = verifier(idp)

    async def go() -> None:
        await v.load_all()
        assert v.status() == {"test": "unavailable"}
        with pytest.raises(IssuerUnavailableError):
            await v.verify(idp.token())

    run(go())


@pytest.mark.parametrize("iss", [f"{ISSUER}/", "https://sso.test/"])
def test_an_issuer_down_at_start_is_found_once_it_is_back(
    iss: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Authentik's `iss` ends in a slash, or names the host only."""
    idp = TestIssuer()
    idp.issuer, idp.down = iss, True
    v = verifier(idp)
    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    async def go() -> None:
        await v.load_all()
        if iss == f"{ISSUER}/":  # recognised even while it is down
            with pytest.raises(IssuerUnavailableError):
                await v.verify(idp.token())
        idp.down = False
        fetched = len(idp.requests)
        with pytest.raises((IssuerUnavailableError, InvalidTokenError)):
            await v.verify(idp.token())
        assert len(idp.requests) == fetched  # within the minute: no request
        clock[0] += 61
        assert (await v.verify(idp.token())).issuer == "test"
        with pytest.raises(InvalidTokenError):  # once read, the issuer counts exactly
            await v.verify(idp.token(iss=iss.rstrip("/")))

    run(go())


def test_claim_groups_and_jwt_form() -> None:
    claims = {"groups": ["a", "", 3], "realm_access": {"roles": "admin"}}
    assert claim_groups(claims, "groups", "sso:") == {"sso:a"}
    assert claim_groups(claims, "realm_access.roles", "r:") == {"r:admin"}
    assert claim_groups(claims, "missing", "x:") == set()
    assert looks_like_jwt("a.b.c")
    assert not looks_like_jwt("pgr_abc")
    assert not looks_like_jwt("a..c")


def test_audience_shorthand() -> None:
    auth = AuthConfig.model_validate(
        {"issuers": {"t": {"discovery": DISCOVERY, "audiences": "pg-retrieve"}}}
    )
    assert auth.issuers["t"].audiences == ["pg-retrieve"]
