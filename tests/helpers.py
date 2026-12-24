"""Helpers for the API tests; the fixtures that use them are in conftest.py."""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from typing import Any

from fastapi.testclient import TestClient

Cli = Callable[..., str]
HOST = "http://testserver"
API = f"{HOST}/v1"
"""What `client` puts before a path; the probes and MCP are outside it (docs/spec.md 11.1)."""


def token_for(run_cli: Cli, subject: str, *extra: str) -> str:
    """A new token for `subject`, creating the principal when it does not exist."""
    with contextlib.suppress(AssertionError):
        run_cli("principal", "create", subject)
    return run_cli("token", "create", subject, "--label", "test", *extra).splitlines()[0]


def h(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def make_collection(client: TestClient, root: str, name: str) -> None:
    r = client.post("/collections", json={"name": name, "description": name}, headers=h(root))
    assert r.status_code == 201, r.text


def rebuild(client: TestClient, root: str, name: str, **settings: Any) -> dict[str, Any]:
    """Change the settings of the collection's index (3.5)."""
    r = client.post(f"/collections/{name}/index:rebuild", json=settings, headers=h(root))
    assert r.status_code == 200, r.text
    out: dict[str, Any] = r.json()
    return out
