"""`pg-retrieve embed-check`: do two servers embed alike? (docs/spec.md 14.3)

Embeds the same inputs, prefixes included, through the service's endpoint for an index's
model and through a model server next to this host, and compares the vectors. A server
that serves another revision, pools, truncates or normalises differently, or adds a
prefix of its own, fails.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sys
from dataclasses import asdict, dataclass, field
from typing import Any

from pg_retrieve import chunking
from pg_retrieve.chunking import ChunkerError, Document
from pg_retrieve.client.fill import FillError, Target, target_of
from pg_retrieve.client.http import Client, ClientError
from pg_retrieve.config import EndpointConfig
from pg_retrieve.documents.parse import split_frontmatter
from pg_retrieve.embedding.documents import embed_documents
from pg_retrieve.embedding.errors import EmbeddingError
from pg_retrieve.embedding.inputs import embedding_input
from pg_retrieve.embedding.openai import Endpoint, OpenAIEmbedder

ALL = ("pending", "lexical", "ready", "failed")
REQUEST = 16  # inputs per request to the service, within its default limit of 32
MIN_COSINE = 0.99
CHECK_SAMPLES = 8  # documents sampled when `fill` checks first


@dataclass(frozen=True)
class Sample:
    doc_id: str
    kind: str  # document or query
    text: str


@dataclass
class Result:
    passed: bool
    min_cosine: float
    repository: str
    revision: str
    fingerprint: str
    service_model: str
    worker_model: str
    samples: int
    documents: dict[str, float] = field(default_factory=dict)  # min, mean
    queries: dict[str, float] = field(default_factory=dict)
    worst: list[dict[str, Any]] = field(default_factory=list)
    nearest_agree: float | None = None  # share of queries with the same nearest document

    def lines(self) -> list[str]:
        verdict = "passed" if self.passed else "FAILED"
        out = [
            f"{verdict}: lowest cosine {self._lowest():.6f}, threshold {self.min_cosine}",
            f"model {self.repository}@{self.revision}, fingerprint {self.fingerprint}",
            f"service model {self.service_model}, worker model {self.worker_model}",
        ]
        for kind, stats in (("documents", self.documents), ("queries", self.queries)):
            if stats:
                out.append(f"{kind}: min {stats['min']:.6f}, mean {stats['mean']:.6f}")
        if self.nearest_agree is not None:
            out.append(f"nearest sample document agrees for {self.nearest_agree:.0%} of queries")
        out += [f"  {w['cosine']:.6f} {w['kind']} {w['doc_id']}" for w in self.worst]
        if not self.passed:
            out.append(
                "the servers embed the same input differently: another revision, pooling, "
                "truncation or normalisation, or a prefix one of them adds itself"
            )
        return out

    def _lowest(self) -> float:
        return min(s["min"] for s in (self.documents, self.queries) if s)


class CheckError(Exception):
    """Nothing to compare, or a server could not be used."""


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "embed-check",
        help="compare the service's vectors for an index's model with a local server's",
        description="Embeds the same sample inputs through the service's endpoint for "
        "INDEX's model and through the model server at --embed-url, and compares the "
        "vectors. Settings as for `pg-retrieve fill`.",
    )
    p.add_argument("collection")
    p.add_argument(
        "--embed-url", help="the model server's OpenAI base URL; default PG_RETRIEVE_EMBED_URL"
    )
    p.add_argument("--embed-model", help="the name the model server knows the model by")
    p.add_argument("--samples", type=int, default=16, help="documents to sample (default 16)")
    p.add_argument(
        "--min-cosine",
        type=float,
        default=MIN_COSINE,
        help=f"lowest cosine that passes (default {MIN_COSINE})",
    )
    p.add_argument(
        "--timeout", type=float, default=120.0, help="seconds per model request (default 120)"
    )
    p.add_argument("--json", action="store_true", help="print the result as JSON")
    p.add_argument("--url", help="the service URL; default PG_RETRIEVE_URL")


def run(args: argparse.Namespace, client: Client | None = None) -> int:
    name = "pg-retrieve embed-check"
    if args.samples < 1 or not 0 < args.min_cosine <= 1:
        print(f"{name}: --samples must be 1 or more, --min-cosine in (0, 1]", file=sys.stderr)
        return 2
    embed_url = args.embed_url or os.environ.get("PG_RETRIEVE_EMBED_URL", "")
    if not embed_url:
        print(f"{name}: set PG_RETRIEVE_EMBED_URL (or --embed-url)", file=sys.stderr)
        return 2
    if client is None:
        url = args.url or os.environ.get("PG_RETRIEVE_URL", "")
        token = os.environ.get("PG_RETRIEVE_TOKEN", "")
        if not url or not token:
            print(f"{name}: set PG_RETRIEVE_URL (or --url) and PG_RETRIEVE_TOKEN", file=sys.stderr)
            return 2
        client = Client(url, token)
    cfg = EndpointConfig(base_url=embed_url, timeout_ms=max(1, int(args.timeout * 1000)))
    with client:
        try:
            # before a rebuild for a new chunker the index still has the old version
            target = target_of(client, args.collection, args.embed_model, same_chunker=False)
            result = asyncio.run(_run(client, target, cfg, args.samples, args.min_cosine))
        except FillError as exc:
            print(f"{name}: {exc}", file=sys.stderr)
            return exc.code
        except (CheckError, ClientError) as exc:
            print(f"{name}: {exc}", file=sys.stderr)
            return 1
    if args.json:
        print(json.dumps(asdict(result), indent=2))
    else:
        print("\n".join(result.lines()))
    return 0 if result.passed else 1


async def _run(
    client: Client, target: Target, cfg: EndpointConfig, samples: int, min_cosine: float
) -> Result:
    ep = Endpoint("worker", cfg, os.environ.get("PG_RETRIEVE_EMBED_KEY") or None)
    try:
        return await check(
            client, target, OpenAIEmbedder("worker", target.model, ep), samples, min_cosine
        )
    finally:
        await ep.aclose()


async def check(
    client: Client,
    target: Target,
    embedder: OpenAIEmbedder,
    samples: int = 16,
    min_cosine: float = MIN_COSINE,
) -> Result:
    """Compare the two servers on inputs from `samples` documents of the index. Raises
    `ClientError` from the service (409 `not_callable` when it cannot embed for the
    index) and `CheckError` when there is nothing to compare or the model server fails."""
    picked = await asyncio.to_thread(_inputs, client, target, samples)
    if not picked:
        raise CheckError(f"{target.collection} has no documents to sample")
    texts = [s.text for s in picked]
    size = target.model.batch_size
    try:
        parts = await asyncio.gather(
            *(embed_documents(embedder, texts[i : i + size]) for i in range(0, len(texts), size))
        )
    except EmbeddingError as exc:
        raise CheckError(f"model server: {exc}") from exc
    worker = [e.vector for part in parts for e in part]
    # both servers get the same strings, so a shortened input is sent as shortened
    texts = [e.sent for part in parts for e in part]
    service: list[list[float]] = []
    service_model = ""
    for i in range(0, len(texts), REQUEST):
        got = await asyncio.to_thread(client.embed, target.collection, texts[i : i + REQUEST])
        service += got["vectors"]
        service_model = str(got["model"])
    cos = [_cosine(a, b) for a, b in zip(service, worker, strict=True)]

    def stats(kind: str) -> dict[str, float]:
        vals = [c for c, s in zip(cos, picked, strict=True) if s.kind == kind]
        return {"min": min(vals), "mean": sum(vals) / len(vals)} if vals else {}

    ranked = sorted(zip(cos, picked, strict=True), key=lambda p: p[0])[:3]
    return Result(
        passed=min(cos) >= min_cosine,
        min_cosine=min_cosine,
        repository=target.model.repository,
        revision=target.model.revision,
        fingerprint=target.fingerprint,
        service_model=service_model,
        worker_model=target.model.model,
        samples=len({s.doc_id for s in picked}),
        documents=stats("document"),
        queries=stats("query"),
        worst=[{"cosine": c, "kind": s.kind, "doc_id": s.doc_id} for c, s in ranked],
        nearest_agree=_nearest_agree(picked, service, worker),
    )


def _inputs(client: Client, target: Target, samples: int) -> list[Sample]:
    """A document input (the middle chunk, as 12.8 embeds it) and a query input (the
    query prefix and the title) from documents spread evenly over the index."""
    rows = list(client.index_documents(target.collection, ALL))
    n = len(rows)
    chosen = rows if n <= samples else [rows[k * n // samples] for k in range(samples)]
    out: list[Sample] = []
    for row in chosen:
        doc = client.get_document(target.collection, row["doc_id"])
        text, title = doc["text"], doc["title"]
        try:
            chunks = chunking.get(target.chunker).chunk(
                Document(text, title, split_frontmatter(text).body_start), target.options
            )
        except ChunkerError as exc:
            raise CheckError(f"{row['doc_id']}: {exc}") from exc
        if chunks:
            c = chunks[len(chunks) // 2]
            out.append(
                Sample(
                    row["doc_id"],
                    "document",
                    embedding_input(
                        target.model.document_prefix,
                        title,
                        c.heading_path,
                        c.text,
                        target.context_header,
                    ),
                )
            )
        out.append(Sample(row["doc_id"], "query", target.model.query_prefix + title))
    return out


def _cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b):
        return 0.0
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    return 0.0 if na == 0 or nb == 0 else sum(x * y for x, y in zip(a, b, strict=True)) / (na * nb)


def _nearest_agree(
    picked: list[Sample], a: list[list[float]], b: list[list[float]]
) -> float | None:
    docs = [i for i, s in enumerate(picked) if s.kind == "document"]
    queries = [i for i, s in enumerate(picked) if s.kind == "query"]
    if len(docs) < 2 or not queries:
        return None

    def nearest(vs: list[list[float]], q: int) -> int:
        return max(docs, key=lambda d: _cosine(vs[q], vs[d]))

    same = sum(nearest(a, q) == nearest(b, q) for q in queries)
    return same / len(queries)
