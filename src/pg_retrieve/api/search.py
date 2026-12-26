"""`POST /search` (docs/spec.md 11.3, 13)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from pg_retrieve.api.deps import CallerDep, ServiceDep
from pg_retrieve.api.errors import service_error
from pg_retrieve.search import pipeline
from pg_retrieve.search.pipeline import SearchRequest
from pg_retrieve.search.scope import ScopeError

router = APIRouter()


@router.post("/search")
async def search(body: SearchRequest, who: CallerDep, svc: ServiceDep) -> dict[str, Any]:
    try:
        return await pipeline.search(svc.search_context(), who, body)
    except ScopeError as exc:
        raise service_error(exc) from exc
