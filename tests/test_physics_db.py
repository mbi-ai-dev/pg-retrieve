"""The `physics` normaliser against the database tokeniser (docs/spec.md 2.4, 2.5, 6.3)."""

from __future__ import annotations

from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from helpers import Cli, h, make_collection, rebuild, token_for
from psycopg import sql

from pg_retrieve import normalising

pytestmark = pytest.mark.db

COLL = "delphi/notes"
CASES = normalising.shipped("physics-cases")
# a decoy for some spellings: the symbol must not match its base word (2.4)
DECOYS = {"αs": "α decay", "√s": "the sqrt function", "B0s": "B0 mesons", "σhad": "σ"}


@pytest.fixture
def db(conn: psycopg.Connection, schema: str) -> psycopg.Connection:
    conn.execute(sql.SQL("SET search_path = {}, public").format(sql.Identifier(schema)))
    return conn


def check(client: TestClient, token: str, **body: Any) -> Any:
    return client.post("/lexicons/check", json=body, headers=h(token))


def test_the_shipped_cases_pass_in_the_database(client: TestClient, root: str) -> None:
    r = check(client, root, lexicon="physics@latest", cases=CASES)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["failures"] == []
    assert body["passed"]
    assert body["lexicon"] == "physics@1"
    assert body["normaliser_version"].startswith("physics-1-")


def test_check_reports_failures_and_needs_admin(
    client: TestClient, root: str, run_cli: Cli
) -> None:
    bad = {"same": [["αs", "alpha"]], "has": [["Z0 peak", ["w0"]]], "keep": ["αs"]}
    failures = check(client, root, lexicon="physics@latest", cases=bad).json()["failures"]
    assert len(failures) == 5  # same and has, each in Python and in the database; keep
    lexicon = {**normalising.shipped("physics-lexicon"), "aliases": {"wpm": ["W boson"]}}
    inline = check(client, root, lexicon=lexicon, cases={"same": [["W±", "W boson"]]})
    assert inline.json()["passed"], inline.json()
    assert check(client, root, lexicon={"colours": []}, cases={}).status_code == 422
    assert check(client, root, lexicon="physics@latest", cases={"x": 1}).status_code == 422

    make_collection(client, root, COLL)
    run_cli("principal", "create", "ann")
    run_cli("grant", "principal", "ann", COLL, "write")
    ann = token_for(run_cli, "ann")
    assert check(client, ann, lexicon="physics@latest", cases=CASES).status_code == 403
    run_cli("grant", "principal", "ann", COLL, "admin")
    assert check(client, ann, lexicon="physics@latest", cases=CASES).status_code == 200


def test_an_index_stores_symbols_unstemmed(
    client: TestClient, root: str, db: psycopg.Connection
) -> None:
    make_collection(client, root, COLL)
    got = rebuild(client, root, COLL, normaliser="physics", lexicon="physics@latest")
    assert got["lexicon"] == "physics@1"
    docs: dict[str, str] = {}
    for i, group in enumerate(CASES["same"]):
        docs[f"sym{i}"] = f"# Note\n\nWe measured {group[0]} here.\n"
        docs[f"decoy{i}"] = f"# Note\n\n{DECOYS.get(group[0], 'nothing here')}.\n"
    for doc_id, text in docs.items():
        put = client.put(
            f"/collections/{COLL}/documents/{doc_id}", json={"text": text}, headers=h(root)
        )
        assert put.json()["state"] == "ready"

    def hits(token: str) -> set[str]:
        cur = db.execute(
            "SELECT d.doc_id FROM chunks c"
            " JOIN documents d ON d.id = c.document_id"
            " WHERE c.tsv @@ to_tsquery('simple', %s)",
            (token,),
        )
        return {r[0] for r in cur.fetchall()}

    norm = normalising.build("physics", normalising.shipped("physics-lexicon"))
    for i, group in enumerate(CASES["same"]):
        for spelling in group:
            for token in norm.split(spelling)[1]:
                found = hits(token)
                assert f"sym{i}" in found, (spelling, token)
                assert f"decoy{i}" not in found, (spelling, token)
    # symbol tokens carry weight C, prose D; the stemmer left alphasx alone
    cur = db.execute(
        "SELECT ts_filter(c.tsv, '{c}')::text FROM chunks c"
        " JOIN documents d ON d.id = c.document_id"
        " WHERE d.doc_id = 'sym0'"
    )
    row = cur.fetchone()
    assert row is not None
    assert "'alphasx'" in row[0]
