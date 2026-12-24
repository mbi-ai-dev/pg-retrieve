"""The aliases of documents: who holds one, who was stored without it (docs/spec.md 7.4).

Callers hold the transaction and the rows of the documents they write. Every change first
locks all aliases it may touch, in one order: those the document has, those it was stored
without and those it wants. Two writes about the same alias therefore follow one another,
and neither can wait for the other in a circle.
"""

from __future__ import annotations

import zlib
from collections.abc import Collection, Iterable, Mapping
from typing import Any

from psycopg import AsyncConnection

Alias = tuple[str, str]

LOCK_CLASS = 0x616C6961  # "alia"; advisory locks (class, bucket)
BUCKETS = 1024
"""Aliases share this many locks, since a large deletion would need more than fit."""


def name(alias: Alias) -> str:
    return f"{alias[0]}:{alias[1]}"


async def holders(
    conn: AsyncConnection[Any], collection_id: int, aliases: Collection[Alias]
) -> dict[Alias, tuple[int, str]]:
    """Id and `doc_id` of the documents that hold any of `aliases`."""
    if not aliases:
        return {}
    cur = await conn.execute(
        "SELECT a.scheme, a.value, d.id, d.doc_id FROM document_aliases a"
        " JOIN documents d ON d.id = a.document_id"
        " JOIN unnest(%s::text[], %s::text[]) AS x(scheme, value)"
        "   ON x.scheme = a.scheme AND x.value = a.value"
        " WHERE a.collection_id = %s",
        (*_columns(aliases), collection_id),
    )
    return {(s, v): (int(i), str(d)) for s, v, i, d in await cur.fetchall()}


async def _lock(conn: AsyncConnection[Any], buckets: Iterable[int]) -> None:
    await conn.execute(
        "SELECT pg_advisory_xact_lock(%s, b) FROM unnest(%s::int[]) AS b",
        (LOCK_CLASS, sorted(set(buckets))),
    )


async def _lock_for(
    conn: AsyncConnection[Any],
    collection_id: int,
    document_ids: list[int],
    wanted: Collection[Alias] = (),
) -> None:
    cur = await conn.execute(
        "SELECT scheme, value FROM document_aliases WHERE document_id = ANY(%(ids)s)"
        " UNION SELECT scheme, value FROM skipped_aliases WHERE document_id = ANY(%(ids)s)",
        {"ids": document_ids},
    )
    aliases = {(str(s), str(v)) for s, v in await cur.fetchall()} | set(wanted)
    await _lock(conn, (_bucket(collection_id, a) for a in aliases))


def _bucket(collection_id: int, alias: Alias) -> int:
    return zlib.crc32(f"{collection_id} {name(alias)}".encode()) % BUCKETS


async def assign(
    conn: AsyncConnection[Any],
    collection_id: int,
    document_id: int,
    given: set[Alias],
    derived: set[Alias],
) -> tuple[dict[Alias, str], dict[Alias, str]]:
    """Make `given` and `derived` the document's aliases, as far as they are free.

    Returns the given ones another document holds, in which case nothing is written and
    the caller rejects the write, and the derived ones, which are left out and recorded;
    both with the holder."""
    wanted = given | derived
    await _lock_for(conn, collection_id, [document_id], wanted)
    held = await holders(conn, collection_id, wanted)
    others = {a: doc_id for a, (i, doc_id) in held.items() if i != document_id}
    conflicts = {a: d for a, d in others.items() if a in given}
    if conflicts:
        return conflicts, {}
    await conn.execute("DELETE FROM skipped_aliases WHERE document_id = %s", (document_id,))
    cur = await conn.execute(
        "DELETE FROM document_aliases a WHERE a.document_id = %s AND NOT EXISTS (SELECT 1"
        " FROM unnest(%s::text[], %s::text[]) AS x(scheme, value)"
        " WHERE x.scheme = a.scheme AND x.value = a.value) RETURNING a.scheme, a.value",
        (document_id, *_columns(wanted)),
    )
    released = [(str(s), str(v)) for s, v in await cur.fetchall()]
    await _insert(conn, "document_aliases", collection_id, document_id, wanted - held.keys())
    await _insert(conn, "skipped_aliases", collection_id, document_id, others)
    await hand_over(conn, collection_id, released)
    return {}, others


async def release(
    conn: AsyncConnection[Any], collection_id: int, document_ids: list[int]
) -> list[Alias]:
    """Take all aliases from documents about to be deleted; `hand_over` them afterwards.

    The caller must not have locked the documents `FOR UPDATE` yet: a write that is
    handing one of them an alias refers to it (`FOR KEY SHARE`) and has to finish."""
    await _lock_for(conn, collection_id, document_ids)
    cur = await conn.execute(
        "DELETE FROM document_aliases WHERE document_id = ANY(%s) RETURNING scheme, value",
        (document_ids,),
    )
    return [(str(s), str(v)) for s, v in await cur.fetchall()]


async def hand_over(
    conn: AsyncConnection[Any], collection_id: int, released: Iterable[Alias]
) -> None:
    """Give each alias to the first document, by `doc_id`, that was stored without it."""
    for scheme, value in sorted(released):
        cur = await conn.execute(
            "SELECT d.id, d.doc_id, d.version FROM skipped_aliases s"
            " JOIN documents d ON d.id = s.document_id"
            " WHERE s.collection_id = %s AND s.scheme = %s AND s.value = %s"
            " ORDER BY d.doc_id LIMIT 1",
            (collection_id, scheme, value),
        )
        row = await cur.fetchone()
        if row is None:
            continue
        await conn.execute(
            "DELETE FROM skipped_aliases WHERE document_id = %s AND scheme = %s AND value = %s",
            (row[0], scheme, value),
        )
        await _insert(conn, "document_aliases", collection_id, row[0], [(scheme, value)])
        await conn.execute(  # its aliases are part of what a follower of the feed keeps
            "INSERT INTO document_changes (collection_id, doc_id, version, op)"
            " VALUES (%s, %s, %s, 'put')",
            (collection_id, row[1], row[2]),
        )


async def reassign(
    conn: AsyncConnection[Any],
    collection_id: int,
    given: Mapping[int, set[Alias]],
    derived: Mapping[int, set[Alias]],
) -> tuple[dict[Alias, list[int]], dict[Alias, tuple[int, list[int]]]]:
    """Assign all aliases of a collection anew, after a profile change (7.2).

    Documents are given in `doc_id` order. An alias goes to the document that was given
    it, else to its present holder, else to the first that derives it. Returns the aliases
    given to several documents, in which case nothing is written, and the left-out ones
    with the holder and the documents without them."""
    wanted: dict[Alias, list[int]] = {}
    owners: dict[Alias, list[int]] = {}
    for document_id in given:
        for alias in given[document_id]:
            owners.setdefault(alias, []).append(document_id)
        for alias in given[document_id] | derived[document_id]:
            wanted.setdefault(alias, []).append(document_id)
    clashes = {a: ids for a, ids in owners.items() if len(ids) > 1}
    if clashes:
        return clashes, {}
    await _lock(conn, range(BUCKETS))
    present = {a: i for a, (i, _) in (await holders(conn, collection_id, wanted)).items()}
    skipped: dict[Alias, tuple[int, list[int]]] = {}
    held: dict[int, list[Alias]] = {}
    for alias, ids in wanted.items():
        if alias in owners:
            owner = owners[alias][0]
        else:
            owner = present[alias] if present.get(alias) in ids else ids[0]
        held.setdefault(owner, []).append(alias)
        if len(ids) > 1:
            skipped[alias] = (owner, [i for i in ids if i != owner])
    for table in ("document_aliases", "skipped_aliases"):
        await conn.execute(f"DELETE FROM {table} WHERE collection_id = %s", (collection_id,))
    for document_id, aliases in held.items():
        await _insert(conn, "document_aliases", collection_id, document_id, aliases)
    for alias, (_, without) in skipped.items():
        for document_id in without:
            await _insert(conn, "skipped_aliases", collection_id, document_id, [alias])
    return {}, skipped


async def _insert(
    conn: AsyncConnection[Any],
    table: str,
    collection_id: int,
    document_id: int,
    aliases: Collection[Alias],
) -> None:
    if aliases:
        await conn.execute(
            f"INSERT INTO {table} (document_id, collection_id, scheme, value)"
            " SELECT %s, %s, * FROM unnest(%s::text[], %s::text[])",
            (document_id, collection_id, *_columns(aliases)),
        )


def _columns(aliases: Iterable[Alias]) -> tuple[list[str], list[str]]:
    ordered = sorted(aliases)
    return [s for s, _ in ordered], [v for _, v in ordered]
