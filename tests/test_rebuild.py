"""Rebuilding the index of a collection (docs/spec.md 3.5)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as NotYet

import psycopg
import pytest
from fastapi.testclient import TestClient
from helpers import Cli, configure, h, rebuild
from test_indexes_api import (  # noqa: F401
    BASE,
    COLL,
    MODELS,
    SMALL,
    TEXT,
    FakeEmbedder,
    batch,
    chunks,
    config_overrides,
    db,
    drain,
    embedders,
    fake,
    put,
    state,
    vector_tables,
    writer,
)

from pg_retrieve.client import content_hash
from pg_retrieve.embedding import PermanentEmbeddingError
from pg_retrieve.indexes import queue
from pg_retrieve.indexes import rebuild as rebuild_mod

pytestmark = pytest.mark.db

PHYSICS = {"normaliser": "physics", "lexicon": "physics@1"}


def search(client: TestClient, token: str, query: str, mode: str) -> list[str]:
    r = client.post("/search", json={"query": query, "mode": mode}, headers=h(token))
    assert r.status_code == 200, r.text
    return [x["doc_id"] for x in r.json()["hits"]]


def count(conn: psycopg.Connection, what: str) -> int:
    row = conn.execute(f"SELECT count(*) FROM {what}").fetchone()
    assert row is not None
    return int(row[0])


def vector_count(conn: psycopg.Connection) -> int:
    row = conn.execute("SELECT id FROM indexes").fetchone()
    assert row is not None
    return count(conn, f"chunk_vectors_{row[0]}")


@pytest.fixture
def filled(client: TestClient, writer: str, root: str) -> str:  # noqa: F811
    """Two documents, embedded by `fake`; returns the root token."""
    rebuild(client, root, COLL, embedding="fake")
    put(client, writer, "rb")
    put(client, writer, "small", SMALL)
    drain(client)
    return root


def test_nothing_to_change(
    client: TestClient, filled: str, db: psycopg.Connection, fake: FakeEmbedder  # noqa: F811
) -> None:  # fmt: skip
    before = chunks(db, "rb")
    fake.inputs.clear()
    for settings in ({}, {"vectors": True}, {"chunker": "markdown", "fill": "none"}):
        got = rebuild(client, filled, COLL, **settings)
        assert (got["changed"], got["removed"], got["affected_documents"]) == (False, [], 0)
        assert (got["queued"], got["states"]["ready"]) == (0, 2)
    assert client.post(f"{BASE}/index:rebuild", headers=h(filled)).json()["changed"] is False
    assert chunks(db, "rb") == before
    assert fake.inputs == []


def test_another_embedding_keeps_chunks_and_lexical_data(
    client: TestClient, filled: str, db: psycopg.Connection, fake: FakeEmbedder  # noqa: F811
) -> None:  # fmt: skip
    before = chunks(db, "rb")
    got = rebuild(client, filled, COLL, embedding="worker")  # the server cannot call it
    assert (got["changed"], got["removed"], got["affected_documents"]) == (True, ["vectors"], 2)
    assert got["embedding"]["dimension"] == 3
    assert got["states"] == {"pending": 0, "lexical": 2, "ready": 0, "failed": 0}
    assert vector_count(db) == 0
    assert chunks(db, "rb") == before
    assert search(client, filled, "quarks", "lex") == ["small"]
    drain(client)
    assert state(db, "rb")["state"] == "lexical"  # waits for a worker
    assert not state(db, "rb")["queued"]

    fake.inputs.clear()
    assert rebuild(client, filled, COLL, embedding="fake")["queued"] == 2
    drain(client)
    assert len(fake.inputs) == vector_count(db) == count(db, "chunks")
    assert state(db, "rb")["state"] == "ready"

    got = rebuild(client, filled, COLL, embedding=None)
    assert (got["embedding"], got["states"]["ready"], got["affected_documents"]) == (None, 2, 0)
    assert vector_tables(db) == 0


def test_another_normaliser_keeps_the_vectors(
    client: TestClient, filled: str, db: psycopg.Connection, fake: FakeEmbedder  # noqa: F811
) -> None:  # fmt: skip
    client.post(f"{BASE}/index:refresh-stats", headers=h(filled))
    before, vectors = chunks(db, "rb"), vector_count(db)
    fake.inputs.clear()
    got = rebuild(client, filled, COLL, **PHYSICS)
    assert (got["removed"], got["affected_documents"], got["queued"]) == (["lexical"], 2, 2)
    assert got["states"]["pending"] == 2
    assert count(db, "lex_index_stats") == count(db, "lex_term_stats") == 0
    assert search(client, filled, "quarks", "lex") == []
    assert set(search(client, filled, "quarks", "vec")) == {"rb", "small"}  # unaffected
    drain(client)
    assert search(client, filled, "quarks", "lex") == ["small"]
    assert fake.inputs == ["query: quarks"]  # no chunk was embedded again
    assert vector_count(db) == vectors
    assert [r["chunk_id"] for r in chunks(db, "rb")] == [r["chunk_id"] for r in before]
    assert client.get(f"{BASE}/index", headers=h(filled)).json()["states"]["ready"] == 2
    assert rebuild(client, filled, COLL)["changed"] is False
    got = rebuild(client, filled, COLL, normaliser="none", lexicon=None)
    assert (got["normaliser"], got["lexicon"]) == ("none", None)


def test_another_chunker_replaces_the_chunks(
    client: TestClient, filled: str, db: psycopg.Connection  # noqa: F811
) -> None:  # fmt: skip
    old = {r["chunk_id"] for r in chunks(db, "rb")}
    everything = count(db, "chunks")
    got = rebuild(client, filled, COLL, chunker_options={"target_chars": 1000, "max_chars": 1500})
    assert got["removed"] == ["chunks", "vectors", "lexical"]
    assert got["states"]["pending"] == 2
    assert got["chunker_options"]["max_chars"] == 1500
    assert (count(db, "chunks"), vector_count(db)) == (0, 0)
    assert count(db, "chunk_history") == everything
    assert search(client, filled, "quarks", "hybrid") == []
    drain(client)
    new = {r["chunk_id"] for r in chunks(db, "rb")}
    assert len(new) > len(old)
    assert not new & old
    assert search(client, filled, "quarks", "lex") == ["small"]
    r = client.get(f"/chunks/{next(iter(old))}", headers=h(filled))
    assert (r.status_code, r.json()["error"]) == (410, "superseded")
    assert "rebuilt" in r.json()["message"]


def test_fill_none_leaves_only_lexical_data_to_the_server(
    client: TestClient, filled: str, db: psycopg.Connection, fake: FakeEmbedder  # noqa: F811
) -> None:  # fmt: skip
    rebuild(client, filled, COLL, embedding=None)
    fake.inputs.clear()
    got = rebuild(client, filled, COLL, embedding="fake", fill="none", **PHYSICS)
    assert (got["states"]["pending"], got["queued"]) == (2, 2)
    drain(client)
    assert fake.inputs == []  # though the server could call the model
    got = client.get(f"{BASE}/index", headers=h(filled)).json()
    assert (got["states"]["lexical"], got["queued"]) == (2, 0)

    got = rebuild(client, filled, COLL, chunker_options={"max_chars": 3000}, fill="none")
    assert (got["states"]["pending"], got["queued"]) == (2, 0)
    # a write asks the server after all
    assert put(client, filled, "small", SMALL)["state"] == "lexical"
    drain(client)
    assert state(db, "small")["state"] == "ready"
    assert state(db, "rb")["state"] == "pending"


def test_versions_in_progress_start_again(
    client: TestClient, filled: str, db: psycopg.Connection  # noqa: F811
) -> None:  # fmt: skip
    new = TEXT + "\nA later remark on taus.\n"
    put(client, filled, "rb", new)  # the old version is served until this one is embedded
    assert state(db, "rb")["version"] == content_hash(TEXT)
    rebuild(client, filled, COLL, **PHYSICS)
    assert chunks(db, "rb") == []
    st = state(db, "rb")
    assert (st["state"], st["version"], st["n_chunks"]) == ("pending", None, None)
    drain(client)
    assert (state(db, "rb")["state"], state(db, "rb")["version"]) == ("ready", content_hash(new))
    assert search(client, filled, "taus", "lex") == ["rb"]


def test_a_write_during_a_rebuild_keeps_the_lexical_work(
    client: TestClient, filled: str, db: psycopg.Connection  # noqa: F811
) -> None:  # fmt: skip
    rebuild(client, filled, COLL, **PHYSICS)
    put(client, filled, "small", "# Small\n\nA new text.\n", fill="none")
    assert state(db, "small")["queued"]
    drain(client)
    # the served version is found again; the new one waits for its worker
    assert search(client, filled, "quarks", "lex") == ["small"]
    st = state(db, "small")
    assert (st["state"], st["queued"], st["n_chunks"]) == ("pending", False, None)


class Interrupted(FakeEmbedder):
    """Runs `during` once, while a batch of the queue is being embedded."""

    during: Callable[[], Awaitable[None]] | None = None
    then: Exception | None = None

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        out = await super().embed(texts)
        if self.during is not None:
            run, self.during = self.during, None
            await run()
            if self.then is not None:
                raise self.then
        return out


@pytest.mark.parametrize("then", [None, PermanentEmbeddingError("bad output")])
@pytest.mark.parametrize("fake", [Interrupted()])
def test_work_from_before_a_rebuild_is_discarded(
    client: TestClient,
    writer: str,  # noqa: F811
    root: str,
    db: psycopg.Connection,  # noqa: F811
    fake: Interrupted,  # noqa: F811
    then: Exception | None,
) -> None:
    rebuild(client, root, COLL, embedding="fake")
    put(client, writer, "rb")
    svc = client.app.state.service  # type: ignore[attr-defined]

    async def change() -> None:
        async with svc.pool.connection() as conn:
            cur = await conn.execute("SELECT collection_id FROM indexes")
            (coll,) = await cur.fetchone()
            given = {"chunker_options": {"target_chars": 1000, "max_chars": 1500}}
            await rebuild_mod.rebuild(conn, svc.config, coll, given)

    fake.during, fake.then = change, then
    fake.inputs.clear()
    drain(client)
    st = state(db, "rb")
    assert (st["state"], st["queued"], st["attempts"], st["error"]) == ("ready", False, 0, None)
    # the first batch, one old chunk, thrown away, then every new chunk once
    assert len(fake.inputs) == 1 + st["n_chunks"]
    assert vector_count(db) == st["n_chunks"] == count(db, "chunks")


def test_a_worker_with_old_settings_is_refused(
    client: TestClient, filled: str, db: psycopg.Connection  # noqa: F811
) -> None:  # fmt: skip
    old = client.get(f"{BASE}/index", headers=h(filled)).json()
    rebuild(client, filled, COLL, embedding="worker", fill="none")
    common = {
        "doc_id": "small",
        "version": content_hash(SMALL),
        "chunker_version": old["chunker_version"],
        "n_chunks": 1,
        "chunks": [],
    }
    r = batch(client, filled, embed_fingerprint=old["embedding"]["fingerprint"], **common)
    assert (r.status_code, r.json()["error"]) == (409, "fingerprint_mismatch")


def test_writes_and_deletions_wait_for_a_rebuild(
    client: TestClient, filled: str, db: psycopg.Connection  # noqa: F811
) -> None:  # fmt: skip
    calls: list[Callable[[], object]] = [
        lambda: put(client, filled, "rb", SMALL),
        lambda: client.delete(f"{BASE}/documents/rb", headers=h(filled)),
        lambda: client.post(
            f"{BASE}/documents:delete",
            json={"doc_ids": ["small"], "force": True},
            headers=h(filled),
        ),
    ]
    with ThreadPoolExecutor(1) as pool:
        for call in calls:
            with db.transaction():
                db.execute("SELECT 1 FROM indexes FOR NO KEY UPDATE")  # as a rebuild does
                running = pool.submit(call)
                with pytest.raises(NotYet):
                    running.result(timeout=0.5)
            running.result(timeout=10)
    assert count(db, "documents") == 0


def hybrid(client: TestClient, token: str) -> tuple[list[str], list[str]]:
    """The documents the lexical leg found, and what the response says of the vectors."""
    r = client.post("/search", json={"query": "quarks"}, headers=h(token))
    assert r.status_code == 200, r.text
    lexical = [x["doc_id"] for x in r.json()["hits"] if x["scores"]["lex"] is not None]
    return lexical, [*r.json()["notes"], *r.json()["vector_unavailable"].values()]


@pytest.mark.parametrize("settings", [{"embedding": "worker"}, {"chunker_options": {}}])
def test_searches_go_on_while_a_rebuild_replaces_the_vectors(
    client: TestClient,
    filled: str,
    db: psycopg.Connection,  # noqa: F811
    settings: dict[str, object],
) -> None:
    """Between the last statement of the rebuild and its commit (3.5)."""
    if "chunker_options" in settings:
        settings = {"chunker_options": {"target_chars": 1000, "max_chars": 1500}}
    svc = client.app.state.service  # type: ignore[attr-defined]
    seen: list[tuple[list[str], list[str]]] = []

    async def change() -> None:
        async with svc.pool.connection() as conn:
            cur = await conn.execute("SELECT collection_id FROM indexes")
            (coll,) = await cur.fetchone()
            if "embedding" in settings:
                configure(client, **settings)
            given = {k: v for k, v in settings.items() if k != "embedding"}
            await rebuild_mod.rebuild(conn, svc.config, coll, given)
            seen.append(await asyncio.to_thread(hybrid, client, filled))

    assert client.portal is not None
    client.portal.call(change)
    ((lexical, notes),) = seen
    assert lexical == ["small"]
    # with a new model the old vectors are left out from the start
    want = "index is outdated" if "embedding" in settings else "rebuilt during the search"
    assert any(want in n for n in notes)


def test_the_vector_leg_survives_a_dropped_table(
    client: TestClient, filled: str, db: psycopg.Connection  # noqa: F811
) -> None:  # fmt: skip
    (index_id,) = db.execute("SELECT id FROM indexes").fetchone()  # type: ignore[misc]
    db.execute(f"DROP TABLE chunk_vectors_{index_id}")
    lexical, notes = hybrid(client, filled)
    assert lexical == ["small"]
    assert any("rebuilt during the search" in n for n in notes)


def test_the_rebuild_is_audited(
    client: TestClient, filled: str, db: psycopg.Connection, run_cli: Cli  # noqa: F811
) -> None:  # fmt: skip
    db.execute("DELETE FROM audit")
    rebuild(client, filled, COLL)  # nothing changed, nothing recorded
    rebuild(client, filled, COLL, vectors=False)
    cur = db.execute("SELECT collection, detail FROM audit WHERE action = 'index.rebuild'")
    ((name, detail),) = cur.fetchall()
    assert name == COLL
    assert detail == {"settings": ["vectors"], "removed": ["vectors"], "fill": "server"}


def test_a_stopping_service_gives_the_row_back(
    client: TestClient,
    writer: str,  # noqa: F811
    root: str,
    fake: FakeEmbedder,  # noqa: F811
    db: psycopg.Connection,  # noqa: F811
) -> None:
    rebuild(client, root, COLL, embedding="fake")
    put(client, writer, "doc")
    svc = client.app.state.service  # type: ignore[attr-defined]
    paces = queue.Paces(svc.config)

    def once(stop: asyncio.Event | None) -> bool:
        assert client.portal is not None
        out: bool = client.portal.call(
            queue.work_once, svc.pool, svc.config, svc.embedders, stop, paces
        )
        return out

    stop = asyncio.Event()
    stop.set()
    assert once(stop)
    assert len(fake.inputs) == 1  # the first batch, stored; the rest is left
    assert vector_count(db) == 1
    cur = db.execute("SELECT queued, lease_until, attempts FROM document_index_state")
    assert cur.fetchone() == (True, None, 0)
    assert once(None)  # claimed at once, not after the lease
    st = state(db, "doc")
    assert (st["state"], st["queued"]) == ("ready", False)
    assert len(fake.inputs) == st["n_chunks"] > 1
    assert paces.of("fake", fake).size == fake.batch_size  # fast answers: full batches


def test_each_batch_renews_the_lease(
    client: TestClient,
    writer: str,  # noqa: F811
    root: str,
    fake: FakeEmbedder,  # noqa: F811
    db: psycopg.Connection,  # noqa: F811
) -> None:
    rebuild(client, root, COLL, embedding="fake")
    put(client, writer, "doc")
    svc = client.app.state.service  # type: ignore[attr-defined]
    left: list[float] = []
    embed = fake.embed

    async def slow(texts: Sequence[str]) -> list[list[float]]:
        async with svc.pool.connection() as conn:
            q = "SELECT extract(epoch FROM lease_until - now())::float FROM document_index_state"
            (seconds,) = await (await conn.execute(q)).fetchone()
            left.append(seconds)
            # as if the call had taken nearly the whole lease
            await conn.execute("UPDATE document_index_state SET lease_until = now() + '5 s'")
        return await embed(texts)

    fake.embed = slow  # type: ignore[method-assign]
    drain(client)
    assert len(left) > 1
    assert min(left) > svc.config.ingest.lease_s - 60
