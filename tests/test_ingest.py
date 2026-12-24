from __future__ import annotations

import argparse
import io
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from helpers import Cli, h, make_collection, token_for

from pg_retrieve.client import Client, MarkerError, content_hash, pages_from_markers
from pg_retrieve.client.ingest import IngestError, doc_id_of, ingest, markdown_files, run

# page markers (10.7) ----------------------------------------------------------------------


def test_no_markers() -> None:
    paged = pages_from_markers("# A\r\n\r\ntext\r\n")
    assert paged.text == "# A\n\ntext\n"
    assert paged.pages is None


def test_numbered_with_frontmatter() -> None:
    text = "---\ntitle: x\n---\n\n<!-- page: 1 -->\n\nA\n\n<!-- page: 2 -->\n\nB\n"
    paged = pages_from_markers(text)
    assert paged.text == "---\ntitle: x\n---\n\nA\n\nB\n"
    assert paged.pages == [{"page": 1, "start": 0}, {"page": 2, "start": paged.text.index("B")}]


def test_breaks_count_from_first_page() -> None:
    paged = pages_from_markers("A\n\n<!-- page-break -->\n\nB\n<!-- page-break -->\nC\n", 5)
    assert paged.text == "A\n\nB\nC\n"
    assert paged.pages == [
        {"page": 5, "start": 0},
        {"page": 6, "start": 3},
        {"page": 7, "start": 5},
    ]


def test_empty_pages_and_trailing_marker() -> None:
    paged = pages_from_markers("A\n<!-- page: 3 -->\n<!-- page: 4 -->\nB\n<!-- page: 5 -->\n", 2)
    assert paged.text == "A\nB\n"
    assert paged.pages == [{"page": 2, "start": 0}, {"page": 4, "start": 2}]


def test_text_before_first_marker() -> None:
    paged = pages_from_markers("cover\n<!-- page: 2 -->\nA\n")
    assert paged.pages == [{"page": 1, "start": 0}, {"page": 2, "start": 6}]


@pytest.mark.parametrize(
    ("text", "line", "words"),
    [
        ("A\n<!-- page: 3 -->\nB\n<!-- page: 3 -->\n", 4, "does not follow"),
        ("A\n<!-- page: 1 -->\n", 2, "does not follow"),
        ("<!-- page: 2 -->\nA\n<!-- page-break -->\n", 3, "mixed"),
        ("A\n<!-- page: two -->\n", 2, "unparsable"),
    ],
)
def test_marker_errors(text: str, line: int, words: str) -> None:
    with pytest.raises(MarkerError, match=words) as exc:
        pages_from_markers(text)
    assert exc.value.line == line


def test_marker_in_frontmatter_is_text() -> None:
    text = "---\nnote: |\n  <!-- page: 9 -->\n---\nA\n"
    assert pages_from_markers(text).pages is None


# files and ids ----------------------------------------------------------------------------


def test_files_and_ids(tmp_path: Path) -> None:
    for rel in ["b.md", "a/x.md", "a/y.txt", ".hidden.md", ".git/c.md", "a/.d.md"]:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x")
    found = [p.relative_to(tmp_path).as_posix() for p in markdown_files(tmp_path)]
    assert found == ["b.md", "a/x.md"]
    assert doc_id_of(Path("notes/1991/n-123.md")) == "notes.1991.n-123"


# against the service ----------------------------------------------------------------------

COLL = "local/md"


@pytest.fixture
def config_overrides() -> dict[str, Any]:
    return {"ingest": {"prune_max_fraction": 0.5}}


@pytest.fixture
def writer(client: TestClient, run_cli: Cli, root: str) -> Client:
    make_collection(client, root, COLL)
    run_cli("principal", "create", "ann")
    run_cli("grant", "principal", "ann", COLL, "write")
    return Client("http://testserver", token_for(run_cli, "ann"), http=client)


def write(base: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        (base / rel).parent.mkdir(parents=True, exist_ok=True)
        (base / rel).write_text(text)


pytestmark_db = pytest.mark.db


@pytestmark_db
def test_ingest_runs(client: TestClient, writer: Client, tmp_path: Path) -> None:
    paged = "---\nsource:\n  first_page: 3\n---\n# P\n\nA\n\n<!-- page-break -->\n\nB\n"
    write(
        tmp_path,
        {
            "one.md": "# One\n",
            "sub/two.md": "# Two\n",
            "paged.md": paged,
            "bad.md": "A\n<!-- page: x -->\n",
            "four.md": "---\n- a list\n---\n# Four\n",
        },
    )
    log = io.StringIO()
    report = ingest(writer, COLL, tmp_path, log=log)
    assert (report.uploaded, report.unchanged, report.failed) == (4, 0, 1)
    assert "failed bad.md: line 2" in log.getvalue()
    assert "warning four: " in log.getvalue()  # its frontmatter is not a mapping

    doc = client.get(f"/collections/{COLL}/documents/paged", headers=writer._http.headers)
    body = doc.json()
    assert body["text"] == paged.replace("\n<!-- page-break -->\n", "")
    assert body["pages"] == [{"page": 3, "start": 0}, {"page": 4, "start": body["text"].index("B")}]
    assert body["origin"] == "ingest"
    assert client.get(
        f"/collections/{COLL}/documents/sub.two", headers=writer._http.headers
    ).is_success

    # a failed file blocks the prune
    report = ingest(writer, COLL, tmp_path, prune=True, log=io.StringIO())
    assert (report.uploaded, report.unchanged, report.deleted) == (0, 4, 0)
    assert not report.prune_refused  # nothing to delete

    (tmp_path / "bad.md").unlink()
    (tmp_path / "one.md").unlink()
    write(tmp_path, {"sub/two.md": "# Two, revised\n"})
    log = io.StringIO()
    report = ingest(writer, COLL, tmp_path, prune=True, dry_run=True, log=log)
    assert "would upload sub.two" in log.getvalue()
    assert "would delete one" in log.getvalue()
    report = ingest(writer, COLL, tmp_path, prune=True, log=io.StringIO())
    assert (report.uploaded, report.unchanged, report.deleted, report.failed) == (1, 2, 1, 0)
    assert report.ok
    two = client.get(f"/collections/{COLL}/documents/sub.two", headers=writer._http.headers)
    assert two.json()["version"] == content_hash("# Two, revised\n")


@pytestmark_db
def test_prune_guard_and_exit_codes(
    client: TestClient, writer: Client, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write(tmp_path, {f"d{i}.md": f"# {i}\n" for i in range(4)})
    args = argparse.Namespace(
        collection=COLL, directory=tmp_path, prune=True, force=False, dry_run=False, jobs=3
    )
    assert run(args, writer) == 0
    assert "4 uploaded" in capsys.readouterr().out

    for i in range(3):
        (tmp_path / f"d{i}.md").unlink()
    assert run(args, writer) == 1  # three of four exceeds the limit of 0.5
    assert "prune refused" in capsys.readouterr().out
    args.force = True
    assert run(args, writer) == 0
    assert "3 deleted" in capsys.readouterr().out


@pytestmark_db
def test_denied_and_collisions(
    client: TestClient, run_cli: Cli, root: str, writer: Client, tmp_path: Path
) -> None:
    write(tmp_path, {"a/b.md": "x", "a.b.md": "y"})
    with pytest.raises(IngestError, match="both map"):
        ingest(writer, COLL, tmp_path, log=io.StringIO())

    reader = token_for(run_cli, "bob")
    other = Client("http://testserver", reader, http=client)
    (tmp_path / "a.b.md").unlink()
    args = argparse.Namespace(
        collection=COLL, directory=tmp_path, prune=False, force=False, dry_run=False, jobs=1
    )
    assert run(args, other) == 1  # the collection is invisible to bob: 404 on diff
    assert client.get("/me", headers=h(root)).is_success
