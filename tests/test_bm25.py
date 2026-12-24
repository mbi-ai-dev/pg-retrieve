"""BM25 in SQL and its statistics (docs/spec.md 6.3 to 6.5)."""

from __future__ import annotations

import math
from typing import Any

import pytest
from fastapi.testclient import TestClient
from helpers import Cli, h, token_for
from psycopg import sql
from test_search_legs import COLL, MODEL, corpus, drain, embedders, put, search  # noqa: F401

from pg_retrieve.indexes import stats

pytestmark = pytest.mark.db

INDEX = f"/collections/{COLL}/index"


def base_config(**bm25: Any) -> dict[str, Any]:
    return {
        "models": {"endpoints": {"gw": {"base_url": "http://unused"}}, "embedding": {"bow": MODEL}},
        "index": {
            "defaults": {"embedding": "bow", "normaliser": "physics", "lexicon": "physics@latest"}
        },
        "lexical": {"bm25": {"check_interval_s": 0, **bm25}},
    }


@pytest.fixture
def config_overrides() -> dict[str, Any]:
    return base_config()


def db(client: TestClient, query: str, *args: Any) -> list[tuple[Any, ...]]:
    svc = client.app.state.service  # type: ignore[attr-defined]

    async def run() -> list[tuple[Any, ...]]:
        async with svc.pool.connection() as conn:
            cur = await conn.execute(query, args)
            return list(await cur.fetchall())

    assert client.portal is not None
    return client.portal.call(run)


def due(client: TestClient) -> list[int]:
    svc = client.app.state.service  # type: ignore[attr-defined]
    assert client.portal is not None
    return list(client.portal.call(stats.refresh_due, svc.pool, svc.config))


def df(client: TestClient, lexeme: str) -> int | None:
    rows = db(client, "SELECT df FROM lex_term_stats WHERE lexeme = %s", lexeme)
    return int(rows[0][0]) if rows else None


def bm25(client: TestClient, token: str, query: str, **kw: Any) -> Any:
    r = search(client, token, query=query, mode="lex", lex_ranker="bm25", **kw)
    assert r.status_code == 200, r.text
    return r.json()


def test_fallback_until_refreshed(client: TestClient, corpus: str) -> None:  # noqa: F811
    body = bm25(client, corpus, "lifetime")
    assert body["lex_stats_at"] == {}
    assert body["hits"][0]["scores"]["lex_ranker"] == "ts_rank_cd"
    assert any("not available yet" in n for n in body["notes"])
    assert client.get(INDEX, headers=h(corpus)).json()["lex_stats"] is None

    r = client.post(f"{INDEX}:refresh-stats", headers=h(corpus))
    assert r.status_code == 200, r.text
    got = r.json()["lex_stats"]
    assert got["n_chunks"] == 3
    assert got["avg_len"] > 0
    assert client.get(INDEX, headers=h(corpus)).json()["lex_stats"] == got

    body = bm25(client, corpus, "lifetime")
    assert body["lex_stats_at"] == {COLL: got["refreshed_at"]}
    assert {x["scores"]["lex_ranker"] for x in body["hits"]} == {"bm25"}
    assert not body["notes"]
    assert df(client, "lifetim") == 2


def test_scores_follow_the_formula(client: TestClient, corpus: str) -> None:  # noqa: F811
    client.post(f"{INDEX}:refresh-stats", headers=h(corpus))
    body = bm25(client, corpus, "lifetime")
    assert [x["doc_id"] for x in body["hits"]] in (["b-life", "charm"], ["charm", "b-life"])
    ((n, avg),) = db(client, "SELECT n_chunks, avg_len FROM lex_index_stats")
    idf = math.log1p((n - 2 + 0.5) / (2 + 0.5))
    for hit in body["hits"]:
        ((tf, length),) = db(
            client,
            "SELECT (SELECT array_length(positions, 1) FROM unnest(tsv) WHERE lexeme = 'lifetim'),"
            " lex_len FROM chunks WHERE chunk_id = %s",
            hit["chunk_id"],
        )
        want = idf * tf * 2.2 / (tf + 1.2 * (1 - 0.75 + 0.75 * length / avg))
        assert hit["scores"]["lex"] == pytest.approx(want)


def test_rare_terms_weigh_more(client: TestClient, corpus: str) -> None:  # noqa: F811
    client.post(f"{INDEX}:refresh-stats", headers=h(corpus))
    body = bm25(client, corpus, "lifetime shapes")
    assert body["hits"][0]["doc_id"] == "alphas"  # "shape" is in one chunk, "lifetim" in two
    assert [x["doc_id"] for x in bm25(client, corpus, "lifetime -charm")["hits"]] == ["b-life"]
    assert {x["doc_id"] for x in bm25(client, corpus, "αs")["hits"]} == {"alphas", "b-life"}
    assert bm25(client, corpus, "the of and")["hits"] == []  # stopwords only


@pytest.mark.parametrize("config_overrides", [base_config(max_candidates=1)])
def test_candidate_cap(client: TestClient, corpus: str) -> None:  # noqa: F811
    client.post(f"{INDEX}:refresh-stats", headers=h(corpus))
    # "shape" (df 1) fits the cap and alone selects the candidates; "lifetim" is still scored
    assert [x["doc_id"] for x in bm25(client, corpus, "lifetime shapes")["hits"]] == ["alphas"]
    # not even the rarest term fits: the full query, pre-ordered by ts_rank_cd, capped
    assert len(bm25(client, corpus, "lifetime")["hits"]) == 1


def test_served_chunks_and_due(client: TestClient, corpus: str) -> None:  # noqa: F811
    (index_id,) = (r[0] for r in db(client, "SELECT id FROM indexes"))
    assert due(client) == [index_id]  # served chunks, no statistics
    assert due(client) == []
    assert df(client, "zebra") is None

    put(client, corpus, "charm", "# Charm\n\nA zebra crossing.\n", {"year": 1997})
    svc = client.app.state.service  # type: ignore[attr-defined]

    async def refresh_now() -> None:
        async with svc.pool.connection() as conn:
            assert await stats.refresh(conn, index_id, 60)

    assert client.portal is not None
    client.portal.call(refresh_now)
    assert df(client, "zebra") is None  # the new version is not served until embedded
    assert df(client, "lifetim") == 2
    drain(client)
    client.portal.call(refresh_now)
    assert df(client, "zebra") == 1
    assert df(client, "lifetim") == 1
    assert due(client) == []


@pytest.mark.parametrize("config_overrides", [base_config(refresh_interval_s=0)])
def test_changes_make_an_index_due(client: TestClient, corpus: str) -> None:  # noqa: F811
    (index_id,) = (r[0] for r in db(client, "SELECT id FROM indexes"))
    assert due(client) == [index_id]
    assert due(client) == []
    r = client.delete(f"/collections/{COLL}/documents/charm", headers=h(corpus))
    assert r.status_code == 204
    assert due(client) == [index_id]  # a deletion changes the basis
    ((n,),) = db(client, "SELECT n_chunks FROM lex_index_stats")
    assert n == 2


def test_refresh_needs_write(
    client: TestClient,
    corpus: str,  # noqa: F811
    run_cli: Cli,
) -> None:
    run_cli("principal", "create", "rita")
    run_cli("grant", "principal", "rita", COLL, "read")
    reader = token_for(run_cli, "rita")
    assert client.post(f"{INDEX}:refresh-stats", headers=h(reader)).status_code == 403
    stranger = token_for(run_cli, "sam")
    assert client.post(f"{INDEX}:refresh-stats", headers=h(stranger)).status_code == 404


def test_lexeme_quoting() -> None:
    from pg_retrieve.search.legs import _tsquery

    text = _tsquery(["it's", "a\\b"]).as_string(None)
    assert text == sql.SQL("{}::tsquery").format(sql.Literal("'it''s' | 'a\\\\b'")).as_string(None)
