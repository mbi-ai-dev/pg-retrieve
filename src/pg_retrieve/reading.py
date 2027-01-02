"""Finding and reading documents: the library behind the MCP reading tools and their HTTP
twins (docs/spec.md 4.4, 4.9, 11.2, 11.4).

Every function takes the caller and sees only readable collections; an unreadable
collection or document is reported exactly as a missing one.
"""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from psycopg import AsyncConnection, sql
from psycopg.rows import dict_row

from pg_retrieve import access, plain, profiles
from pg_retrieve.access import StoredText
from pg_retrieve.auth import store as auth_store
from pg_retrieve.auth.model import Caller, Role, matches
from pg_retrieve.auth.store import Collection
from pg_retrieve.config import RestrictedText
from pg_retrieve.documents import outline as outline_mod
from pg_retrieve.documents import store as doc_store
from pg_retrieve.documents.positions import Positions
from pg_retrieve.indexes import store as index_store
from pg_retrieve.search import scope as scope_mod
from pg_retrieve.search.scope import ScopeError

LIST_MAX = 10  # longer metadata lists in an outline are cut (4.9)
SUMMARY_CHARS = 300
EXAMPLES = 5


class ReadingError(ScopeError):
    """A read the service answers with an error; carries the HTTP status."""


# documents ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Found:
    collection: Collection
    role: Role  # the caller's effective role on it
    doc: dict[str, Any]  # the documents row with its aliases (documents.store.find)


async def find_document(
    conn: AsyncConnection[Any], who: Caller, ref: str, collection: str | None
) -> Found:
    """A readable document by id or alias, in one collection or in all readable ones."""
    visible = await auth_store.visible_collections(conn, who)
    if collection is not None:
        if collection not in visible:
            raise ReadingError(404, "not_found", f"collection {collection} not found")
        names = [collection]
    else:
        names = list(visible)
    found: list[Found] = []
    for name in names:
        coll, role = visible[name]
        doc = await doc_store.find(conn, coll.id, ref)
        if doc is not None:
            found.append(Found(coll, role, doc))
    if not found:
        raise ReadingError(404, "not_found", f"document {ref} not found")
    if len(found) > 1:
        raise ReadingError(
            422,
            "ambiguous",
            f"document {ref} is in several collections; name one",
            collections=[f.collection.name for f in found],
        )
    return found[0]


async def split_path(conn: AsyncConnection[Any], who: Caller, path: str) -> tuple[str, str]:
    """`delphi/notes/b-life` as (collection, ref): the longest readable collection name
    the path starts with, so collections and DOIs may both contain `/` (4.9)."""
    visible = await auth_store.visible_collections(conn, who)
    for name in sorted(visible, key=len, reverse=True):
        if path.startswith(name + "/") and len(path) > len(name) + 1:
            return name, path[len(name) + 1 :]
    raise ReadingError(404, "not_found", f"document {path} not found")


async def document_page(
    conn: AsyncConnection[Any], who: Caller, limit: int, cursor: str | None
) -> tuple[list[dict[str, Any]], str | None]:
    """Readable documents by collection and doc id, for MCP resources (4.9)."""
    visible = await auth_store.visible_collections(conn, who)
    after: list[str] = ["", ""]
    if cursor:
        try:
            raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
            after = [str(x) for x in json.loads(raw)][:2]
        except (ValueError, TypeError) as exc:
            raise ReadingError(422, "invalid", "the cursor is not valid") from exc
        if len(after) != 2 or plain.problem(after) is not None:
            raise ReadingError(422, "invalid", "the cursor is not valid")
    ids = [c.id for c, _ in visible.values()]
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT col.name AS collection, d.doc_id, d.title, d.metadata, d.collection_id"
            " FROM documents d JOIN collections col ON col.id = d.collection_id"
            " WHERE d.collection_id = ANY(%s) AND (col.name, d.doc_id) > (%s, %s)"
            " ORDER BY col.name, d.doc_id LIMIT %s",
            (ids, after[0], after[1], limit + 1),
        )
        rows = list(await cur.fetchall())
    more = len(rows) > limit
    rows = rows[:limit]
    profs = {cid: await doc_store.collection_profile(conn, cid) for cid in
             {int(r["collection_id"]) for r in rows}}  # fmt: skip
    for r in rows:
        r["summary"] = _summary(profs[int(r["collection_id"])], r["metadata"])
    nxt = None
    if more:
        last = json.dumps([rows[-1]["collection"], rows[-1]["doc_id"]]).encode()
        nxt = base64.urlsafe_b64encode(last).decode().rstrip("=")
    return rows, nxt


# reading (4.9) ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Selector:
    lines: tuple[int, int | None, int | None] | None = None  # from, count, to
    section: str | list[str] | float | None = None  # a float is a number sent as one (4.9)
    pages: tuple[int, int] | None = None

    @property
    def given(self) -> int:
        return sum(x is not None for x in (self.lines, self.section, self.pages))


def parse_range(value: str, what: str) -> dict[str, int]:
    """`220-299` or `220` as {from, to} (query parameters and resource URIs)."""
    first, _, last = value.partition("-")
    try:
        return {"from": int(first), "to": int(last or first)}
    except ValueError as exc:
        raise ReadingError(422, "invalid", f"{what} is a range such as 12-15") from exc


def selector(raw: Mapping[str, Any] | None) -> Selector:
    """A selector from tool or query arguments: `lines`, `section` or `pages`."""
    if not raw:
        return Selector()
    lines = raw.get("lines")
    section = raw.get("section")
    pages = raw.get("pages")
    sel = Selector(
        _lines(lines) if lines is not None else None,
        _section(section) if section is not None else None,
        _pages(pages) if pages is not None else None,
    )
    if sel.given > 1:
        raise ReadingError(422, "invalid", "give at most one of lines, section, pages")
    return sel


def _int(v: Any, what: str) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v < 1:
        raise ReadingError(422, "invalid", f"{what} must be a number from 1")
    return v


def _lines(v: Any) -> tuple[int, int | None, int | None]:
    if not isinstance(v, dict) or "from" not in v or set(v) - {"from", "count", "to"}:
        raise ReadingError(422, "invalid", "lines is {from, count} or {from, to}")
    if "count" in v and "to" in v:
        raise ReadingError(422, "invalid", "lines takes count or to, not both")
    start = _int(v["from"], "lines.from")
    count = _int(v["count"], "lines.count") if "count" in v else None
    to = _int(v["to"], "lines.to") if "to" in v else None
    if to is not None and to < start:
        raise ReadingError(422, "invalid", "lines.to is before lines.from")
    return start, count, to


def _section(v: Any) -> str | list[str] | float:
    if isinstance(v, str) and v.strip():
        return v.strip()
    if isinstance(v, list) and v and all(isinstance(x, str) and x.strip() for x in v):
        return [x.strip() for x in v]
    if isinstance(v, int | float) and not isinstance(v, bool):
        return v
    raise ReadingError(422, "invalid", "section is a number or a list of heading titles")


def _pages(v: Any) -> tuple[int, int]:
    if not isinstance(v, dict) or set(v) - {"from", "to"} or "from" not in v:
        raise ReadingError(422, "invalid", "pages is {from, to}")
    start = _int(v["from"], "pages.from")
    end = _int(v.get("to", start), "pages.to")
    if end < start:
        raise ReadingError(422, "invalid", "pages.to is before pages.from")
    return start, end


def _find_section(tree: list[dict[str, Any]], want: str | list[str] | float) -> dict[str, Any]:
    nodes = outline_mod.walk(tree)
    if isinstance(want, int | float):
        hit = [n for n in nodes if n["number"] and _value(n["number"]) == want]
        numbers = list(dict.fromkeys(n["number"].rstrip(".") for n in hit))
        if len(numbers) > 1:
            raise ReadingError(
                422,
                "invalid",
                f"section {want} can be {' or '.join(numbers)}: give it as text, in quotes",
            )
        if hit:
            return hit[0]
    elif isinstance(want, str):
        hit = [n for n in nodes if _numbered(n, want)]
        if not hit:
            hit = [n for n in nodes if _same(n, want)]
            if len(hit) > 1:
                hit = []
        if hit:
            return hit[0]
    else:
        level = tree
        node: dict[str, Any] | None = None
        for title in want:
            node = next((n for n in level if _same(n, title) or _numbered(n, title)), None)
            if node is None:
                break
            level = node["children"]
        if node is not None:
            return node
        if len(want) == 1:
            return _find_section(tree, want[0])
        if all(any(_numbered(n, w) for n in nodes) for w in want):
            raise ReadingError(
                422, "invalid", f"one section per call: give {' or '.join(want)} as text"
            )
    numbers = [n["number"] for n in nodes if n["number"]]
    available = numbers or [n["title"] for n in tree if n["title"]]
    raise ReadingError(404, "no_section", f"no section {want}", available=available)


def _value(number: str) -> float | None:
    """What a section number is as a JSON number: 4.1 for both `4.1` and `4.10`."""
    try:
        return float(number.rstrip("."))
    except ValueError:  # 4.2.1, A.3
        return None


def _numbered(node: Mapping[str, Any], want: str) -> bool:
    """A section number, with or without its trailing dot."""
    return bool(node["number"]) and node["number"].rstrip(".") == want.rstrip(".")


def _same(node: Mapping[str, Any], want: str) -> bool:
    """A heading title, with or without its section number (`2 Results` or `Results`)."""
    title, number = node["title"], node["number"]
    if title is None:
        return False
    names = {title.strip().casefold()}
    if number and title.startswith(number):
        names.add(title[len(number) :].strip().casefold())
    return want.strip().casefold() in names


async def read(
    conn: AsyncConnection[Any],
    who: Caller,
    ref: str,
    *,
    collection: str | None = None,
    sel: Selector | None = None,
    max_chars: int,
    numbered: bool = False,
    restricted: RestrictedText,
) -> dict[str, Any]:
    """A bounded read of a document's stored text (4.4, 4.9), or for a caller who may not
    read it in full, where the selection is and what the document is (1.13)."""
    found = await find_document(conn, who, ref, collection)
    doc = found.doc
    rel = access.release(restricted, who, found.role, doc["fields"])
    text: str = doc["text"].internal()  # for positions; the response takes it from `rel`
    pos = Positions(text, doc["pages"])
    total = pos.total_lines
    sel = sel or Selector()

    first, last = 1, total
    if sel.lines is not None:
        first, count, to = sel.lines
        if first > total:
            raise ReadingError(
                422, "out_of_range", f"the document has {total} lines", total_lines=total
            )
        last = min(total, to if to is not None else first + count - 1 if count else total)
    elif sel.section is not None:
        node = _find_section(doc["outline"], sel.section)
        first, last = pos.line(node["start"]), pos.line(max(node["start"], node["end"] - 1))
    elif sel.pages is not None:
        if not pos.known:
            raise ReadingError(422, "no_pages", "the document has no page data")
        p0, p1 = sel.pages
        found_range = pos.page_range(p0, p1)
        if found_range is None:
            raise ReadingError(404, "no_page", f"no page {p0}", pages=pos.known)
        start, end = found_range
        first, last = pos.line(start), pos.line(max(start, end - 1))

    head = {
        "collection": found.collection.name,
        "doc_id": doc["doc_id"],
        "title": doc["title"],
        "version": doc["version"],
    }
    full = rel.full(doc["text"])
    if full is None:
        a, b = pos.line_start(first), pos.line_end(last)
        _, _, page0, page1 = pos.span(a, max(a + 1, b))
        return {
            **head,
            "lines": [first, last],
            "pages": None if page0 is None else [page0, page1],
            "heading_path": outline_mod.path_at(doc["outline"], a),
            "total_lines": total,
            "text": None,
            "truncated": False,
            "line_cut": False,
            "next": None,  # there is nothing to continue with
            "metadata": _cut_lists(doc["metadata"]),
            "source": doc["source"],
            **rel.marks,
        }

    # the cap, at a line boundary; at least one line
    start_off = pos.line_start(first)
    stop, cut = first, False
    while stop <= last and pos.line_end(stop) - start_off <= max_chars:
        stop += 1
    if stop == first:  # one line longer than the cap
        end_off, stop, cut = start_off + max_chars, first + 1, True
    else:
        end_off = pos.line_end(stop - 1)
    read_last = stop - 1
    body = full[start_off:end_off]
    if body.endswith("\n"):
        body = body[:-1]
    if numbered:
        body = "\n".join(f"{n}\t{line}" for n, line in enumerate(body.split("\n"), first))
    _, _, page0, page1 = pos.span(start_off, max(start_off + 1, end_off))
    more = read_last < last
    return {
        **head,
        "lines": [first, read_last],
        "pages": None if page0 is None else [page0, page1],
        "heading_path": outline_mod.path_at(doc["outline"], start_off),
        "total_lines": total,
        "text": body,
        "truncated": more or cut,
        "line_cut": cut,
        "next": {"lines": {"from": read_last + 1, "to": last}} if more else None,
        **rel.marks,
    }


# outline (4.4, 4.9) -------------------------------------------------------------------------


async def outline(
    conn: AsyncConnection[Any],
    who: Caller,
    ref: str,
    *,
    collection: str | None = None,
) -> dict[str, Any]:
    found = await find_document(conn, who, ref, collection)
    doc = found.doc
    cur = await conn.execute(
        "SELECT c.chunk_id, c.char_start, c.char_end FROM chunks c"
        " JOIN document_index_state s ON s.document_id = c.document_id"
        " AND s.index_id = c.index_id AND s.version = c.doc_version"
        " WHERE c.document_id = %s ORDER BY c.seq",
        (doc["id"],),
    )
    chunks = [(str(r[0]), int(r[1]), int(r[2])) for r in await cur.fetchall()]
    pos = Positions(doc["text"].internal(), doc["pages"])
    names = await _principal_names(conn, [doc["created_by"], doc["updated_by"]])
    profile = await doc_store.collection_profile(conn, found.collection.id)
    return {
        "collection": found.collection.name,
        "doc_id": doc["doc_id"],
        "title": doc["title"],
        "version": doc["version"],
        "metadata": _cut_lists(doc["metadata"]),
        "aliases": doc["aliases"],
        **({"skipped_aliases": doc["skipped_aliases"]} if doc["skipped_aliases"] else {}),
        "summary": _summary(profile, doc["metadata"]),
        "total_lines": pos.total_lines,
        "total_chars": doc["n_chars"],
        "total_pages": doc["n_pages"],
        "origin": doc["origin"],
        "created_by": names.get(doc["created_by"]),
        "created_at": doc["created_at"],
        "updated_by": names.get(doc["updated_by"]),
        "updated_at": doc["updated_at"],
        "sections": [_out_node(n, pos, chunks) for n in doc["outline"]],
    }


def _out_node(
    node: dict[str, Any], pos: Positions, chunks: list[tuple[str, int, int]]
) -> dict[str, Any]:
    start, end, own_end = node["start"], node["end"], node["own_end"]
    l0, l1, p0, p1 = pos.span(start, max(start + 1, end))
    return {
        "number": node["number"],
        "title": node["title"],
        "level": node["level"],
        "lines": [l0, l1],
        "pages": None if p0 is None else [p0, p1],
        "chars": end - start,
        "chunks": [cid for cid, s, e in chunks if s < own_end and e > start],
        "children": [_out_node(c, pos, chunks) for c in node["children"]],
    }


def _cut_lists(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _cut_lists(v) for k, v in value.items()}
    if isinstance(value, list):
        if len(value) > LIST_MAX:
            return {"first": [_cut_lists(v) for v in value[:LIST_MAX]], "count": len(value)}
        return [_cut_lists(v) for v in value]
    return value


def _summary(profile: Mapping[str, Any], metadata: Mapping[str, Any]) -> str | None:
    path = (profile.get("listing") or {}).get("summary")
    value = profiles.lookup(dict(metadata), path) if path else None
    if not isinstance(value, str) or not value.strip():
        return None
    line = " ".join(value.split())
    if len(line) <= SUMMARY_CHARS:
        return line
    cut = line.rfind(" ", 0, SUMMARY_CHARS)
    return line[: cut if cut > 0 else SUMMARY_CHARS] + " …"


async def _principal_names(conn: AsyncConnection[Any], ids: Sequence[int | None]) -> dict[int, str]:
    wanted = sorted({i for i in ids if i is not None})
    if not wanted:
        return {}
    cur = await conn.execute(
        "SELECT id, coalesce(display_name, subject) FROM principals WHERE id = ANY(%s)", (wanted,)
    )
    return {int(r[0]): str(r[1]) for r in await cur.fetchall()}


# chunks (4.4, 4.9, 11.4) --------------------------------------------------------------------

_CHUNK = (
    "SELECT c.id, c.chunk_id, c.index_id, c.document_id, c.doc_version, c.seq, c.part,"
    " c.heading_path, c.line_start, c.line_end, c.page_start, c.page_end,"
    " CASE WHEN c.doc_version = d.version"
    " THEN substr(d.text, c.char_start + 1, c.char_end - c.char_start) ELSE c.text END,"
    " d.doc_id, d.title, d.origin, d.fields, d.source, d.collection_id"
    " FROM chunks c"
    " JOIN document_index_state s ON s.document_id = c.document_id"
    " AND s.index_id = c.index_id AND s.version = c.doc_version"
    " JOIN documents d ON d.id = c.document_id"
    " JOIN collections col ON col.id = d.collection_id"
    " WHERE c.chunk_id = %(chunk)s AND col.id = ANY(%(colls)s)"
    " ORDER BY col.name LIMIT 1"
)


async def get_chunk(
    conn: AsyncConnection[Any],
    who: Caller,
    chunk_id: str,
    *,
    fields: Sequence[str] = (),
    text: str = "full",
    snippet_chars: int = 300,
    restricted: RestrictedText,
) -> dict[str, Any]:
    visible = await auth_store.visible_collections(conn, who)
    by_id = {c.id: name for name, (c, _) in visible.items()}
    async with conn.cursor() as cur:
        await cur.execute(_CHUNK, {"chunk": chunk_id, "colls": list(by_id)})
        r = await cur.fetchone()
    if r is None:
        raise await _missing_chunk(conn, chunk_id, by_id)
    collection = by_id[int(r[18])]
    profile = await doc_store.collection_profile(conn, int(r[18]))
    _check_fields(fields, [profile])
    cur2 = await conn.execute(
        "SELECT seq, chunk_id FROM chunks WHERE index_id = %s AND document_id = %s"
        " AND doc_version = %s AND seq IN (%s, %s)",
        (r[2], r[3], r[4], int(r[5]) - 1, int(r[5]) + 1),
    )
    near = {int(x[0]): str(x[1]) for x in await cur2.fetchall()}
    raw = StoredText(str(r[12]))
    rel = access.release(restricted, who, visible[collection][1], r[16])
    out: dict[str, Any] = {
        "chunk_id": r[1],
        "collection": collection,
        "doc_id": r[13],
        "title": r[14],
        "version": r[4],
        "part": r[6],
        "heading_path": list(r[7]),
        "lines": [r[8], r[9]],
        "pages": None if r[10] is None else [r[10], r[11]],
        "origin": r[15],
        "prev": near.get(int(r[5]) - 1),
        "next": near.get(int(r[5]) + 1),
    }
    if text == "snippet" or rel.limited:
        out["snippet"] = rel.snippet(raw, int(r[8]), snippet_chars)
    else:
        out["text"] = rel.full(raw)
    out.update(rel.marks)
    if fields:
        values: dict[str, Any] = r[16] or {}
        out["fields"] = {n: r[17] if n == "source" else values.get(n) for n in fields}
    return out


async def _missing_chunk(
    conn: AsyncConnection[Any], chunk_id: str, by_id: Mapping[int, str]
) -> ReadingError:
    cur = await conn.execute(
        "SELECT h.collection_id, h.doc_id, h.version, h.line_start, h.line_end, d.version"
        " FROM chunk_history h"
        " LEFT JOIN documents d ON d.collection_id = h.collection_id AND d.doc_id = h.doc_id"
        " WHERE h.chunk_id = %s AND h.collection_id = ANY(%s)"
        " ORDER BY h.superseded_at DESC LIMIT 1",
        (chunk_id, list(by_id)),
    )
    h = await cur.fetchone()
    if h is None:
        return ReadingError(404, "not_found", f"chunk {chunk_id} not found")
    return ReadingError(
        410,
        "superseded",
        f"chunk {chunk_id} of {h[1]} was replaced when its index was rebuilt"
        if h[2] == h[5]
        else f"chunk {chunk_id} belongs to an earlier version of {h[1]}",
        collection=by_id[int(h[0])],
        doc_id=h[1],
        from_version=h[2],
        version=h[5],
        lines=[h[3], h[4]],
    )


def _check_fields(names: Sequence[str], profs: Sequence[Mapping[str, Any]]) -> None:
    declared = {f for p in profs for f in p.get("fields", {})} | {"source"}
    unknown = [n for n in names if n not in declared]
    if unknown:
        raise ReadingError(
            422, "invalid_field", f"not declared in the collections read: {', '.join(unknown)}"
        )


# list_documents (4.4, 4.9) ------------------------------------------------------------------

_SORTABLE = ("int", "date", "keyword")


async def list_documents(
    conn: AsyncConnection[Any],
    who: Caller,
    *,
    collections: Sequence[str] | None = None,
    filters: Mapping[str, Any] | None = None,
    sort: str = "doc_id",
    fields: Sequence[str] | None = None,
    limit: int = 20,
    cursor: str | None = None,
) -> dict[str, Any]:
    sc = await scope_mod.resolve(conn, who, collections, filters)
    profs = {t.collection_id: t.profile for t in sc.targets}
    if fields:
        _check_fields(fields, list(profs.values()))
    key = _sort_key(sort, list(profs.values()))
    fingerprint = hashlib.sha256(
        json.dumps([sorted(profs), filters, sort, fields], sort_keys=True, default=str).encode()
    ).hexdigest()[:16]
    offset = _offset(cursor, fingerprint) if cursor else 0
    if not sc.targets:
        return {"documents": [], "next": None}
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            sql.SQL(
                "SELECT d.collection_id, col.name AS collection, d.doc_id, d.title, d.fields,"
                " d.metadata FROM documents d JOIN collections col ON col.id = d.collection_id"
                " WHERE d.collection_id = ANY({colls}) AND {filter}"
                " ORDER BY {key}, col.name, d.doc_id OFFSET {offset} LIMIT {limit}"
            ).format(
                colls=sql.Literal(list(profs)),
                filter=sc.filter.sql,
                key=key,
                offset=sql.Literal(offset),
                limit=sql.Literal(limit + 1),
            )
        )
        rows = list(await cur.fetchall())
    more = len(rows) > limit
    out = []
    for row in rows[:limit]:
        profile = profs[int(row["collection_id"])]
        shown = list(fields) if fields else list((profile.get("listing") or {}).get("fields", []))
        entry: dict[str, Any] = {
            "collection": row["collection"],
            "doc_id": row["doc_id"],
            "title": row["title"],
            "summary": _summary(profile, row["metadata"]),
        }
        if shown:
            entry["fields"] = {n: (row["fields"] or {}).get(n) for n in shown}
        out.append(entry)
    nxt = _cursor(offset + limit, fingerprint) if more else None
    return {"documents": out, "next": nxt}


def _sort_key(sort: str, profs: Sequence[Mapping[str, Any]]) -> sql.Composable:
    desc = sort.startswith("-")
    name = sort[1:] if desc else sort
    direction = sql.SQL(" DESC NULLS LAST" if desc else " ASC NULLS LAST")
    if name in ("doc_id", "title"):
        return sql.SQL("d.") + sql.Identifier(name) + direction
    kinds = {str(p.get("fields", {}).get(name, {}).get("type")) for p in profs} - {"None"}
    if len(kinds) != 1 or next(iter(kinds)) not in _SORTABLE:
        raise ReadingError(
            422, "invalid", f"sort: {name} is not doc_id, title or a declared int, date or keyword"
        )
    return sql.SQL("(d.fields -> {})").format(sql.Literal(name)) + direction


def _cursor(offset: int, fingerprint: str) -> str:
    raw = json.dumps({"o": offset, "f": fingerprint}).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _offset(cursor: str, fingerprint: str) -> int:
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        offset = int(data["o"])
        same = data["f"] == fingerprint
    except (ValueError, KeyError, TypeError) as exc:
        raise ReadingError(422, "invalid", "the cursor is not valid") from exc
    if not same or offset < 0:
        raise ReadingError(422, "invalid", "the cursor belongs to a different request")
    return offset


# list_collections (4.4, 4.9) ----------------------------------------------------------------


async def list_collections(
    conn: AsyncConnection[Any], who: Caller, patterns: Sequence[str] | None = None
) -> list[dict[str, Any]]:
    visible = await auth_store.visible_collections(conn, who)
    out = []
    for name, (coll, role) in visible.items():
        if patterns and not any(matches(p, name) for p in patterns):
            continue
        profile = await doc_store.collection_profile(conn, coll.id)
        cur = await conn.execute(
            "SELECT count(*) FROM documents WHERE collection_id = %s", (coll.id,)
        )
        row = await cur.fetchone()
        index = await index_store.get(conn, coll.id)
        out.append(
            {
                "name": name,
                "description": coll.description,
                "role": str(role),
                "documents": int(row[0]) if row else 0,
                "index": index.summary(),
                "fields": await _field_examples(conn, coll.id, profile),
                "aliases": sorted(profile.get("aliases", {})),
                "guidance": (profile.get("search") or {}).get("guidance"),
            }
        )
    return out


async def _field_examples(
    conn: AsyncConnection[Any], collection_id: int, profile: Mapping[str, Any]
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name, spec in profile.get("fields", {}).items():
        kind = str(spec.get("type"))
        entry: dict[str, Any] = {"type": kind}
        if kind in ("keyword", "keyword[]"):
            values = (
                "jsonb_array_elements_text(CASE WHEN jsonb_typeof(d.fields -> %(f)s) = 'array'"
                " THEN d.fields -> %(f)s END)"
                if kind == "keyword[]"
                else "d.fields ->> %(f)s"
            )
            cur = await conn.execute(
                f"SELECT v, count(*) FROM (SELECT {values} AS v FROM documents d"
                " WHERE d.collection_id = %(c)s) x WHERE v IS NOT NULL"
                " GROUP BY v ORDER BY count(*) DESC, v LIMIT %(n)s",
                {"f": name, "c": collection_id, "n": EXAMPLES},
            )
            entry["examples"] = [r[0] for r in await cur.fetchall()]
        elif kind in ("int", "date"):
            cast = "bigint" if kind == "int" else "text"
            cur = await conn.execute(
                f"SELECT min((d.fields ->> %(f)s)::{cast}), max((d.fields ->> %(f)s)::{cast})"
                " FROM documents d WHERE d.collection_id = %(c)s",
                {"f": name, "c": collection_id},
            )
            r = await cur.fetchone()
            entry["range"] = None if r is None or r[0] is None else [r[0], r[1]]
        out[name] = entry
    return out
