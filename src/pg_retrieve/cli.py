"""The `pg-retrieve` command."""

from __future__ import annotations

import argparse
import sys

import psycopg

from pg_retrieve.auth import cli as auth_cli
from pg_retrieve.client import check as check_cli
from pg_retrieve.client import fill as fill_cli
from pg_retrieve.client import ingest as ingest_cli
from pg_retrieve.config import ConfigError, load_config, missing_secrets, schema_argument
from pg_retrieve.db import migrations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pg-retrieve")
    sub = parser.add_subparsers(dest="command", required=True)
    mig = sub.add_parser(
        "migrate",
        help="apply pending schema migrations",
        description="Connects with the libpq variables (PGHOST, PGUSER, ...) or --dsn, "
        "and migrates the schema database.schema of the configuration.",
    )
    mig.add_argument("--dsn", default="", help="libpq connection string; default: environment")
    mig.add_argument("--schema", type=schema_argument, help="overrides database.schema")
    mig.add_argument("--check", action="store_true", help="only report pending migrations")
    sub.add_parser(
        "serve",
        help="run the HTTP service",
        description="Runs the service with the configuration of PG_RETRIEVE_CONFIG and the "
        "PGR_ overrides; the database from the libpq variables.",
    )
    mcp = sub.add_parser(
        "mcp",
        help="run the MCP server on stdio, as a client of the service",
        description="Forwards MCP over stdio to the service's MCP endpoint. The URL comes "
        "from --url or PG_RETRIEVE_URL, the token from PG_RETRIEVE_TOKEN.",
    )
    mcp.add_argument("--url", help="the service URL; default PG_RETRIEVE_URL")
    mcp.add_argument(
        "--path", default="/mcp", help="the full path of the MCP endpoint (default /mcp)"
    )
    auth_cli.add_parser(sub)
    ingest_cli.add_parser(sub)
    fill_cli.add_parser(sub)
    check_cli.add_parser(sub)
    args = parser.parse_args(argv)
    if args.command == "serve":
        return _serve()
    if args.command == "mcp":
        from pg_retrieve import mcp_stdio

        return mcp_stdio.main(args.url, args.path)
    if args.command == "auth":
        return auth_cli.run(args)
    if args.command == "ingest":
        return ingest_cli.run(args)
    if args.command == "fill":
        return fill_cli.run(args)
    if args.command == "embed-check":
        return check_cli.run(args)

    try:
        schema = args.schema or load_config().database.schema_
    except ConfigError as exc:
        print(f"pg-retrieve: {exc}", file=sys.stderr)
        return 2
    try:
        with psycopg.connect(args.dsn, autocommit=True) as conn:
            if args.check:
                state = migrations.status(conn, schema)
                for m in state.pending:
                    print(f"pending {m.version:04d}_{m.name}")
                print("current" if state.current else f"{len(state.pending)} pending")
                return 0 if state.current else 1
            for m in migrations.migrate(conn, schema):
                print(f"applied {m.version:04d}_{m.name}")
            print("current")
            return 0
    except (migrations.MigrationError, psycopg.Error) as exc:
        print(f"pg-retrieve migrate: {exc}", file=sys.stderr)
        return 2


def _serve() -> int:
    import uvicorn

    from pg_retrieve.app import create_app

    try:
        config = load_config()
    except ConfigError as exc:
        print(f"pg-retrieve: {exc}", file=sys.stderr)
        return 2
    missing = missing_secrets(config)
    if missing:
        print(f"pg-retrieve: secrets not set: {', '.join(missing)}", file=sys.stderr)
        return 2
    uvicorn.run(
        create_app(config),
        host=config.server.host,
        port=config.server.port,
        log_config=None,
        access_log=False,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
