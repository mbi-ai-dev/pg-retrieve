from __future__ import annotations

import threading

import psycopg
import pytest
from psycopg import sql

from pg_retrieve.db import migrations
from pg_retrieve.db.migrations import Migration, MigrationError

pytestmark = pytest.mark.db

V1 = "0" * 64
V2 = "1" * 64


def test_shipped_files_are_numbered_from_one() -> None:
    files = migrations.shipped()
    assert [m.version for m in files] == list(range(1, len(files) + 1))


def test_migrate_applies_everything_once(conn: psycopg.Connection, schema: str) -> None:
    applied = migrations.migrate(conn, schema)
    assert [m.version for m in applied] == [m.version for m in migrations.shipped()]
    assert migrations.status(conn, schema).current
    assert migrations.migrate(conn, schema) == []


def test_default_schema_can_be_created(conn: psycopg.Connection) -> None:
    """The default of database.schema works on PostgreSQL (9.4): pg_* would not."""
    from pg_retrieve.config import load_config

    name = load_config({}).database.schema_
    exists = conn.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", (name,)).fetchone()
    if exists:
        pytest.skip(f"the test database already has a schema {name}")
    try:
        migrations.migrate(conn, name)
        assert migrations.status(conn, name).current
    finally:
        conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(name)))


def test_tables_live_in_the_schema_only(conn: psycopg.Connection, schema: str) -> None:
    migrations.migrate(conn, schema)
    tables = {
        r[0]
        for r in conn.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = %s",
            (schema,),
        )
    }
    assert {"documents", "chunks", "collections", "indexes", "schema_migrations"} <= tables
    in_public = conn.execute(
        "SELECT count(*) FROM information_schema.tables "
        "WHERE table_schema = 'public' AND table_name = 'documents'"
    ).fetchone()
    assert in_public == (0,)


def test_status_reports_pending_on_empty_schema(conn: psycopg.Connection, schema: str) -> None:
    state = migrations.status(conn, schema)
    assert not state.current
    assert state.applied == []


def test_edited_file_is_refused(
    conn: psycopg.Connection, schema: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    migrations.migrate(conn, schema)
    files = migrations.shipped()
    edited = [Migration(files[0].version, files[0].name, files[0].sql + "\n-- edit\n")]
    monkeypatch.setattr(migrations, "shipped", lambda: edited + files[1:])
    with pytest.raises(MigrationError, match="changed after it was applied"):
        migrations.migrate(conn, schema)


def test_newer_database_is_refused(conn: psycopg.Connection, schema: str) -> None:
    migrations.migrate(conn, schema)
    conn.execute(
        sql.SQL(
            "INSERT INTO {}.schema_migrations (version, name, checksum) VALUES (9999, 'x', 'x')"
        ).format(sql.Identifier(schema))
    )
    with pytest.raises(MigrationError, match="newer release"):
        migrations.status(conn, schema)


def test_failed_file_leaves_no_trace(
    conn: psycopg.Connection, schema: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    migrations.migrate(conn, schema)
    files = migrations.shipped()
    bad = Migration(len(files) + 1, "bad", "CREATE TABLE half (id int); SELECT 1/0;")
    monkeypatch.setattr(migrations, "shipped", lambda: [*files, bad])
    with pytest.raises(psycopg.errors.DivisionByZero):
        migrations.migrate(conn, schema)
    state = migrations.status(conn, schema)
    assert [m.name for m in state.pending] == ["bad"]
    half = conn.execute("SELECT to_regclass(%s)", (f"{schema}.half",)).fetchone()
    assert half == (None,)


def test_concurrent_runs_apply_each_file_once(test_dsn: str, schema: str) -> None:
    results: list[list[Migration]] = []
    failures: list[BaseException] = []

    def run() -> None:
        try:
            with psycopg.connect(test_dsn, autocommit=True) as c:
                results.append(migrations.migrate(c, schema))
        except BaseException as exc:
            failures.append(exc)

    threads = [threading.Thread(target=run) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert failures == []
    assert sorted(len(r) for r in results) == [0, 0, 0, len(migrations.shipped())]


def test_needs_autocommit(test_dsn: str, schema: str) -> None:
    with (
        psycopg.connect(test_dsn) as c,
        pytest.raises(MigrationError, match="autocommit"),
    ):
        migrations.migrate(c, schema)


# Constraints the later code relies on -------------------------------------------------


def _seed(conn: psycopg.Connection, schema: str) -> int:
    migrations.migrate(conn, schema)
    conn.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(schema)))
    row = conn.execute(
        "INSERT INTO collections (name) VALUES ('delphi/notes') RETURNING id"
    ).fetchone()
    assert row is not None
    return int(row[0])


def _document(conn: psycopg.Connection, coll: int, doc_id: str) -> int:
    row = conn.execute(
        "INSERT INTO documents (collection_id, doc_id, text, version, metadata_hash,"
        " n_lines, n_chars, origin) VALUES (%s, %s, 'x', %s, %s, 1, 1, 'ingest') RETURNING id",
        (coll, doc_id, V1, V1),
    ).fetchone()
    assert row is not None
    return int(row[0])


def test_aliases_are_unique_per_collection(conn: psycopg.Connection, schema: str) -> None:
    coll = _seed(conn, schema)
    other = conn.execute(
        "INSERT INTO collections (name) VALUES ('mbi/research') RETURNING id"
    ).fetchone()
    assert other is not None
    a = _document(conn, coll, "a")
    b = _document(conn, coll, "b")
    c = _document(conn, int(other[0]), "c")
    insert = (
        "INSERT INTO document_aliases (document_id, collection_id, scheme, value)"
        " VALUES (%s, %s, 'doi', '10.1/x')"
    )
    conn.execute(insert, (a, coll))
    conn.execute(insert, (c, other[0]))  # same DOI in another collection is fine
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute(insert, (b, coll))


@pytest.mark.parametrize("name", ["", "/delphi", "delphi/", "del phi", "a//b"])
def test_collection_names_are_checked(conn: psycopg.Connection, schema: str, name: str) -> None:
    _seed(conn, schema)
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("INSERT INTO collections (name) VALUES (%s)", (name,))


def test_service_lexicon_names_are_unique(conn: psycopg.Connection, schema: str) -> None:
    _seed(conn, schema)
    insert = (
        "INSERT INTO lexicons (collection_id, name, version, hash, body)"
        " VALUES (NULL, 'physics', 1, 'h', '{}')"
    )
    conn.execute(insert)
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute(insert)


def test_deleting_a_collection_removes_its_data(conn: psycopg.Connection, schema: str) -> None:
    coll = _seed(conn, schema)
    doc = _document(conn, coll, "a")
    idx = conn.execute(
        "INSERT INTO indexes (collection_id, chunker, chunker_version, normaliser,"
        " normaliser_version, lexical_backend) VALUES (%s, 'markdown', 'm/1/x',"
        " 'none', '1', 'tsvector') RETURNING id",
        (coll,),
    ).fetchone()
    assert idx is not None
    conn.execute(
        "INSERT INTO chunks (index_id, document_id, doc_version, seq, chunk_id, part, text,"
        " char_start, char_end, line_start, line_end, tsv)"
        " VALUES (%s, %s, %s, 0, 'c1', 'text', 'x', 0, 1, 1, 1, to_tsvector('simple', 'x'))",
        (idx[0], doc, V1),
    )
    conn.execute("DELETE FROM collections WHERE id = %s", (coll,))
    left = conn.execute("SELECT (SELECT count(*) FROM documents) + (SELECT count(*) FROM chunks)")
    assert left.fetchone() == (0,)


def test_lexical_only_index_has_no_embedding(conn: psycopg.Connection, schema: str) -> None:
    coll = _seed(conn, schema)
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(
            "INSERT INTO indexes (collection_id, chunker, chunker_version, normaliser,"
            " normaliser_version, lexical_backend, embed_model)"
            " VALUES (%s, 'markdown', 'm', 'none', '1', 'tsvector', 'gemma')",
            (coll,),
        )


# 0002: one index per collection (3.8) ---------------------------------------------------


def _with_named_indexes(
    conn: psycopg.Connection, schema: str, monkeypatch: pytest.MonkeyPatch, names: list[str]
) -> None:
    """A database as version 0.3 left it, with these indexes in one collection."""
    files = migrations.shipped()
    monkeypatch.setattr(migrations, "shipped", lambda: files[:1])
    coll = _seed(conn, schema)
    monkeypatch.setattr(migrations, "shipped", lambda: files)
    doc = _document(conn, coll, "a")
    for i, name in enumerate(names):
        idx = conn.execute(
            "INSERT INTO indexes (collection_id, name, chunker, chunker_version, normaliser,"
            " normaliser_version, lexical_backend, status) VALUES (%s, %s, 'markdown', 'm/1/x',"
            " 'none', '1', 'tsvector', 'ready') RETURNING id",
            (coll, name),
        ).fetchone()
        assert idx is not None
        if i == 0:
            conn.execute("UPDATE collections SET default_index_id = %s", (idx[0],))
        conn.execute(
            "INSERT INTO chunks (index_id, document_id, doc_version, seq, chunk_id, part, text,"
            " char_start, char_end, line_start, line_end, tsv)"
            " VALUES (%s, %s, %s, 0, 'c1', 'text', 'x', 0, 1, 1, 1, to_tsvector('simple', 'x'))",
            (idx[0], doc, V1),
        )
        conn.execute(
            "INSERT INTO document_index_state (document_id, index_id, version, state, n_chunks)"
            " VALUES (%s, %s, %s, 'ready', 1)",
            (doc, idx[0], V1),
        )


def test_a_single_index_is_kept(
    conn: psycopg.Connection, schema: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_named_indexes(conn, schema, monkeypatch, ["default"])
    assert migrations.migrate(conn, schema)[0].version == 2
    row = conn.execute(
        "SELECT i.revision, s.state, s.version, c.chunk_id FROM indexes i"
        " JOIN document_index_state s ON s.index_id = i.id JOIN chunks c ON c.index_id = i.id"
    ).fetchone()
    assert row == (1, "ready", V1, "c1")


def test_several_indexes_are_refused_by_name(
    conn: psycopg.Connection, schema: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_named_indexes(conn, schema, monkeypatch, ["default", "gemma-t4"])
    with pytest.raises(MigrationError, match=r"delphi/notes \(default, gemma-t4\)"):
        migrations.migrate(conn, schema)
    assert conn.execute("SELECT count(*) FROM chunks").fetchone() == (2,)  # nothing changed
    assert migrations.status(conn, schema).pending[0].version == 2
