"""What a search covers: readable collections, each with its index, and the filters
(docs/spec.md 13.2)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from psycopg import AsyncConnection

from pg_retrieve.auth import store as auth_store
from pg_retrieve.auth.model import Caller, Role, matches
from pg_retrieve.documents.store import collection_profile
from pg_retrieve.indexes.store import Index, IndexingError
from pg_retrieve.indexes.store import get as get_index
from pg_retrieve.search.filters import FilterError, Predicate, compile_filters


class ScopeError(Exception):
    def __init__(self, status: int, error: str, message: str, **detail: Any) -> None:
        super().__init__(message)
        self.status = status
        self.error = error
        self.message = message
        self.detail = detail


@dataclass(frozen=True)
class Target:
    """One collection and the index that answers for it."""

    collection_id: int
    collection: str
    index: Index
    profile: dict[str, Any]
    role: Role = Role.READ  # the caller's effective role on it


@dataclass(frozen=True)
class Scope:
    targets: list[Target]
    filter: Predicate


async def resolve(
    conn: AsyncConnection[Any],
    caller: Caller,
    collections: Sequence[str] | None,
    filters: Mapping[str, Any] | None,
) -> Scope:
    visible = await auth_store.visible_collections(conn, caller)
    if collections:
        names: list[str] = []
        for pattern in collections:
            found = [n for n in visible if matches(pattern, n)]
            if not found and not pattern.endswith("/*"):
                raise ScopeError(404, "not_found", f"collection {pattern} not found")
            names += [n for n in found if n not in names]
    else:
        names = list(visible)

    targets: list[Target] = []
    for name in names:
        coll, role = visible[name]
        try:
            index = await get_index(conn, coll.id)
        except IndexingError:  # the collection was deleted a moment ago
            continue
        profile = await collection_profile(conn, coll.id)
        targets.append(Target(coll.id, name, index, profile, role))

    declared: dict[str, str] = {}
    for t in targets:
        for field, spec in t.profile.get("fields", {}).items():
            kind = str(spec.get("type"))
            if declared.setdefault(field, kind) != kind:
                raise ScopeError(
                    422, "invalid_filter", f"{field}: declared with different types in scope"
                )
    try:
        predicate = compile_filters(filters, declared, [t.profile for t in targets])
    except FilterError as exc:
        raise ScopeError(422, "invalid_filter", str(exc)) from exc
    return Scope(targets, predicate)
