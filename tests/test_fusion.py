"""Fusion, cut, query plan and snippets, without a database (docs/spec.md 13.3, 13.6, 13.9)."""

from __future__ import annotations

import pytest

from pg_retrieve.access import cut_snippet
from pg_retrieve.config import Config
from pg_retrieve.search.fusion import RankedList, cut, fuse, merge
from pg_retrieve.search.legs import Hit
from pg_retrieve.search.pipeline import SearchError, SearchRequest, plan


def hits(*ids: str, doc: int = 1) -> list[Hit]:
    return [Hit(int(c[1:]), c, doc, 1.0 / n, n) for n, c in enumerate(ids, 1)]


def test_rrf_sums_weighted_reciprocal_ranks() -> None:
    lists = [
        RankedList("lex", "q", 2.0, hits("c1", "c2")),
        RankedList("vec", "q", 1.0, hits("c2", "c3")),
    ]
    out = {f.chunk_id: f for f in fuse(lists, k=60)}
    assert out["c1"].rrf == pytest.approx(2 / 61)
    assert out["c2"].rrf == pytest.approx(2 / 62 + 1 / 61)
    assert out["c3"].rrf == pytest.approx(1 / 62)
    assert [f.chunk_id for f in fuse(lists, k=60)] == ["c2", "c1", "c3"]
    assert (out["c2"].lex, out["c2"].vector) == (0.5, 1.0)
    assert (out["c1"].lex, out["c1"].vector) == (1.0, None)
    assert [(r.leg, r.rank) for r in out["c2"].ranks] == [("lex", 2), ("vec", 1)]


def test_ties_go_to_the_best_rank_then_the_chunk_id() -> None:
    # c5 and c9 tie on rrf and on best rank; c3 and c7 tie on both too
    lists = [
        RankedList("lex", "q", 1.0, hits("c9", "c5")),
        RankedList("vec", "q", 1.0, hits("c5", "c9")),
        RankedList("lex", "r", 1.0, [Hit(7, "c7", 1, 1.0, 1)]),
        RankedList("lex", "s", 1.0, [Hit(3, "c3", 1, 1.0, 1)]),
    ]
    assert [f.chunk_id for f in fuse(lists, k=60)] == ["c5", "c9", "c3", "c7"]


def test_top_bonus() -> None:
    lists = [RankedList("lex", "q", 1.0, hits("c1", "c2", "c3", "c4"))]
    out = {f.chunk_id: f.rrf for f in fuse(lists, k=60, top_bonus=0.05)}
    assert out["c1"] == pytest.approx(1 / 61 + 0.05)
    assert out["c3"] == pytest.approx(1 / 63 + 0.02)
    assert out["c4"] == pytest.approx(1 / 64)


def test_merge_ranks_the_answers_of_collections_together() -> None:
    a = [Hit(1, "c1", 1, 0.9, 1), Hit(2, "c2", 1, 0.5, 2)]
    b = [Hit(3, "c3", 2, 0.7, 1), Hit(4, "c0", 2, 0.5, 2), Hit(5, "c5", 2, 0.1, 3)]
    got = merge([("a", a), ("b", b)], k=4)
    assert [(x.chunk_id, x.collection, x.rank) for x in got] == [
        ("c1", "a", 1), ("c3", "b", 2), ("c0", "b", 3), ("c2", "a", 4),
    ]  # fmt: skip
    (best, *_) = fuse([RankedList("vec", "q", 1.0, got)], k=60)
    assert best.collection == "a"
    assert best.rrf == pytest.approx(1 / 61)


def test_cut_limits_each_document() -> None:
    a = hits("c1", "c2", "c3", doc=1)
    b = [Hit(4, "c4", 2, 0.1, 4), Hit(5, "c5", 2, 0.1, 5)]
    fused = fuse([RankedList("lex", "q", 1.0, a + b)], k=60)
    assert [f.chunk_id for f in cut(fused, max_per_doc=2, n=3)] == ["c1", "c2", "c4"]
    assert [f.chunk_id for f in cut(fused, max_per_doc=1, n=10)] == ["c1", "c4"]


# plan -------------------------------------------------------------------------------------


def q(**kw: object) -> SearchRequest:
    return SearchRequest.model_validate(kw)


def test_plan_weights_modes_and_duplicates() -> None:
    cfg = Config()
    lex, vec = plan(q(query="b lifetime"), cfg)
    assert [(x.text, x.weight) for x in lex] == [("b lifetime", 2.0)]
    assert [(x.text, x.weight) for x in vec] == [("b lifetime", 2.0)]
    lex, vec = plan(q(query="b lifetime", lex=["b lifetime", "tau"], hyde="b lifetime"), cfg)
    assert [(x.text, x.weight) for x in lex] == [("b lifetime", 2.0), ("tau", 1.0)]
    assert [(x.source, x.weight) for x in vec] == [("original", 2.0), ("hyde", 1.0)]
    lex, vec = plan(q(lex=["tau"], vec=["tau lepton"], mode="vec"), cfg)
    assert (lex, [x.text for x in vec]) == ([], ["tau lepton"])
    with pytest.raises(SearchError) as info:
        plan(q(lex=["tau"], mode="vec"), cfg)
    assert (info.value.status, info.value.error) == (422, "nothing_to_search")


def test_request_needs_a_query() -> None:
    with pytest.raises(ValueError, match="at least one of query, lex, vec"):
        q(hyde="a passage")
    with pytest.raises(ValueError, match="at most 4 items"):
        q(lex=["a"] * 5)


# snippets ---------------------------------------------------------------------------------

TEXT = "\n".join(f"line {n} " + "word " * 12 for n in range(1, 11)) + "\nthe target sits here\n"


def test_snippet_centres_on_the_first_match() -> None:
    text, lines = cut_snippet(TEXT, 100, [], ["target"], 60)
    assert "target" in text
    assert len(text) <= 60
    assert lines == [109, 110]  # the match is on the 11th line, the snippet starts before
    assert not text[0].isspace()
    assert not text[-1].isspace()
    assert TEXT.find(text) >= 0  # cut at word boundaries, taken verbatim


def test_snippet_prefers_phrases_and_falls_back_to_the_start() -> None:
    text, lines = cut_snippet("alpha beta gamma\ndelta", 5, ["gamma delta"], ["alpha"], 100)
    assert (text, lines) == ("alpha beta gamma\ndelta", [5, 6])  # short: all of it
    text, lines = cut_snippet(TEXT, 1, ["no such"], ["absent"], 40)
    assert text.startswith("line 1 ")
    assert lines == [1, 1]
