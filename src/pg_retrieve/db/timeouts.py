"""The statement timeout of transactions that remove many chunks (docs/spec.md 10.2)."""

from __future__ import annotations

from typing import Any

from psycopg import AsyncConnection

LONG_S = 1800


async def allow_long(conn: AsyncConnection[Any]) -> None:
    """Raise the statement timeout until the transaction ends."""
    await conn.execute("SELECT set_config('statement_timeout', %s, true)", (f"{LONG_S}s",))
