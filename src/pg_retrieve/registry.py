"""Versioned lexicons and profiles (docs/spec.md 2.6, 7.2).

Both are named, immutable, numbered versions owned by a collection or by the service.
They share storage and rules here; only validation differs.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from psycopg import AsyncConnection, sql
from psycopg.types.json import Jsonb

from pg_retrieve import normalising, plain
from pg_retrieve.client.hashing import canonical_json
from pg_retrieve.profiles import BUILTIN, FIELD_TYPES

Kind = Literal["lexicons", "profiles"]
KINDS: tuple[Kind, ...] = ("lexicons", "profiles")
NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_FIELD = re.compile(r"^[a-z][a-z0-9_]*$")
_REF = re.compile(r"^([a-z0-9][a-z0-9_-]*)@(latest|[1-9][0-9]*)$")


class RegistryError(Exception):
    def __init__(self, status: int, error: str, message: str, **detail: Any) -> None:
        super().__init__(message)
        self.status = status
        self.error = error
        self.message = message
        self.detail = detail


@dataclass(frozen=True)
class Entry:
    id: int
    collection_id: int | None
    name: str
    version: int
    hash: str
    created_by: int | None
    created_at: datetime
    body: dict[str, Any] | None = None

    @property
    def ref(self) -> str:
        return f"{self.name}@{self.version}"

    def out(self, with_body: bool = False) -> dict[str, Any]:
        d: dict[str, Any] = {
            "name": self.name,
            "version": self.version,
            "hash": self.hash,
            "scope": "service" if self.collection_id is None else "collection",
            "created_by": self.created_by,
            "created_at": self.created_at,
        }
        if with_body:
            d["body"] = self.body
        return d


def content_hash(body: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(body).encode()).hexdigest()


# validation ------------------------------------------------------------------------------

_STR_LISTS = ("latex_greek", "latex_names", "subscripts", "units")
_STR_MAPS = ("greek", "pairs", "charges")


def _is_str_list(v: Any) -> bool:
    return isinstance(v, list) and all(isinstance(i, str) for i in v)


def _is_str_map(v: Any) -> bool:
    return isinstance(v, dict) and all(isinstance(x, str) for x in v.values())


def _regex_problem(where: str, pattern: str) -> str | None:
    try:
        re.compile(pattern)
    except re.error as exc:
        return f"{where}: the regex does not compile: {exc}"
    return None


def validate_lexicon(body: dict[str, Any], service: bool) -> list[str]:
    """The shape of 2.3, and tables the normaliser can work with; regexes only with `service`,
    from a service administrator."""
    known = {"version", "particles", "aliases", *_STR_LISTS, *_STR_MAPS}
    problems = [f"unknown section {k!r}" for k in body if k not in known]
    if "version" in body and not isinstance(body["version"], str):
        problems.append("version: must be a string")
    if "particles" in body and not isinstance(body["particles"], str):
        problems.append("particles: must be a string of letters")
    problems += [
        f"{k}: must be a list of strings"
        for k in _STR_LISTS
        if k in body and not _is_str_list(body[k])
    ]
    problems += [
        f"{k}: must map strings to strings"
        for k in _STR_MAPS
        if k in body and not _is_str_map(body[k])
    ]
    greek = body.get("greek")
    if isinstance(greek, dict):
        problems += [
            f"greek: {k!r} is not a single letter" for k in greek if len(k) != 1 or not k.isalpha()
        ]
    aliases = body.get("aliases", {})
    if not isinstance(aliases, dict):
        return [*problems, "aliases: must map tokens to lists of phrases"]
    for token, phrases in aliases.items():
        if not _is_str_list(phrases):
            problems.append(f"aliases.{token}: must be a list of strings")
            continue
        for p in phrases:
            if not p.strip():
                problems.append(f"aliases.{token}: a phrase is empty")
            elif len(p) > 2 and p.startswith("/") and p.endswith("/"):
                if not service:
                    problems.append(f"aliases.{token}: regexes only from service administrators")
                elif (msg := _regex_problem(f"aliases.{token}", p[1:-1])) is not None:
                    problems.append(msg)
    return problems


GUIDANCE_CHARS = 2000


def _replace_problem(where: str, step: str) -> str | None:
    """A `replace:<regex>:<replacement>` step that cannot run."""
    pattern, _, repl = step[len("replace:") :].rpartition(":")
    if (msg := _regex_problem(where, pattern)) is not None:
        return msg
    try:
        re.compile(pattern).sub(repl, "")
    except (re.error, IndexError) as exc:
        return f"{where}: the replacement does not work: {exc}"
    return None


_STEPS = {"lower", "upper", "trim", "collapse_space"}


def validate_profile(body: dict[str, Any], service: bool) -> list[str]:
    """7.2, 7.3 and 7.5: the parts the core reads; others are unchecked."""
    problems: list[str] = []
    fields = body.get("fields", {})
    if not isinstance(fields, dict):
        problems.append("fields: must be a mapping")
        fields = {}
    for name, spec in fields.items():
        if not _FIELD.match(name):
            problems.append(f"fields.{name}: names are lowercase letters, digits and _")
        if not isinstance(spec, dict) or spec.get("type") not in FIELD_TYPES:
            problems.append(f"fields.{name}: type must be one of {', '.join(FIELD_TYPES)}")
        elif set(spec) - {"type", "from"} or not isinstance(spec.get("from", ""), str):
            problems.append(f"fields.{name}: only 'type' and a 'from' path")
    problems += _listing_problems(body.get("listing"), fields)
    problems += _search_problems(body.get("search"))
    aliases = body.get("aliases", {})
    if not isinstance(aliases, dict):
        return [*problems, "aliases: must be a mapping"]
    for scheme, spec in aliases.items():
        where = f"aliases.{scheme}"
        if not isinstance(spec, dict) or set(spec) - {"from", "normalise"}:
            problems.append(f"{where}: only 'from' and 'normalise'")
            continue
        if not isinstance(spec.get("from", ""), str):
            problems.append(f"{where}.from: must be a metadata path")
        steps = spec.get("normalise", [])
        if not _is_str_list(steps):
            problems.append(f"{where}.normalise: must be a list of steps")
            continue
        for step in steps:
            if step in _STEPS or step.startswith("strip_prefix:"):
                continue
            if step.startswith("replace:"):
                if not service:
                    problems.append(f"{where}: replace: steps only in service profiles")
                elif (msg := _replace_problem(where, step)) is not None:
                    problems.append(msg)
                continue
            problems.append(f"{where}: unknown step {step!r}")
    return problems


def _listing_problems(listing: Any, fields: dict[str, Any]) -> list[str]:
    """7.5: `listing.fields` names declared fields, `listing.summary` is a metadata path."""
    if listing is None:
        return []
    if not isinstance(listing, dict) or set(listing) - {"fields", "summary"}:
        return ["listing: only 'fields' and 'summary'"]
    problems: list[str] = []
    names = listing.get("fields", [])
    if not _is_str_list(names):
        problems.append("listing.fields: must be a list of field names")
    else:
        problems += [f"listing.fields: {n} is not declared" for n in names if n not in fields]
    if not isinstance(listing.get("summary", ""), str):
        problems.append("listing.summary: must be a metadata path")
    return problems


def _search_problems(search: Any) -> list[str]:
    """7.5: `search.expand_prompt` and `search.guidance`, both text."""
    if search is None:
        return []
    if not isinstance(search, dict) or set(search) - {"expand_prompt", "guidance"}:
        return ["search: only 'expand_prompt' and 'guidance'"]
    problems = [f"search.{k}: must be a string" for k, v in search.items() if not _is_text(v)]
    if not problems and len(search.get("guidance") or "") > GUIDANCE_CHARS:
        problems.append(f"search.guidance: at most {GUIDANCE_CHARS} characters")
    return problems


def _is_text(v: Any) -> bool:
    return v is None or isinstance(v, str)


VALIDATORS = {"lexicons": validate_lexicon, "profiles": validate_profile}


# storage ----------------------------------------------------------------------------------

_COLUMNS = "id, collection_id, name, version, hash, created_by, created_at"


def _table(kind: Kind) -> sql.Identifier:
    assert kind in KINDS
    return sql.Identifier(kind)


def _entry(row: Any, body: bool = False) -> Entry:
    return Entry(
        row[0],
        row[1],
        row[2],
        row[3],
        row[4],
        row[5],
        row[6],
        body=dict(row[7]) if body else None,
    )


async def listing(conn: AsyncConnection[Any], kind: Kind, collection_id: int | None) -> list[Entry]:
    cur = await conn.execute(
        sql.SQL(
            "SELECT {} FROM {} WHERE collection_id IS NOT DISTINCT FROM %s ORDER BY name, version"
        ).format(sql.SQL(_COLUMNS), _table(kind)),
        (collection_id,),
    )
    return [_entry(r) for r in await cur.fetchall()]


async def fetch(
    conn: AsyncConnection[Any], kind: Kind, collection_id: int | None, name: str, version: str
) -> Entry | None:
    """One version, or the latest with `version` "latest"."""
    args: tuple[int, ...]
    if version == "latest":
        cond, args = sql.SQL("ORDER BY version DESC LIMIT 1"), ()
    elif version.isdigit():
        cond, args = sql.SQL("AND version = %s"), (int(version),)
    else:
        return None
    cur = await conn.execute(
        sql.SQL(
            "SELECT {}, body FROM {} WHERE collection_id IS NOT DISTINCT FROM %s AND name = %s {}"
        ).format(sql.SQL(_COLUMNS), _table(kind), cond),
        (collection_id, name, *args),
    )
    row = await cur.fetchone()
    return _entry(row, body=True) if row else None


async def upload(
    conn: AsyncConnection[Any],
    kind: Kind,
    collection_id: int | None,
    name: str,
    body: Any,
    principal_id: int | None,
) -> tuple[Entry, bool]:
    """Store the next version, or return the latest when it has the same content."""
    if not NAME.match(name):
        raise RegistryError(422, "invalid", "names are lowercase letters, digits, _ and -")
    if not isinstance(body, dict):
        raise RegistryError(422, "invalid", "the body must be a JSON object")
    if (found := plain.problem(body)) is not None:
        raise RegistryError(422, "invalid", f"the {kind[:-1]} was rejected", problems=[found])
    problems = VALIDATORS[kind](body, collection_id is None)
    if kind == "lexicons" and not problems:
        try:  # the normaliser factory must accept it (2.6)
            normalising.build("physics", body)
        except normalising.NormaliserError as exc:
            problems.append(str(exc))
    if problems:
        raise RegistryError(422, "invalid", f"the {kind[:-1]} was rejected", problems=problems)
    digest = content_hash(body)
    # serialise uploads of one name, so two concurrent uploads cannot take one number
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (f"{kind}:{collection_id}:{name}",),
    )
    latest = await fetch(conn, kind, collection_id, name, "latest")
    if latest is not None and latest.hash == digest:
        return latest, False
    cur = await conn.execute(
        sql.SQL(
            "INSERT INTO {} (collection_id, name, version, hash, body, created_by)"
            " VALUES (%s, %s, %s, %s, %s, %s) RETURNING {}, body"
        ).format(_table(kind), sql.SQL(_COLUMNS)),
        (
            collection_id,
            name,
            (latest.version if latest else 0) + 1,
            digest,
            Jsonb(body),
            principal_id,
        ),
    )
    row = await cur.fetchone()
    assert row is not None
    return _entry(row, body=True), True


async def delete(
    conn: AsyncConnection[Any], kind: Kind, collection_id: int | None, name: str, version: str
) -> Entry:
    entry = await fetch(conn, kind, collection_id, name, version)
    if entry is None:
        raise RegistryError(404, "not_found", f"{kind[:-1]} not found")
    user = (
        "SELECT c.name FROM indexes i JOIN collections c ON c.id = i.collection_id"
        " WHERE i.lexicon_id = %s ORDER BY c.name"
        if kind == "lexicons"
        else "SELECT name FROM collections WHERE profile_id = %s"
    )
    cur = await conn.execute(user, (entry.id,))
    users = [str(r[0]) for r in await cur.fetchall()]
    if users:
        raise RegistryError(409, "in_use", f"{entry.ref} is in use", used_by=users)
    await conn.execute(sql.SQL("DELETE FROM {} WHERE id = %s").format(_table(kind)), (entry.id,))
    return entry


async def resolve(
    conn: AsyncConnection[Any], kind: Kind, collection_id: int | None, ref: str
) -> Entry:
    """`name@n` or `name@latest`: the collection's own object first, then the service's."""
    m = _REF.match(ref)
    if not m:
        raise RegistryError(422, "invalid", f"{ref!r}: expected name@<version> or name@latest")
    scopes = [collection_id, None] if collection_id is not None else [None]
    for scope in scopes:
        entry = await fetch(conn, kind, scope, m.group(1), m.group(2))
        if entry is not None:
            return entry
    raise RegistryError(422, "invalid", f"no {kind[:-1]} {ref}")


async def by_id(conn: AsyncConnection[Any], kind: Kind, entry_id: int) -> Entry | None:
    cur = await conn.execute(
        sql.SQL("SELECT {}, body FROM {} WHERE id = %s").format(sql.SQL(_COLUMNS), _table(kind)),
        (entry_id,),
    )
    row = await cur.fetchone()
    return _entry(row, body=True) if row else None


async def register_builtins(conn: AsyncConnection[Any]) -> list[str]:
    """The shipped service profiles and the `physics` lexicon (2.6, 7.2).

    Adds a version only when the content is new.
    """
    shipped: list[tuple[Kind, str, dict[str, Any]]] = [
        ("profiles", name, body) for name, body in BUILTIN.items()
    ]
    shipped.append(("lexicons", "physics", normalising.shipped("physics-lexicon")))
    added = []
    for kind, name, body in shipped:
        entry, created = await upload(conn, kind, None, name, body, None)
        if created:
            added.append(f"{kind[:-1]} {entry.ref}")
    return added
