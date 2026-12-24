"""Paths of the HTTP API: version, prefix, probes and MCP (docs/spec.md 11.1)."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from helpers import HOST, h, make_collection
from pydantic import ValidationError
from test_reading import MCP

from pg_retrieve.client import Client
from pg_retrieve.config import Config

LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}


@pytest.fixture(params=["", "/api", "/kb/search-api"])
def prefix(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture
def config_overrides(prefix: str) -> dict[str, Any]:
    return {"server": {"path_prefix": prefix}}


@pytest.mark.db
def test_paths(client: TestClient, root: str, prefix: str) -> None:
    client.base_url = f"{HOST}{prefix}/v1"
    make_collection(client, root, "delphi/notes")
    with Client(f"{HOST}{prefix}/", root, http=client) as api:
        put = api.put_document("delphi/notes", "a", "# A\n\ntext\n")
        assert put["state"] == "ready"
        assert api.get_document("delphi/notes", "a")["title"] == "A"
    base = f"{HOST}{prefix}/v1"
    assert client.get(f"{base}/info", headers=h(root)).status_code == 200
    spec = client.get(f"{base}/openapi.json").json()
    assert f"{prefix}/v1/search" in spec["paths"]
    outside = {p for p in spec["paths"] if not p.startswith(f"{prefix}/v1/")}
    assert outside == {"/health", "/ready"}
    # neither the version nor the prefix applies to the probes and to MCP
    assert client.get(f"{HOST}/health").status_code == 200
    assert client.get(f"{HOST}/ready").status_code == 200
    r = client.post(f"{HOST}/mcp", json=LIST, headers={**MCP, **h(root)})
    assert r.status_code == 200, r.text
    # and nothing answers without them
    for path in ("/me", "/collections", "/openapi.json", f"{prefix}/me", "/v2/me"):
        assert client.get(f"{HOST}{path}", headers=h(root)).status_code == 404, path
    if prefix:
        assert client.get(f"{HOST}/v1/me", headers=h(root)).status_code == 404


@pytest.mark.parametrize("bad", ["api", "/", "/api/", "/a//b", "/a b", "/{x}"])
def test_prefix_is_checked(bad: str) -> None:
    with pytest.raises(ValidationError):
        Config.model_validate({"server": {"path_prefix": bad}})


@pytest.mark.parametrize("path", ["/", "/health", "/ready", "/api/v1", "/api/v1/mcp"])
def test_mcp_path_must_be_free(path: str) -> None:
    with pytest.raises(ValidationError, match="is taken"):
        Config.model_validate({"server": {"path_prefix": "/api"}, "mcp": {"path": path}})
