"""Helpers for the API tests; the fixtures that use them are in conftest.py."""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from typing import Any

from fastapi.testclient import TestClient

from pg_retrieve.config import SERVICE_SETTINGS, IndexConfig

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


def configure(client: TestClient, **index: Any) -> None:
    """Change the `index` section of the running service, as a restart would (3.1)."""
    svc = client.app.state.service  # type: ignore[attr-defined]
    changed = IndexConfig.model_validate({**svc.config.index.model_dump(), **index})
    svc.config = svc.config.model_copy(update={"index": changed})


def rebuild(client: TestClient, root: str, name: str, **settings: Any) -> dict[str, Any]:
    """Change the settings of the collection's index (3.5); those of the service, such as
    `embedding`, by its configuration first."""
    service = {k: settings.pop(k) for k in SERVICE_SETTINGS if k in settings}
    if service:
        configure(client, **service)
        if service.get("embedding"):
            settings["vectors"] = True
    r = client.post(f"/collections/{name}/index:rebuild", json=settings, headers=h(root))
    assert r.status_code == 200, r.text
    out: dict[str, Any] = r.json()
    return out
