"""The change feed: what was written and deleted, in order (docs/spec.md 10.6).

`seq` is given at the insert and a row is visible from the commit, so a higher number can
appear before a lower one. Writers therefore `announce` themselves, and `changes` stops
before anything a write in progress may still add.
"""

from __future__ import annotations

from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row

_LAST = "(SELECT last_value - (NOT is_called)::int FROM document_changes_seq_seq)"
"""The last `seq` given out; sequences are read as they are now, outside snapshots."""

_CLASS = "'document_changes'::regclass::oid"
"""The first key of the advisory locks, so that each schema has its own."""


async def announce(conn: AsyncConnection[Any]) -> None:
    """Hold back the feed from here on until the transaction ends. Call it once, before
    the first `add`: every `seq` this transaction gets is above the one it locks."""
    await conn.execute(
        f"SELECT pg_advisory_xact_lock_shared({_CLASS}::int, least({_LAST}, 2147483647)::int)"
    )


async def add(
    conn: AsyncConnection[Any], collection_id: int, doc_id: str, version: str | None, op: str
) -> None:
    """Record a `put` or `delete`, after `announce`."""
    await conn.execute(
        "INSERT INTO document_changes (collection_id, doc_id, version, op) VALUES (%s, %s, %s, %s)",
        (collection_id, doc_id, version, op),
    )


async def _complete(conn: AsyncConnection[Any]) -> int:
    """The `seq` up to which every change is committed or given up.

    The order matters: a write that took a number up to the first one read had announced
    itself before, so it is among the locks, or has ended and is seen by a later query."""
    cur = await conn.execute(f"SELECT {_LAST}")
    row = await cur.fetchone()
    assert row is not None
    cur = await conn.execute(
        "SELECT min(objid::bigint) FROM pg_locks WHERE locktype = 'advisory' AND objsubid = 2"
        f" AND classid = {_CLASS}"
        " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
    )
    held = await cur.fetchone()
    assert held is not None
    return int(row[0]) if held[0] is None else min(int(row[0]), int(held[0]))


async def changes(
    conn: AsyncConnection[Any], collection_ids: dict[int, str], after: int, limit: int
) -> tuple[list[dict[str, Any]], int]:
    """Rows after `after`, and the cursor for the next call."""
    upto = await _complete(conn)
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT seq, collection_id, doc_id, version, op, at FROM document_changes"
            " WHERE seq > %s AND seq <= %s AND collection_id = ANY(%s) ORDER BY seq LIMIT %s",
            (after, upto, list(collection_ids), limit),
        )
        rows = list(await cur.fetchall())
    for r in rows:
        r["collection"] = collection_ids[r.pop("collection_id")]
    return rows, (rows[-1]["seq"] if rows else after)
