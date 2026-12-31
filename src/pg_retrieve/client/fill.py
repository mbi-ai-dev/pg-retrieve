"""`pg-retrieve fill`: the embedding worker (docs/spec.md 1.6, 10.4).

An API client that fills a collection's index with vectors from a model server next to it, usually
vLLM on a GPU host. It reads the stored documents from the service, chunks them with the
shared chunker, embeds the chunks with the index's own model entry, and posts them with
their vectors. It has no model configuration of its own beyond the server's URL.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from dataclasses import dataclass
from typing import Any, TextIO

from pydantic import ValidationError

from pg_retrieve import chunking
from pg_retrieve.chunking import Chunk, ChunkerError, Document
from pg_retrieve.client.http import Client, ClientError
from pg_retrieve.config import EmbeddingModel, EndpointConfig
from pg_retrieve.documents.parse import split_frontmatter
from pg_retrieve.embedding.documents import Embedded, embed_documents
from pg_retrieve.embedding.errors import EmbeddingError
from pg_retrieve.embedding.inputs import embedding_input
from pg_retrieve.embedding.openai import Endpoint, OpenAIEmbedder

TODO = ("pending", "lexical")


@dataclass
class Report:
    filled: int = 0
    failed: int = 0
    truncated: int = 0  # chunks embedded from a shortened input (12.8)

    @property
    def ok(self) -> bool:
        return self.failed == 0


class FillError(Exception):
    """A check that stops the run before any document is filled; `code` is the exit."""

    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Target:
    """What the worker needs of the index (10.4)."""

    collection: str
    chunker: str
    chunker_version: str
    options: dict[str, Any]
    fingerprint: str
    model: EmbeddingModel

    @property
    def context_header(self) -> bool:
        return bool(self.options.get("context_header", False))


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "fill",
        help="fill a collection's index with vectors from a model server next to this host",
        description="The embedding worker: reads the documents of COLLECTION that still lack "
        "vectors from the service, chunks and embeds them through the model server at "
        "--embed-url (usually vLLM), and posts the chunks with their vectors. The service "
        "URL comes from --url or PG_RETRIEVE_URL, the token from PG_RETRIEVE_TOKEN, the "
        "model server's key from PG_RETRIEVE_EMBED_KEY.",
    )
    p.add_argument("collection")
    p.add_argument(
        "--embed-url",
        help="the model server's OpenAI base URL, e.g. "
        "http://localhost:8000/v1; default PG_RETRIEVE_EMBED_URL",
    )
    p.add_argument(
        "--embed-model",
        help="the name the model server knows the model by; default the index's model entry",
    )
    p.add_argument("--jobs", type=int, default=4, help="documents at a time (default 4)")
    p.add_argument(
        "--concurrency", type=int, default=8, help="model requests in flight (default 8)"
    )
    p.add_argument("--batch", type=int, default=256, help="chunks per posted batch (default 256)")
    p.add_argument(
        "--timeout", type=float, default=120.0, help="seconds per model request (default 120)"
    )
    p.add_argument("--limit", type=int, help="fill at most this many documents")
    p.add_argument("--dry-run", action="store_true", help="only list what would be filled")
    p.add_argument(
        "--skip-check", action="store_true", help="do not run the compatibility check first"
    )
    p.add_argument("--url", help="the service URL; default PG_RETRIEVE_URL")


def run(args: argparse.Namespace, client: Client | None = None) -> int:
    """The command; `client` replaces the one built from the settings, for tests."""
    for name in ("jobs", "concurrency", "batch"):
        if getattr(args, name) < 1:
            print(f"pg-retrieve fill: --{name} must be 1 or more", file=sys.stderr)
            return 2
    if args.limit is not None and args.limit < 0:
        print("pg-retrieve fill: --limit must be 0 or more", file=sys.stderr)
        return 2
    embed_url = args.embed_url or os.environ.get("PG_RETRIEVE_EMBED_URL", "")
    if not embed_url and not args.dry_run:
        print("pg-retrieve fill: set PG_RETRIEVE_EMBED_URL (or --embed-url)", file=sys.stderr)
        return 2
    if client is None:
        url = args.url or os.environ.get("PG_RETRIEVE_URL", "")
        token = os.environ.get("PG_RETRIEVE_TOKEN", "")
        if not url or not token:
            print(
                "pg-retrieve fill: set PG_RETRIEVE_URL (or --url) and PG_RETRIEVE_TOKEN",
                file=sys.stderr,
            )
            return 2
        client = Client(url, token)
    endpoint = EndpointConfig(
        base_url=embed_url or "http://unused",
        timeout_ms=max(1, int(args.timeout * 1000)),
        max_concurrency=args.concurrency,
    )
    with client:
        try:
            target = target_of(client, args.collection, args.embed_model)
            report = asyncio.run(
                fill(
                    client,
                    target,
                    endpoint,
                    os.environ.get("PG_RETRIEVE_EMBED_KEY") or None,
                    jobs=args.jobs,
                    batch=args.batch,
                    limit=args.limit,
                    dry_run=args.dry_run,
                    check=not args.skip_check,
                )
            )
        except FillError as exc:
            print(f"pg-retrieve fill: {exc}", file=sys.stderr)
            return exc.code
        except ClientError as exc:
            print(f"pg-retrieve fill: {exc}", file=sys.stderr)
            return 1
    cut = f", {report.truncated} chunks truncated" if report.truncated else ""
    print(f"{report.filled} filled, {report.failed} failed{cut}")
    return 0 if report.ok else 1


def target_of(
    client: Client, collection: str, serving_name: str | None, *, same_chunker: bool = True
) -> Target:
    """The index's chunker and model entry, checked against this client (10.4). Without
    `same_chunker` the index may have another version of the chunker: enough to compare
    two model servers (14.3), not to post chunks."""
    info = client.get_index(collection)
    embedding = info.get("embedding")
    if not embedding:
        raise FillError(f"the index of {collection} is lexical-only: there is nothing to embed")
    entry = embedding.get("entry")
    if not isinstance(entry, dict):
        raise FillError("the service does not return the model entry; upgrade it")
    try:
        model = EmbeddingModel(**{**entry, **({"model": serving_name} if serving_name else {})})
    except ValidationError as exc:
        raise FillError(f"the index's model entry is not understood: {exc}") from exc
    if model.fingerprint != embedding["fingerprint"]:
        raise FillError(
            f"the model entry gives fingerprint {model.fingerprint}, the index has "
            f"{embedding['fingerprint']}: the client and the service differ"
        )
    try:
        version = chunking.chunker_version(info["chunker"], info["chunker_options"])
    except ChunkerError as exc:
        raise FillError(f"{exc}; install the service's pg-retrieve version") from exc
    if same_chunker and version != info["chunker_version"]:
        raise FillError(
            f"this client's chunker gives {version}, the index has {info['chunker_version']}: "
            "install the service's pg-retrieve version"
        )
    return Target(
        collection,
        info["chunker"],
        version,
        dict(info["chunker_options"]),
        str(embedding["fingerprint"]),
        model,
    )


async def fill(
    client: Client,
    target: Target,
    endpoint_cfg: EndpointConfig,
    api_key: str | None,
    *,
    jobs: int = 4,
    batch: int = 256,
    limit: int | None = None,
    dry_run: bool = False,
    check: bool = True,
    log: TextIO | None = None,
    endpoint: Endpoint | None = None,
) -> Report:
    """One run: every `pending` or `lexical` document of the index, `jobs` at a time,
    after the compatibility check of 14.3 unless `check` is false. `endpoint` replaces
    the model server's client, for tests."""
    out = log or sys.stderr
    todo = await asyncio.to_thread(lambda: list(client.index_documents(target.collection, TODO)))
    if limit is not None:
        todo = todo[:limit]
    report = Report()
    if dry_run:
        for row in todo:
            print(f"would fill {row['doc_id']} ({row['state']})", file=out)
        return report

    ep = endpoint or Endpoint("worker", endpoint_cfg, api_key)
    try:
        embedder = OpenAIEmbedder("worker", target.model, ep)
        if todo:
            await embedder.check()
            if embedder.status != "ok":
                raise FillError(f"model server at {endpoint_cfg.base_url}: {embedder.status}", 1)
            if check:
                await _check_first(client, target, embedder, out)
        gate = asyncio.Semaphore(jobs)

        async def one(doc_id: str) -> None:
            async with gate:
                try:
                    state, cut = await fill_document(client, target, embedder, doc_id, batch)
                except (ClientError, EmbeddingError, ChunkerError) as exc:
                    report.failed += 1
                    print(f"failed {doc_id}: {exc}", file=out)
                else:
                    report.filled += 1
                    report.truncated += cut
                    note = f", {cut} truncated" if cut else ""
                    print(f"filled {doc_id} ({state}{note})", file=out)

        await asyncio.gather(*(one(row["doc_id"]) for row in todo))
    finally:
        await ep.aclose()
    return report


async def _check_first(
    client: Client, target: Target, embedder: OpenAIEmbedder, out: TextIO
) -> None:
    """The compatibility check before any work, when the service can call the model."""
    from pg_retrieve.client.check import CHECK_SAMPLES, CheckError
    from pg_retrieve.client.check import check as compare

    try:
        result = await compare(client, target, embedder, CHECK_SAMPLES)
    except ClientError as exc:
        if exc.status == 409 and exc.error == "not_callable":
            print("the service cannot call this index's model: nothing to compare", file=out)
            return
        raise
    except CheckError as exc:
        raise FillError(f"compatibility check: {exc}", 1) from exc
    for line in result.lines():
        print(line, file=out)
    if not result.passed:
        raise FillError("compatibility check failed; --skip-check to fill anyway", 1)


async def fill_document(
    client: Client, target: Target, embedder: OpenAIEmbedder, doc_id: str, batch: int
) -> tuple[str, int]:
    """Chunk, embed and post one document; returns its state in the index afterwards and
    how many chunks were embedded from a shortened input."""
    doc = await asyncio.to_thread(client.get_document, target.collection, doc_id)
    text, title = doc["text"], doc["title"]
    chunks = chunking.get(target.chunker).chunk(
        Document(text, title, split_frontmatter(text).body_start), target.options
    )
    embedded = await embed_chunks(embedder, target, title, chunks)
    state = "pending"
    for i in range(0, max(len(chunks), 1), batch):  # an empty document posts one empty batch
        body = {
            "doc_id": doc_id,
            "version": doc["version"],
            "chunker_version": target.chunker_version,
            "embed_fingerprint": target.fingerprint,
            "n_chunks": len(chunks),
            "chunks": [
                {
                    "seq": c.seq,
                    "char_start": c.char_start,
                    "char_end": c.char_end,
                    "part": c.part,
                    "heading_path": list(c.heading_path),
                    "text": c.text,
                    "vector": e.vector,
                    # only when true: a service before this field refuses it
                    **({"truncated": True} if e.truncated else {}),
                }
                for c, e in zip(chunks[i : i + batch], embedded[i : i + batch], strict=True)
            ],
        }
        got = await asyncio.to_thread(client.post_chunks, target.collection, body)
        state = str(got["state"])
    return state, sum(e.truncated for e in embedded)


async def embed_chunks(
    embedder: OpenAIEmbedder, target: Target, title: str, chunks: list[Chunk]
) -> list[Embedded]:
    """Vectors of the chunks in order, in batches of the model's `batch_size` (12.8)."""
    inputs = [
        embedding_input(
            target.model.document_prefix, title, c.heading_path, c.text, target.context_header
        )
        for c in chunks
    ]
    size = target.model.batch_size
    parts = await asyncio.gather(
        *(embed_documents(embedder, inputs[i : i + size]) for i in range(0, len(inputs), size))
    )
    return [e for part in parts for e in part]
