"""Writing, deleting, listing and synchronising documents (docs/spec.md 9, 10)."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from typing import Any

from psycopg import AsyncConnection, errors
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from pg_retrieve import profiles
from pg_retrieve.auth import store as auth_store
from pg_retrieve.client.hashing import content_hash, normalise_text, payload_hash
from pg_retrieve.documents import outline
from pg_retrieve.documents.parse import count_lines, split_frontmatter, title_of


class DocumentError(Exception):
    """A write the rules reject; `status` is the HTTP status to answer with."""

    def __init__(self, status: int, error: str, message: str, **detail: Any) -> None:
        super().__init__(message)
        self.status = status
        self.error = error
        self.message = message
        self.detail = detail


@dataclass
class PutRequest:
    text: str
    metadata: dict[str, Any] | None = None
    aliases: list[str] | None = None
    pages: list[dict[str, int | None]] | None = None
    source: dict[str, Any] | None = None
    if_version: str | None = None
    origin: str = "api"


@dataclass
class PutResult:
    doc_id: str
    document_id: int
    version: str
    previous_version: str | None
    metadata_hash: str
    changed: bool
    created: bool
    warnings: list[str] = field(default_factory=list)


async def collection_profile(conn: AsyncConnection[Any], collection_id: int) -> dict[str, Any]:
    """The collection's profile, or the built-in `generic` (10.2)."""
    cur = await conn.execute(
        "SELECT p.body FROM collections c JOIN profiles p ON p.id = c.profile_id WHERE c.id = %s",
        (collection_id,),
    )
    row = await cur.fetchone()
    return dict(row[0]) if row else profiles.BUILTIN["generic"]


def _check_pages(pages: list[dict[str, int | None]], length: int) -> list[str]:
    """Offsets ascend; pages are from 1 or null (9.2, 10.2)."""
    problems: list[str] = []
    last = -1
    known = 0
    unknown_before = False
    for i, entry in enumerate(pages):
        page, start = entry.get("page"), entry.get("start")
        if page is None:
            if "page" not in entry:
                problems.append(f"pages[{i}]: page is missing")
            elif unknown_before:
                problems.append(f"pages[{i}]: an unknown page may not follow another")
            unknown_before = True
        elif not isinstance(page, int) or isinstance(page, bool) or page < 1:
            problems.append(f"pages[{i}]: page must be an integer from 1 or null")
        elif page <= known:
            problems.append(f"pages[{i}]: known pages must ascend")
        else:
            known, unknown_before = page, False
        if not isinstance(start, int) or not 0 <= start <= length:
            problems.append(f"pages[{i}]: start must be an offset within the text")
        elif start <= last:
            problems.append(f"pages[{i}]: start offsets must ascend")
        else:
            last = start
    return problems


async def put(
    conn: AsyncConnection[Any],
    collection_id: int,
    doc_id: str,
    req: PutRequest,
    principal_id: int,
    max_chars: int,
) -> PutResult:
    text = normalise_text(req.text)
    if len(text) > max_chars:
        raise DocumentError(413, "too_large", f"the text exceeds {max_chars} characters")
    version = content_hash(text)
    metadata_hash = payload_hash(req.metadata, req.aliases, req.pages, req.source)

    cur = await conn.execute(
        "SELECT id, version, metadata_hash FROM documents"
        " WHERE collection_id = %s AND doc_id = %s FOR UPDATE",
        (collection_id, doc_id),
    )
    existing = await cur.fetchone()
    current = existing[1] if existing else None
    if req.if_version is not None and req.if_version != current:
        raise DocumentError(409, "version_mismatch", "the document has changed", version=current)
    if existing and existing[1] == version and existing[2] == metadata_hash:
        return PutResult(
            doc_id, existing[0], version, current, metadata_hash, changed=False, created=False
        )

    parsed = split_frontmatter(text)
    metadata = {**parsed.frontmatter, **(req.metadata or {})}
    profile = await collection_profile(conn, collection_id)
    derived = profiles.derive(profile, metadata)
    given = profiles.payload_aliases(profile, req.aliases or [])
    problems = derived.problems + given.problems
    if req.pages is not None:
        problems += _check_pages(req.pages, len(text))
    aliases = sorted(derived.aliases | given.aliases)
    problems += await _alias_conflicts(
        conn, collection_id, existing[0] if existing else None, aliases
    )
    if problems:
        raise DocumentError(422, "invalid_document", "the document was rejected", problems=problems)

    row = (
        collection_id,
        doc_id,
        title_of(metadata, text, parsed.body_start, doc_id),
        text,
        Jsonb(parsed.frontmatter),
        Jsonb(metadata),
        Jsonb(derived.fields),
        Jsonb(derived.person_keys),
        version,
        metadata_hash,
        Jsonb(req.source) if req.source is not None else None,
        Jsonb(req.pages) if req.pages is not None else None,
        count_lines(text),
        len(text),
        max((p["page"] for p in req.pages or [] if p["page"] is not None), default=None),
        req.origin,
        principal_id,
        principal_id,
        list(req.aliases or []),
        Jsonb(outline.build(text, parsed.body_start)),
    )
    cur = await conn.execute(
        "INSERT INTO documents (collection_id, doc_id, title, text, frontmatter, metadata,"
        " fields, person_keys, version, metadata_hash, source, pages, n_lines, n_chars,"
        " n_pages, origin, created_by, updated_by, given_aliases, outline)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,"
        " %s)"
        " ON CONFLICT (collection_id, doc_id) DO UPDATE SET"
        " title = EXCLUDED.title, text = EXCLUDED.text, frontmatter = EXCLUDED.frontmatter,"
        " metadata = EXCLUDED.metadata, fields = EXCLUDED.fields,"
        " person_keys = EXCLUDED.person_keys, version = EXCLUDED.version,"
        " given_aliases = EXCLUDED.given_aliases, outline = EXCLUDED.outline,"
        " metadata_hash = EXCLUDED.metadata_hash, source = EXCLUDED.source,"
        " pages = EXCLUDED.pages, n_lines = EXCLUDED.n_lines, n_chars = EXCLUDED.n_chars,"
        " n_pages = EXCLUDED.n_pages, origin = EXCLUDED.origin,"
        " updated_by = EXCLUDED.updated_by, updated_at = now()"
        " RETURNING id",
        row,
    )
    stored = await cur.fetchone()
    assert stored is not None
    document_id = int(stored[0])
    await conn.execute("DELETE FROM document_aliases WHERE document_id = %s", (document_id,))
    try:
        async with conn.cursor() as c:
            await c.executemany(
                "INSERT INTO document_aliases (document_id, collection_id, scheme, value)"
                " VALUES (%s, %s, %s, %s)",
                [(document_id, collection_id, s, v) for s, v in aliases],
            )
    except errors.UniqueViolation as exc:  # a concurrent write took the alias
        raise DocumentError(
            422, "invalid_document", "alias conflict", problems=["an alias is taken"]
        ) from exc
    await _change(conn, collection_id, doc_id, version, "put")
    await auth_store.audit(
        conn, principal_id, "document.put", "ok", object_id=doc_id, detail={"version": version}
    )
    return PutResult(
        doc_id,
        document_id,
        version,
        current,
        metadata_hash,
        changed=True,
        created=existing is None,
        warnings=parsed.warnings,
    )


async def _alias_conflicts(
    conn: AsyncConnection[Any],
    collection_id: int,
    document_id: int | None,
    aliases: list[tuple[str, str]],
) -> list[str]:
    if not aliases:
        return []
    cur = await conn.execute(
        "SELECT a.scheme, a.value, d.doc_id FROM document_aliases a"
        " JOIN documents d ON d.id = a.document_id"
        " JOIN unnest(%s::text[], %s::text[]) AS x(scheme, value)"
        "   ON x.scheme = a.scheme AND x.value = a.value"
        " WHERE a.collection_id = %s AND a.document_id IS DISTINCT FROM %s",
        ([s for s, _ in aliases], [v for _, v in aliases], collection_id, document_id),
    )
    return [f"alias {s}:{v} is held by {d}" for s, v, d in await cur.fetchall()]


async def _change(
    conn: AsyncConnection[Any], collection_id: int, doc_id: str, version: str | None, op: str
) -> None:
    await conn.execute(
        "INSERT INTO document_changes (collection_id, doc_id, version, op) VALUES (%s, %s, %s, %s)",
        (collection_id, doc_id, version, op),
    )


# reading ------------------------------------------------------------------------------


async def find(conn: AsyncConnection[Any], collection_id: int, ref: str) -> dict[str, Any] | None:
    """A document by id, or by alias `scheme:value` when no id matches (11.2)."""
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT * FROM documents WHERE collection_id = %s AND doc_id = %s",
            (collection_id, ref),
        )
        row = await cur.fetchone()
        if row is None and ":" in ref:
            scheme, _, value = ref.partition(":")
            await cur.execute(
                "SELECT d.* FROM documents d JOIN document_aliases a ON a.document_id = d.id"
                " WHERE a.collection_id = %s AND a.scheme = %s AND a.value = %s",
                (collection_id, scheme, value),
            )
            row = await cur.fetchone()
        if row is None:
            return None
        await cur.execute(
            "SELECT scheme || ':' || value AS alias FROM document_aliases"
            " WHERE document_id = %s ORDER BY 1",
            (row["id"],),
        )
        row["aliases"] = [r["alias"] for r in await cur.fetchall()]
        return dict(row)


def encode_cursor(doc_id: str) -> str:
    return base64.urlsafe_b64encode(doc_id.encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> str:
    try:
        return base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
    except (ValueError, UnicodeDecodeError) as exc:
        raise DocumentError(422, "invalid", "the cursor is not valid") from exc


async def listing(
    conn: AsyncConnection[Any], collection_id: int, limit: int, after: str | None
) -> tuple[list[dict[str, Any]], str | None]:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT doc_id, title, version, metadata_hash, updated_at FROM documents"
            " WHERE collection_id = %s AND (%s::text IS NULL OR doc_id > %s)"
            " ORDER BY doc_id LIMIT %s",
            (collection_id, after, after, limit + 1),
        )
        rows = list(await cur.fetchall())
    more = len(rows) > limit
    rows = rows[:limit]
    return rows, (encode_cursor(rows[-1]["doc_id"]) if more else None)


# deleting and synchronising (10.5) --------------------------------------------------------


async def delete(
    conn: AsyncConnection[Any],
    collection_id: int,
    doc_id: str,
    principal_id: int,
    if_match: str | None,
) -> None:
    cur = await conn.execute(
        "SELECT id, version FROM documents WHERE collection_id = %s AND doc_id = %s FOR UPDATE",
        (collection_id, doc_id),
    )
    row = await cur.fetchone()
    if row is None:
        raise DocumentError(404, "not_found", "document not found")
    if if_match is not None and if_match != row[1]:
        raise DocumentError(409, "version_mismatch", "the document has changed", version=row[1])
    await _hold_index(conn, collection_id)
    await conn.execute("DELETE FROM documents WHERE id = %s", (row[0],))
    await _change(conn, collection_id, doc_id, None, "delete")
    await auth_store.audit(conn, principal_id, "document.delete", "ok", object_id=doc_id)


async def _hold_index(conn: AsyncConnection[Any], collection_id: int) -> None:
    """Wait for a rebuild (3.5): it and the cascade of a deletion lock the same chunks."""
    await conn.execute("SELECT 1 FROM indexes WHERE collection_id = %s FOR SHARE", (collection_id,))


async def delete_many(
    conn: AsyncConnection[Any],
    collection_id: int,
    doc_ids: list[str],
    principal_id: int,
    max_fraction: float,
    force: bool,
) -> dict[str, Any]:
    cur = await conn.execute(
        "SELECT count(*) FROM documents WHERE collection_id = %s", (collection_id,)
    )
    total_row = await cur.fetchone()
    total = int(total_row[0]) if total_row else 0
    cur = await conn.execute(
        "SELECT doc_id FROM documents WHERE collection_id = %s AND doc_id = ANY(%s)",
        (collection_id, doc_ids),
    )
    present = sorted(str(r[0]) for r in await cur.fetchall())
    if len(present) > max_fraction * total and not force:
        raise DocumentError(
            409,
            "prune_too_large",
            f"deleting {len(present)} of {total} documents exceeds the limit; set force",
            count=len(present),
            total=total,
        )
    await conn.execute(
        "SELECT 1 FROM documents WHERE collection_id = %s AND doc_id = ANY(%s)"
        " ORDER BY id FOR UPDATE",
        (collection_id, present),
    )
    await _hold_index(conn, collection_id)
    await conn.execute(
        "DELETE FROM documents WHERE collection_id = %s AND doc_id = ANY(%s)",
        (collection_id, present),
    )
    for doc_id in present:
        await _change(conn, collection_id, doc_id, None, "delete")
    await auth_store.audit(
        conn, principal_id, "document.delete_many", "ok", detail={"count": len(present)}
    )
    return {"deleted": present, "missing": sorted(set(doc_ids) - set(present))}


async def diff(
    conn: AsyncConnection[Any],
    collection_id: int,
    manifest: list[tuple[str, str, str]],
    allow_prune: bool,
    max_fraction: float,
) -> dict[str, Any]:
    cur = await conn.execute(
        "SELECT doc_id, version, metadata_hash FROM documents WHERE collection_id = %s",
        (collection_id,),
    )
    stored = {str(d): (str(v), str(m)) for d, v, m in await cur.fetchall()}
    cur = await conn.execute(
        "SELECT DISTINCT d.doc_id FROM documents d"
        " JOIN document_index_state s ON s.document_id = d.id"
        " WHERE d.collection_id = %s AND s.state = 'failed'",
        (collection_id,),
    )
    failed = {str(d) for (d,) in await cur.fetchall()}
    wanted = {d: (v, m) for d, v, m in manifest}
    to_upload = sorted(d for d, vm in wanted.items() if stored.get(d) != vm or d in failed)
    out: dict[str, Any] = {"to_upload": to_upload, "unchanged": len(wanted) - len(to_upload)}
    if allow_prune:
        to_delete = sorted(set(stored) - set(wanted))
        out["to_delete"] = to_delete
        out["prune_needs_force"] = len(to_delete) > max_fraction * len(stored)
    return out


async def changes(
    conn: AsyncConnection[Any], collection_ids: dict[int, str], after: int, limit: int
) -> tuple[list[dict[str, Any]], int]:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT seq, collection_id, doc_id, version, op, at FROM document_changes"
            " WHERE seq > %s AND collection_id = ANY(%s) ORDER BY seq LIMIT %s",
            (after, list(collection_ids), limit),
        )
        rows = list(await cur.fetchall())
    for r in rows:
        r["collection"] = collection_ids[r.pop("collection_id")]
    return rows, (rows[-1]["seq"] if rows else after)


# profile changes (7.2) ---------------------------------------------------------------------


async def rederive(
    conn: AsyncConnection[Any], collection_id: int, profile: dict[str, Any]
) -> list[str]:
    """Recompute fields and profile aliases of every document under a new profile.

    Returns the problems; when there are none, the new values are written. Aliases given
    in a payload are kept (re-normalised by the new profile's schemes).
    """
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT d.id, d.doc_id, d.metadata, d.given_aliases FROM documents d"
            " WHERE d.collection_id = %s ORDER BY d.doc_id",
            (collection_id,),
        )
        docs = list(await cur.fetchall())
    problems: list[str] = []
    new: dict[int, tuple[dict[str, Any], dict[str, list[str]], set[tuple[str, str]]]] = {}
    holders: dict[tuple[str, str], str] = {}
    for doc in docs:
        given = list(doc["given_aliases"])
        derived = profiles.derive(profile, doc["metadata"])
        extra = profiles.payload_aliases(profile, given)
        problems += [f"{doc['doc_id']}: {p}" for p in derived.problems + extra.problems]
        aliases = derived.aliases | extra.aliases
        for alias in aliases:
            other = holders.setdefault(alias, doc["doc_id"])
            if other != doc["doc_id"]:
                problems.append(
                    f"alias {alias[0]}:{alias[1]} would be held by {other} and {doc['doc_id']}"
                )
        new[doc["id"]] = (derived.fields, derived.person_keys, aliases)
    if problems:
        return problems
    for document_id, (fields, keys, aliases) in new.items():
        await conn.execute(
            "UPDATE documents SET fields = %s, person_keys = %s WHERE id = %s",
            (Jsonb(fields), Jsonb(keys), document_id),
        )
        await conn.execute("DELETE FROM document_aliases WHERE document_id = %s", (document_id,))
        async with conn.cursor() as c:
            await c.executemany(
                "INSERT INTO document_aliases (document_id, collection_id, scheme, value)"
                " VALUES (%s, %s, %s, %s)",
                [(document_id, collection_id, s, v) for s, v in sorted(aliases)],
            )
    return []
