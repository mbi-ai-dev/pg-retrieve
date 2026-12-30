"""The change feed, profile changes and deletions beside other writes (docs/spec.md 10.2,
10.6)."""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as NotYet
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from helpers import h, make_collection
from psycopg import sql

from pg_retrieve.documents import feed

pytestmark = pytest.mark.db

COLL = "delphi/notes"
OTHER = "delphi/other"


@pytest.fixture
def db(conn: psycopg.Connection, schema: str) -> psycopg.Connection:
    conn.execute(sql.SQL("SET search_path = {}, public").format(sql.Identifier(schema)))
    return conn


@pytest.fixture
def colls(client: TestClient, root: str) -> str:
    make_collection(client, root, COLL)
    make_collection(client, root, OTHER)
    return root


@pytest.fixture
def pool() -> Iterator[ThreadPoolExecutor]:
    with ThreadPoolExecutor(4) as p:
        yield p


def put(client: TestClient, token: str, doc_id: str, coll: str = COLL, **body: Any) -> Any:
    body = {"text": f"# {doc_id}\n\nBody.\n", **body}
    return client.put(f"/collections/{coll}/documents/{doc_id}", json=body, headers=h(token))


def follow(client: TestClient, token: str, after: int = 0, **params: Any) -> tuple[list[str], int]:
    r = client.get("/changes", params={"after": after, **params}, headers=h(token))
    assert r.status_code == 200, r.text
    return [c["doc_id"] for c in r.json()["changes"]], r.json()["next"]


def pause_writes_of(db: psycopg.Connection, doc_id: str) -> None:
    """Writes of `doc_id` stop after their change row until the advisory lock 77 is free."""
    db.execute(
        sql.SQL(
            "CREATE FUNCTION pause() RETURNS trigger LANGUAGE plpgsql AS"
            " $$ BEGIN PERFORM pg_advisory_xact_lock_shared(77); RETURN NULL; END $$;"
            " CREATE TRIGGER pause AFTER INSERT ON document_changes FOR EACH ROW"
            " WHEN (NEW.doc_id = {}) EXECUTE FUNCTION pause()"
        ).format(sql.Literal(doc_id))
    )


def running(future: Any) -> None:
    with pytest.raises(NotYet):
        future.result(timeout=0.7)


# the change feed (10.6) ------------------------------------------------------------------


@pytest.mark.parametrize("coll", [COLL, OTHER])
def test_the_feed_waits_for_a_lower_number(
    client: TestClient, colls: str, db: psycopg.Connection, pool: ThreadPoolExecutor, coll: str
) -> None:
    assert put(client, colls, "first").status_code == 200
    pause_writes_of(db, "slow")
    with db.transaction():
        db.execute("SELECT pg_advisory_xact_lock(77)")
        slow = pool.submit(put, client, colls, "slow", coll)
        running(slow)
        assert put(client, colls, "fast").status_code == 200  # nobody waits for it
        seen, after = follow(client, colls)
        assert seen == ["first"]
        assert follow(client, colls, after) == ([], after)
    assert slow.result(timeout=10).status_code == 200
    assert follow(client, colls, after)[0] == ["slow", "fast"]


def test_the_feed_goes_on_after_a_write_that_failed(
    client: TestClient, colls: str, db: psycopg.Connection, schema: str, test_dsn: str
) -> None:
    async def fail() -> None:
        async with await psycopg.AsyncConnection.connect(
            test_dsn, options=f"-c search_path={schema},public"
        ) as c:
            await feed.announce(c)
            await feed.add(c, 1, "gone", None, "delete")
            await c.rollback()

    assert client.portal is not None
    assert follow(client, colls) == ([], 0)  # before any number was given out
    client.portal.call(fail)
    put(client, colls, "a")
    put(client, colls, "b")
    r = client.post(
        f"/collections/{COLL}/documents:delete",
        json={"doc_ids": ["a", "b"], "force": True},
        headers=h(colls),
    )
    assert r.status_code == 200, r.text
    assert follow(client, colls)[0] == ["a", "b", "a", "b"]


# a profile change beside a write (7.2) -----------------------------------------------------


def test_a_write_during_a_profile_change_gets_the_new_fields(
    client: TestClient, colls: str, db: psycopg.Connection, pool: ThreadPoolExecutor
) -> None:
    body = {"fields": {"rights": {"type": "keyword"}}}
    r = client.post("/profiles/rights", json=body, headers=h(colls))
    assert r.status_code in (200, 201), r.text
    pause_writes_of(db, "slow")
    with db.transaction():
        db.execute("SELECT pg_advisory_xact_lock(77)")
        slow = pool.submit(put, client, colls, "slow", metadata={"rights": "cc0"})
        running(slow)
        change = pool.submit(
            client.patch, f"/collections/{COLL}", json={"profile": "rights@1"}, headers=h(colls)
        )
        running(change)
        later = pool.submit(put, client, colls, "later", metadata={"rights": "cc0"})
    assert slow.result(timeout=10).status_code == 200
    assert change.result(timeout=10).status_code == 200, change.result().text
    assert later.result(timeout=10).status_code == 200
    rows = db.execute("SELECT doc_id, fields->>'rights' FROM documents ORDER BY 1").fetchall()
    assert rows == [("later", "cc0"), ("slow", "cc0")]


# deletions (10.2) --------------------------------------------------------------------------


@pytest.mark.parametrize("what", ["collection", "documents"])
def test_large_deletions_outlast_the_statement_timeout(
    client: TestClient, colls: str, db: psycopg.Connection, what: str
) -> None:
    put(client, colls, "a")
    db.execute(  # a cascade that takes longer than the default allows
        "CREATE FUNCTION slow() RETURNS trigger LANGUAGE plpgsql AS"
        " $$ BEGIN PERFORM pg_sleep(1.5); RETURN OLD; END $$;"
        " CREATE TRIGGER slow BEFORE DELETE ON chunks FOR EACH ROW EXECUTE FUNCTION slow()"
    )
    if what == "collection":
        r = client.delete(f"/collections/{COLL}", headers=h(colls))
        assert r.status_code == 204, r.text
    else:
        body = {"doc_ids": ["a"], "force": True}
        r = client.post(f"/collections/{COLL}/documents:delete", json=body, headers=h(colls))
        assert r.status_code == 200, r.text
    assert db.execute("SELECT count(*) FROM chunks").fetchone() == (0,)


def test_deleting_a_collection_waits_for_work_on_its_documents(
    client: TestClient, colls: str, db: psycopg.Connection, pool: ThreadPoolExecutor
) -> None:
    """The deletion must not hold the index while it waits for a document (10.2)."""
    put(client, colls, "a")
    with db.transaction():
        db.execute("SELECT 1 FROM documents FOR SHARE")  # as a worker's batch does
        gone = pool.submit(client.delete, f"/collections/{COLL}", headers=h(colls))
        running(gone)
        late = pool.submit(put, client, colls, "late")
        running(late)
        db.execute("SET LOCAL lock_timeout = '300ms'")
        db.execute("SELECT 1 FROM indexes FOR SHARE")
    assert gone.result(timeout=10).status_code == 204
    assert late.result(timeout=10).status_code == 404
    assert db.execute("SELECT count(*) FROM documents").fetchone() == (0,)


def test_deleting_a_collection_does_not_stop_searches(
    client: TestClient, colls: str, db: psycopg.Connection, pool: ThreadPoolExecutor
) -> None:
    put(client, colls, "a")
    put(client, colls, "b", OTHER)
    (index_id,) = db.execute(
        "SELECT i.id FROM indexes i JOIN collections c ON c.id = i.collection_id"
        " WHERE c.name = %s", (COLL,)
    ).fetchone()  # type: ignore[misc]  # fmt: skip
    db.execute(  # the vector table of a collection with a model
        f"CREATE TABLE IF NOT EXISTS chunk_vectors_{index_id} (chunk_row_id bigint PRIMARY KEY"
        " REFERENCES chunks ON DELETE CASCADE, embedding vector(3))"
    )
    db.execute(
        "CREATE FUNCTION pause() RETURNS trigger LANGUAGE plpgsql AS"
        " $$ BEGIN PERFORM pg_advisory_xact_lock_shared(77); RETURN OLD; END $$;"
        " CREATE TRIGGER pause BEFORE DELETE ON chunks FOR EACH ROW EXECUTE FUNCTION pause()"
    )
    with db.transaction():
        db.execute("SELECT pg_advisory_xact_lock(77)")
        gone = pool.submit(client.delete, f"/collections/{COLL}", headers=h(colls))
        running(gone)
        search = pool.submit(
            client.post, "/search", json={"query": "body", "mode": "lex"}, headers=h(colls)
        )
        r = search.result(timeout=5)
        assert r.status_code == 200, r.text
        assert {x["doc_id"] for x in r.json()["hits"]} == {"a", "b"}
    assert gone.result(timeout=10).status_code == 204
    assert db.execute("SELECT to_regclass(%s)", (f"chunk_vectors_{index_id}",)).fetchone() == (
        None,
    )


@pytest.fixture
def config_overrides(request: pytest.FixtureRequest) -> dict[str, Any]:
    if "outlast" in request.node.name:
        return {"database": {"statement_timeout_ms": 1000}}
    return {}
