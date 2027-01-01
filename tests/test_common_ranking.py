"""One ranking over several collections (docs/spec.md 3.3, 6.4, 13.6)."""

from __future__ import annotations

import logging
from typing import Any

import pytest
from fastapi.testclient import TestClient
from helpers import configure, h, make_collection, rebuild
from test_search_legs import DOCS, MODEL, drain, embedders  # noqa: F401

from pg_retrieve import app as app_mod

pytestmark = pytest.mark.db

ALL, NOTES, PAPERS = "t/all", "t/notes", "t/papers"
OTHER = {**MODEL, "repository": "test/other"}


@pytest.fixture
def config_overrides() -> dict[str, Any]:
    return {
        "models": {
            "endpoints": {"gw": {"base_url": "http://unused"}},
            "embedding": {"bow": MODEL, "other": OTHER},
        },
        "index": {"embedding": "bow", "normaliser": "physics", "lexicon": "physics@1"},
    }


def put(client: TestClient, root: str, collection: str, doc_id: str, text: str) -> None:
    r = client.put(
        f"/collections/{collection}/documents/{doc_id}", json={"text": text}, headers=h(root)
    )
    assert r.status_code == 200, r.text


def refresh(client: TestClient, root: str, *collections: str) -> None:
    for c in collections:
        r = client.post(f"/collections/{c}/index:refresh-stats", headers=h(root))
        assert r.status_code == 200, r.text


@pytest.fixture
def split(client: TestClient, root: str) -> str:
    """The same documents in one collection and divided over two of unequal size."""
    texts = {doc_id: text for doc_id, (text, _) in DOCS.items()}
    texts |= {f"filler{i}": f"# Filler {i}\n\nDetector alignment run {i}.\n" for i in range(4)}
    for c in (ALL, NOTES, PAPERS):
        make_collection(client, root, c)
    for doc_id, text in texts.items():
        put(client, root, ALL, doc_id, text)
        put(client, root, PAPERS if doc_id == "charm" else NOTES, doc_id, text)
    drain(client)
    refresh(client, root, ALL, NOTES, PAPERS)
    return root


def search(client: TestClient, root: str, *collections: str, **body: Any) -> dict[str, Any]:
    r = client.post("/search", json={"collections": list(collections), **body}, headers=h(root))
    assert r.status_code == 200, r.text
    out: dict[str, Any] = r.json()
    return out


@pytest.mark.parametrize("ranker", ["bm25", "ts_rank_cd"])
@pytest.mark.parametrize("mode", ["lex", "vec", "hybrid"])
def test_two_collections_rank_as_one(
    client: TestClient, split: str, mode: str, ranker: str
) -> None:
    for query in ("charm quark lifetime", "lifetime", "αs event shapes", "detector alignment"):
        body = {"query": query, "mode": mode, "lex_ranker": ranker, "explain": True}
        one = search(client, split, ALL, **body)
        two = search(client, split, NOTES, PAPERS, **body)
        assert [x["chunk_id"] for x in two["hits"]] == [x["chunk_id"] for x in one["hits"]], query
        for a, b in zip(one["hits"], two["hits"], strict=True):
            for name in ("lex", "vector", "rrf"):
                assert b["scores"][name] == pytest.approx(a["scores"][name]), (query, name)
            assert a["ranks"] == [
                {**r, "score": pytest.approx(r["score"])} for r in b["ranks"]
            ]  # one list per leg
        assert two["notes"] == []


def test_a_collection_that_does_not_fit_gets_no_place(client: TestClient, split: str) -> None:
    """Its best chunk used to count as much as the best of the collection that fits."""
    body = search(client, split, NOTES, PAPERS, query="detector alignment run", limit=4)
    assert {x["collection"] for x in body["hits"]} == {NOTES}


def test_a_collection_without_statistics_uses_those_of_the_others(
    client: TestClient, split: str
) -> None:
    make_collection(client, split, "t/new")
    put(client, split, "t/new", "tau", "# Tau\n\nThe tau lifetime.\n")
    drain(client)
    q: dict[str, Any] = {"query": "lifetime", "mode": "lex", "lex_ranker": "bm25"}
    body = search(client, split, NOTES, "t/new", **q)
    assert {x["scores"]["lex_ranker"] for x in body["hits"]} == {"bm25"}
    assert "tau" in {x["doc_id"] for x in body["hits"]}
    assert set(body["lex_stats_at"]) == {NOTES}
    assert any("scored with those of the others: t/new" in n for n in body["notes"])
    body = search(client, split, "t/new", **q)  # no others
    assert {x["scores"]["lex_ranker"] for x in body["hits"]} == {"ts_rank_cd"}


def test_an_outdated_index_in_a_search(client: TestClient, split: str) -> None:
    configure(client, normaliser="none", lexicon=None)
    rebuild(client, split, PAPERS)
    drain(client)
    body = search(client, split, NOTES, PAPERS, query="lifetime")
    assert body["legs"] == {"lex": "ok", "vec": "ok"}
    assert {x["collection"] for x in body["hits"]} == {NOTES, PAPERS}
    (note,) = body["notes"]
    assert "roughly comparable" in note
    assert note.endswith(f": {NOTES}")
    # searched with its own normaliser until it is rebuilt
    assert search(client, split, NOTES, query="alpha_s", mode="lex")["hits"]

    configure(client, embedding="other")
    body = search(client, split, NOTES, PAPERS, query="lifetime")
    assert body["legs"]["vec"] == "failed"
    assert set(body["vector_unavailable"]) == {NOTES, PAPERS}
    assert "outdated" in body["vector_unavailable"][NOTES]
    assert body["hits"]


def test_outdated_indexes_are_logged(
    client: TestClient, split: str, caplog: pytest.LogCaptureFixture
) -> None:
    svc = client.app.state.service  # type: ignore[attr-defined]
    assert client.portal is not None
    with caplog.at_level(logging.WARNING, logger=app_mod.log.name):
        client.portal.call(app_mod._check_indexes, svc.pool, svc.config)
        assert caplog.records == []
        configure(client, lexicon="physics@2")  # not uploaded yet
        client.portal.call(app_mod._check_indexes, svc.pool, svc.config)
    settings, outdated = caplog.records
    assert "index.lexicon" in settings.problems[0]  # type: ignore[attr-defined]
    assert outdated.collections == {c: ["lexicon"] for c in (ALL, NOTES, PAPERS)}  # type: ignore[attr-defined]
