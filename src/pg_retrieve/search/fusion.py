"""Reciprocal Rank Fusion of the leg lists, and the cut for the next stages (docs/spec.md 13.6).

    rrf(c) = Σ over lists l containing c   W_leg(l) · w_l / (k + rank_l(c))

The answers of several collections to one query are first merged into one list, by score:
the service's one model and the common statistics make them comparable. The lists of
different queries and legs fuse on ranks alone. Ties go to the better best rank in any
list, then to the chunk id, so the order is reproducible.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Literal

from pg_retrieve.search.legs import Hit

Leg = Literal["lex", "vec"]


@dataclass(frozen=True)
class RankedList:
    """One leg's list for one query, over all collections of the request."""

    leg: Leg
    query: str
    weight: float
    hits: Sequence[Hit]


@dataclass(frozen=True)
class ListRank:
    """Where a fused chunk stood in one list (for `explain`)."""

    leg: Leg
    query: str
    rank: int
    score: float


@dataclass
class Fused:
    row_id: int
    chunk_id: str
    document_id: int
    collection: str
    rrf: float = 0.0
    lex: float | None = None  # the best lexical score over the lexical lists
    vector: float | None = None  # the best similarity over the vector lists
    best_rank: int = 0
    ranks: list[ListRank] = field(default_factory=list)
    protected: bool = False


def merge(answers: Iterable[tuple[str, Sequence[Hit]]], k: int) -> list[Hit]:
    """The best `k` of the answers of several collections, `(name, hits)`, ranked together."""
    hits = [replace(h, collection=name) for name, got in answers for h in got]
    hits.sort(key=lambda h: (-h.score, h.chunk_id, h.row_id))
    return [replace(h, rank=i) for i, h in enumerate(hits[:k], 1)]


def fuse(
    lists: Iterable[RankedList],
    k: int,
    top_bonus: float = 0.0,
    leg_weights: Mapping[Leg, float] | None = None,
) -> list[Fused]:
    """All chunks of all lists, in fused order."""
    weights = leg_weights or {}
    out: dict[int, Fused] = {}
    for lst in lists:
        for hit in lst.hits:
            f = out.get(hit.row_id)
            if f is None:
                f = out[hit.row_id] = Fused(
                    hit.row_id, hit.chunk_id, hit.document_id, hit.collection, best_rank=hit.rank
                )
            f.rrf += weights.get(lst.leg, 1.0) * lst.weight / (k + hit.rank)
            f.best_rank = min(f.best_rank, hit.rank)
            if lst.leg == "lex":
                f.lex = hit.score if f.lex is None else max(f.lex, hit.score)
            else:
                f.vector = hit.score if f.vector is None else max(f.vector, hit.score)
            f.ranks.append(ListRank(lst.leg, lst.query, hit.rank, hit.score))
    if top_bonus:
        for f in out.values():
            if f.best_rank == 1:
                f.rrf += top_bonus
            elif f.best_rank <= 3:
                f.rrf += 0.4 * top_bonus
    return sorted(out.values(), key=lambda f: (-f.rrf, f.best_rank, f.chunk_id))


def cut(
    fused: Iterable[Fused], max_per_doc: int, n: int, first: Sequence[Fused] = ()
) -> list[Fused]:
    """`first`, then the next in fused order up to `n` in all, at most `max_per_doc` from
    one document; `first` counts towards that limit."""
    taken: list[Fused] = list(first)[:n]
    per_doc: dict[int, int] = {}
    for f in taken:
        per_doc[f.document_id] = per_doc.get(f.document_id, 0) + 1
    skip = {f.row_id for f in taken}
    for f in fused:
        if len(taken) >= n:
            break
        if f.row_id in skip or per_doc.get(f.document_id, 0) >= max_per_doc:
            continue
        per_doc[f.document_id] = per_doc.get(f.document_id, 0) + 1
        taken.append(f)
    return taken
