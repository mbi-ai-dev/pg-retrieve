"""`pg-retrieve auth`: principals, tokens, static groups and grants with database access.

For bootstrapping the first service administrator and for operators (docs/spec.md 1.7).
Connects with --dsn or the libpq variables; acts in the schema database.schema.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from typing import Any

import psycopg
from psycopg import AsyncConnection, sql

from pg_retrieve.auth import store
from pg_retrieve.auth.model import LOCAL_SUBJECT, Role, valid_pattern
from pg_retrieve.config import Config, ConfigError, load_config, schema_argument

ROLES = ["read", "write", "admin"]


def add_parser(sub: Any) -> None:
    auth = sub.add_parser(
        "auth",
        help="manage principals, tokens, static groups and grants",
        description="Direct database access, for bootstrapping and operators. "
        "Connects with --dsn or the libpq variables.",
    )
    auth.add_argument("--dsn", default="", help="libpq connection string; default: environment")
    auth.add_argument("--schema", type=schema_argument, help="overrides database.schema")
    cmd = auth.add_subparsers(dest="auth_command", required=True)

    p = cmd.add_parser("principal", help="create, disable or enable a local principal")
    p.add_argument("action", choices=["create", "disable", "enable"])
    p.add_argument("subject", help="a local name, without ':'")
    p.add_argument("--name", help="display name")
    p.add_argument("--email")

    token = cmd.add_parser("token", help="create, list or revoke tokens")
    actions = token.add_subparsers(dest="action", required=True)
    ls = actions.add_parser("list", help="list tokens, without their secrets")
    ls.add_argument("subject", nargs="?", help="only of this principal")
    rt = actions.add_parser("revoke", help="revoke a token by id, at once and for good")
    rt.add_argument("token_id", type=int)
    t = actions.add_parser("create", help="create a token for a principal; prints it once")
    t.add_argument("subject")
    t.add_argument("--label", required=True)
    t.add_argument("--days", type=int, help="expiry in days (default auth.token_default_days)")
    t.add_argument("--ceiling", choices=ROLES, help="role ceiling")
    t.add_argument("--pattern", help="collection pattern, a name or prefix/*")
    t.add_argument(
        "--full-text",
        action="store_true",
        help="may read restricted text in full, in the collections the principal can read",
    )

    g = cmd.add_parser("group", help="add or remove a static group member")
    g.add_argument("action", choices=["add", "remove"])
    g.add_argument("group", help="group name without the static prefix")
    g.add_argument("subject")

    gr = cmd.add_parser("grant", help="grant a role on a collection or prefix/*")
    gr.add_argument("kind", choices=["principal", "group"])
    gr.add_argument("subject", help="principal subject, or group name with its prefix")
    gr.add_argument("pattern")
    gr.add_argument("role", choices=ROLES)

    rv = cmd.add_parser("revoke", help="delete a grant by id")
    rv.add_argument("grant_id", type=int)

    cmd.add_parser("grants", help="list all grants")


def run(args: argparse.Namespace) -> int:
    try:
        config = load_config()
    except ConfigError as exc:
        print(f"pg-retrieve: {exc}", file=sys.stderr)
        return 2
    try:
        return asyncio.run(_run(args, config))
    except (store.AuthError, ValueError) as exc:
        print(f"pg-retrieve auth: {exc}", file=sys.stderr)
        return 1
    except psycopg.Error as exc:
        print(f"pg-retrieve auth: database: {exc}", file=sys.stderr)
        return 2


async def _run(args: argparse.Namespace, config: Config) -> int:
    schema = args.schema or config.database.schema_
    async with await AsyncConnection.connect(args.dsn) as conn:
        await conn.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(schema)))
        out = await _dispatch(conn, args, config)
        await conn.commit()
    if out:
        print(out)
    return 0


async def _dispatch(conn: AsyncConnection[Any], args: argparse.Namespace, config: Config) -> str:
    match args.auth_command:
        case "principal":
            if args.action == "create":
                if not LOCAL_SUBJECT.match(args.subject):
                    raise ValueError("a local subject has letters, digits, '.', '_', '@', '-'")
                pid = await store.create_principal(conn, args.subject, args.name, args.email)
                await _audit(conn, "principal.create", args.subject)
                return f"principal {args.subject} (id {pid})"
            await store.set_disabled(conn, args.subject, args.action == "disable")
            await _audit(conn, f"principal.{args.action}", args.subject)
            return f"principal {args.subject} {args.action}d"
        case "token" if args.action == "list":
            owner = await store.principal_id(conn, args.subject) if args.subject else None
            return _token_table(await store.list_all_tokens(conn, owner))
        case "token" if args.action == "revoke":
            subject = await store.revoke_any_token(conn, args.token_id)
            if subject is None:
                raise store.AuthError(f"no token {args.token_id}, or it is already revoked")
            await _audit(conn, "token.revoke", str(args.token_id))
            return f"token {args.token_id} of {subject} revoked"
        case "token":
            if args.pattern is not None and not valid_pattern(args.pattern):
                raise ValueError("a pattern is a collection name or a prefix followed by /*")
            new = await store.create_token(
                conn,
                await store.principal_id(conn, args.subject),
                args.label,
                config.auth,
                expires_in_days=args.days,
                role_ceiling=Role.parse(args.ceiling) if args.ceiling else None,
                collection_pattern=args.pattern,
                full_text=args.full_text,
            )
            await _audit(conn, "token.create", str(new.id), full_text=args.full_text)
            return f"{new.token}\n(id {new.id}, expires {new.expires_at:%Y-%m-%d})"
        case "group":
            if args.action == "add":
                await store.add_member(conn, args.group, args.subject)
            elif not await store.remove_member(conn, args.group, args.subject):
                raise store.AuthError(f"{args.subject} is not in {args.group}")
            await _audit(conn, f"group.{args.action}", f"{args.group}:{args.subject}")
            return ""
        case "grant":
            if not valid_pattern(args.pattern):
                raise ValueError("a pattern is a collection name or a prefix followed by /*")
            grant = await store.put_grant(
                conn, args.kind, args.subject, args.pattern, Role.parse(args.role), None
            )
            await _audit(conn, "grant.put", str(grant.id))
            return f"grant {grant.id}"
        case "revoke":
            if await store.delete_grant(conn, args.grant_id) is None:
                raise store.AuthError(f"no grant {args.grant_id}")
            await _audit(conn, "grant.delete", str(args.grant_id))
            return ""
        case "grants":
            rows = await store.list_grants(conn)
            return "\n".join(
                f"{g.id}\t{g.subject_kind}\t{g.subject}\t{g.pattern}\t{g.role}" for g in rows
            )
    raise ValueError(f"unknown command {args.auth_command}")


def _token_table(rows: list[dict[str, Any]]) -> str:
    """Tab-separated, with a header: nine columns are too many to guess."""
    lines = [
        ["id", "state", "principal", "label", "ceiling", "pattern", "created", "expires", "used"]
    ]
    for r in rows:
        dates = [r["created_at"], r["expires_at"], r["last_used_at"]]
        lines.append(
            [
                str(r["id"]),
                r["state"],
                r["subject"],
                " ".join(r["label"].split()) + (" (full text)" if r["full_text"] else ""),
                r["role_ceiling"] or "-",
                r["collection_pattern"] or "-",
                *(f"{d:%Y-%m-%d}" if d else "-" for d in dates),
            ]
        )
    return "\n".join("\t".join(line) for line in lines)


async def _audit(
    conn: AsyncConnection[Any], action: str, object_id: str, *, full_text: bool = False
) -> None:
    detail: dict[str, Any] = {"via": "cli", **({"full_text": True} if full_text else {})}
    await store.audit(conn, None, action, "ok", object_id=object_id, detail=detail)
