"""The embedding input and the `{title}` placeholder (docs/spec.md 12.8, 14.3)."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any

import pytest

from pg_retrieve.config import EmbeddingModel
from pg_retrieve.embedding.inputs import document_prefix, embedding_input
from pg_retrieve.search.legs import QueryVectors

GEMMA = "title: {title} | text: "


def test_prefix_without_placeholder_is_literal() -> None:
    assert document_prefix("doc: {x} ", "T") == "doc: {x} "


def test_placeholder_is_filled() -> None:
    assert document_prefix(GEMMA, "R_b  at\nLEP ") == "title: R_b at LEP | text: "
    assert document_prefix(GEMMA, None) == "title: none | text: "
    assert document_prefix(GEMMA, " \n") == "title: none | text: "
    assert document_prefix("{title}/{title}: ", "a") == "a/a: "


def test_input_with_fixed_prefix() -> None:
    assert embedding_input("p: ", "T", ["A", "B"], "x", True) == "p: T | A > B\nx"
    assert embedding_input("p: ", "T", [], "x", True) == "p: T\nx"
    assert embedding_input("p: ", "T", ["A"], "x", False) == "p: x"


def test_input_with_placeholder() -> None:
    assert embedding_input(GEMMA, "T", ["A", "B"], "x", True) == "title: T | text: A > B\nx"
    assert embedding_input(GEMMA, "T", [], "x", True) == "title: T | text: x"
    assert embedding_input(GEMMA, "T", ["A"], "x", False) == "title: T | text: x"


def spec(**kw: Any) -> EmbeddingModel:
    base = {
        "model": "m",
        "repository": "r",
        "revision": "1",
        "dimension": 3,
        "max_input_tokens": 2048,
    }
    return EmbeddingModel.model_validate({**base, **kw})


def test_query_prefix_takes_no_placeholder() -> None:
    with pytest.raises(ValueError, match="document_prefix only"):
        spec(query_prefix="q {title}: ")


def test_template_is_in_the_fingerprint() -> None:
    assert (
        spec(document_prefix=GEMMA).fingerprint
        != spec(document_prefix="title: none | text: ").fingerprint
    )


class Recorder:
    fingerprint = "f"
    dimension = 3
    batch_size = 8
    max_input_tokens = 2048
    document_prefix = GEMMA
    query_prefix = "task: search result | query: "
    available = True

    def __init__(self) -> None:
        self.seen: list[str] = []

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        self.seen += texts
        return [[1.0, 0.0, 0.0] for _ in texts]


def test_hyde_passage_has_no_title() -> None:
    rec = Recorder()
    qv = QueryVectors(4)
    asyncio.run(qv.get(rec, "a passage", passage=True))
    asyncio.run(qv.get(rec, "a query"))
    assert rec.seen == [
        "title: none | text: a passage",
        "task: search result | query: a query",
    ]
