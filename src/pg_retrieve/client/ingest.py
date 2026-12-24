"""`pg-retrieve ingest`: a folder of Markdown into a collection (docs/spec.md 10.7).

An API client like any other: it reads the files, builds the manifest, asks the service
for the difference, puts what changed with `fill: "server"`, and prunes on request.
It reads no sidecars and knows no corpus.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from pg_retrieve.client.hashing import content_hash, normalise_text, payload_hash
from pg_retrieve.client.http import Client, ClientError
from pg_retrieve.client.pages import MarkerError, pages_from_markers
from pg_retrieve.documents.parse import split_frontmatter

DOC_ID = re.compile(r"^[A-Za-z0-9._:-]+$")
SUFFIX = ".md"


@dataclass(frozen=True)
class Doc:
    doc_id: str
    path: Path
    text: str
    pages: list[dict[str, int | None]] | None

    @property
    def manifest(self) -> dict[str, str]:
        return {
            "doc_id": self.doc_id,
            "version": content_hash(self.text),
            "metadata_hash": payload_hash(None, None, self.pages, None),
        }


@dataclass
class Report:
    uploaded: int = 0
    unchanged: int = 0
    deleted: int = 0
    failed: int = 0
    prune_refused: bool = False

    @property
    def ok(self) -> bool:
        return self.failed == 0 and not self.prune_refused


class IngestError(Exception):
    """A problem that stops the run before anything is sent."""


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "ingest",
        help="put a folder of Markdown into a collection",
        description="Puts every *.md file below DIRECTORY into COLLECTION, as an API "
        "client: the relative path without extension, with '/' as '.', is the doc_id. "
        "Only changed files are sent. The URL comes from --url or PG_RETRIEVE_URL, the "
        "token from PG_RETRIEVE_TOKEN.",
    )
    p.add_argument("collection")
    p.add_argument("directory", type=Path)
    p.add_argument("--prune", action="store_true", help="delete documents without a file")
    p.add_argument("--force", action="store_true", help="prune beyond the service's limit")
    p.add_argument("--dry-run", action="store_true", help="only show what would change")
    p.add_argument("--jobs", type=int, default=4, help="concurrent uploads (default 4)")
    p.add_argument("--url", help="the service URL; default PG_RETRIEVE_URL")


def run(args: argparse.Namespace, client: Client | None = None) -> int:
    """The command; `client` replaces the one built from the settings, for tests."""
    if args.jobs < 1:
        print("pg-retrieve ingest: --jobs must be 1 or more", file=sys.stderr)
        return 2
    if client is None:
        url = args.url or os.environ.get("PG_RETRIEVE_URL", "")
        token = os.environ.get("PG_RETRIEVE_TOKEN", "")
        if not url or not token:
            print(
                "pg-retrieve ingest: set PG_RETRIEVE_URL (or --url) and PG_RETRIEVE_TOKEN",
                file=sys.stderr,
            )
            return 2
        client = Client(url, token)
    with client:
        try:
            report = ingest(
                client,
                args.collection,
                args.directory,
                prune=args.prune,
                force=args.force,
                dry_run=args.dry_run,
                jobs=args.jobs,
            )
        except IngestError as exc:
            print(f"pg-retrieve ingest: {exc}", file=sys.stderr)
            return 2
        except ClientError as exc:
            print(f"pg-retrieve ingest: {exc}", file=sys.stderr)
            return 1
    print(
        f"{report.uploaded} uploaded, {report.unchanged} unchanged, "
        f"{report.deleted} deleted, {report.failed} failed"
        + (", prune refused" if report.prune_refused else "")
    )
    return 0 if report.ok else 1


def ingest(
    client: Client,
    collection: str,
    directory: Path,
    *,
    prune: bool = False,
    force: bool = False,
    dry_run: bool = False,
    jobs: int = 4,
    log: TextIO | None = None,
) -> Report:
    """One run of 10.7. Raises `IngestError` before sending anything, `ClientError` when
    the diff fails; a failed file or upload is counted in the report."""
    out = log or sys.stderr
    if not directory.is_dir():
        raise IngestError(f"{directory} is not a directory")
    report = Report()
    docs: list[Doc] = []
    seen: dict[str, Path] = {}
    for path in markdown_files(directory):
        rel = path.relative_to(directory)
        doc_id = doc_id_of(rel)
        if doc_id in seen:
            raise IngestError(f"{seen[doc_id]} and {rel} both map to the doc_id {doc_id}")
        seen[doc_id] = rel
        try:
            docs.append(read(path, doc_id))
        except (OSError, UnicodeDecodeError, MarkerError, ValueError) as exc:
            report.failed += 1
            print(f"failed {rel}: {exc}", file=out)

    diff = client.diff(collection, [d.manifest for d in docs], allow_prune=prune)
    wanted = set(diff["to_upload"])
    report.unchanged = diff["unchanged"]
    todo = [d for d in docs if d.doc_id in wanted]
    to_delete: list[str] = diff.get("to_delete", [])
    if dry_run:
        for d in todo:
            print(f"would upload {d.doc_id}", file=out)
        for doc_id in to_delete:
            print(f"would delete {doc_id}", file=out)
        report.prune_refused = bool(to_delete) and diff["prune_needs_force"] and not force
        return report

    def put(d: Doc) -> tuple[Doc, list[str], ClientError | None]:
        try:
            got = client.put_document(collection, d.doc_id, d.text, pages=d.pages)
        except ClientError as exc:
            return d, [], exc
        return d, got.get("warnings", []), None

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        for d, warnings, err in pool.map(put, todo):
            if err is None:
                report.uploaded += 1
                print(f"uploaded {d.doc_id}", file=out)
                for warning in warnings:
                    print(f"warning {d.doc_id}: {warning}", file=out)
            else:
                report.failed += 1
                print(f"failed {d.doc_id}: {err}", file=out)

    if prune and to_delete:
        if report.failed:
            report.prune_refused = True
            print("not pruning: some files failed", file=out)
        elif diff["prune_needs_force"] and not force:
            report.prune_refused = True
            print(
                f"not pruning: deleting {len(to_delete)} documents exceeds the service's "
                "limit; give --force",
                file=out,
            )
        else:
            try:
                done = client.delete_documents(collection, to_delete, force=force)
            except ClientError as exc:
                report.prune_refused = True
                print(f"not pruned: {exc}", file=out)
            else:
                report.deleted = len(done["deleted"])
                for doc_id in done["deleted"]:
                    print(f"deleted {doc_id}", file=out)
    return report


def markdown_files(directory: Path) -> Iterator[Path]:
    """`*.md` files below `directory` in sorted order, without hidden names and without
    following links to directories."""
    for root, dirs, files in os.walk(directory):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(files):
            if name.endswith(SUFFIX) and not name.startswith("."):
                yield Path(root) / name


def doc_id_of(rel: Path) -> str:
    """The relative path without `.md`, with `/` as `.`; may not match DOC_ID."""
    return ".".join(rel.with_suffix("").parts)


def read(path: Path, doc_id: str) -> Doc:
    if not DOC_ID.match(doc_id):
        raise ValueError(f"doc_id {doc_id!r} has characters outside [A-Za-z0-9._:-]")
    text = normalise_text(path.read_text(encoding="utf-8"))
    paged = pages_from_markers(text, first_page_of(text))
    return Doc(doc_id, path, paged.text, paged.pages)


def first_page_of(text: str) -> int:
    """`source.first_page` from the frontmatter, else 1."""
    source = split_frontmatter(text).frontmatter.get("source")
    value = source.get("first_page", 1) if isinstance(source, dict) else 1
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"source.first_page must be an integer, not {value!r}")
    return value
