"""Listing documents and fetching chunks over HTTP (docs/spec.md 4.9, 11.2, 11.4).

The bodies match the MCP tools `list_documents` and `get_chunk`, so the two cannot drift.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict, Field

from pg_retrieve import reading
from pg_retrieve.api.deps import CallerDep, ConnDep, ServiceDep
from pg_retrieve.api.errors import service_error
from pg_retrieve.search.scope import ScopeError

router = APIRouter()


class ListRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    collections: list[str] | None = None
    filters: dict[str, Any] | None = None
    sort: str = "doc_id"
    fields: list[str] | None = None
    limit: int = Field(20, ge=1, le=100)
    cursor: str | None = None


@router.post("/documents:list")
async def list_documents(body: ListRequest, who: CallerDep, conn: ConnDep) -> dict[str, Any]:
    try:
        return await reading.list_documents(conn, who, **body.model_dump())
    except ScopeError as exc:
        raise service_error(exc) from exc


@router.get("/chunks/{chunk_id}")
async def get_chunk(
    chunk_id: str,
    who: CallerDep,
    conn: ConnDep,
    svc: ServiceDep,
    fields: Annotated[str | None, Query(description="comma-separated field names")] = None,
    text: Literal["full", "snippet"] = "full",
) -> dict[str, Any]:
    names = [f for f in (fields or "").split(",") if f]
    try:
        return await reading.get_chunk(
            conn, who, chunk_id, fields=names, text=text,
            snippet_chars=svc.config.search.snippet_chars,
            restricted=svc.config.access.restricted_text,
        )  # fmt: skip
    except ScopeError as exc:
        raise service_error(exc) from exc
