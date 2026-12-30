"""A synchronous client of the endpoints ingestion uses (docs/spec.md 10.2, 10.4, 10.5, 10.7)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, Literal
from urllib.parse import quote

import httpx2

TIMEOUT_S = 300.0  # a put with fill "server" chunks and indexes a long document in its call
DELETE_BATCH = 10_000


class ClientError(Exception):
    """A response other than success; `error`, `message` and `detail` come from the body."""

    def __init__(self, status: int, error: str, message: str, detail: dict[str, Any]) -> None:
        super().__init__(f"{status} {error}: {message}{_reasons(detail)}")
        self.status = status
        self.error = error
        self.message = message
        self.detail = detail


def _reasons(detail: dict[str, Any]) -> str:
    """The first problems a 422 lists, so that a log line names the cause (11.1)."""
    found = detail.get("problems") or detail.get("errors")
    if not isinstance(found, list):
        return ""
    texts = [str(x.get("message", x)) if isinstance(x, dict) else str(x) for x in found[:3]]
    return f" ({'; '.join(texts)})" if texts else ""


class Client:
    """The service at `url`, authenticated by `token`. `url` has the deployment's prefix, if
    any, and not the API version, which is added here (11.1).

    `http` replaces the HTTP client, for tests; its base URL and headers are then set here.
    The client is safe to share between threads.
    """

    def __init__(self, url: str, token: str, http: httpx2.Client | None = None) -> None:
        self._own = http is None
        self._http = http or httpx2.Client(timeout=TIMEOUT_S)
        self._http.base_url = httpx2.URL(url.rstrip("/") + "/v1/")
        self._http.headers["authorization"] = f"Bearer {token}"

    def close(self) -> None:
        if self._own:
            self._http.close()

    def __enter__(self) -> Client:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def diff(
        self, collection: str, manifest: list[dict[str, str]], allow_prune: bool = False
    ) -> dict[str, Any]:
        """`to_upload` and `unchanged`, and with `allow_prune` `to_delete` and
        `prune_needs_force`."""
        return self._call(
            "POST",
            f"collections/{_c(collection)}/diff",
            {"manifest": manifest, "allow_prune": allow_prune},
        )

    def put_document(
        self,
        collection: str,
        doc_id: str,
        text: str,
        *,
        metadata: dict[str, Any] | None = None,
        aliases: list[str] | None = None,
        pages: list[dict[str, int | None]] | None = None,
        source: dict[str, Any] | None = None,
        if_version: str | None = None,
        fill: Literal["server", "none"] = "server",
        origin: Literal["api", "ingest"] = "ingest",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"text": text, "fill": fill, "origin": origin}
        for key, value in (
            ("metadata", metadata),
            ("aliases", aliases),
            ("pages", pages),
            ("source", source),
            ("if_version", if_version),
        ):
            if value is not None:
                body[key] = value
        return self._call(
            "PUT", f"collections/{_c(collection)}/documents/{quote(doc_id, safe='')}", body
        )

    def delete_documents(
        self, collection: str, doc_ids: list[str], force: bool = False
    ) -> dict[str, Any]:
        """`deleted` and `missing`, over as many requests as the list needs."""
        out: dict[str, list[str]] = {"deleted": [], "missing": []}
        for i in range(0, len(doc_ids), DELETE_BATCH):
            got = self._call(
                "POST",
                f"collections/{_c(collection)}/documents:delete",
                {"doc_ids": doc_ids[i : i + DELETE_BATCH], "force": force},
            )
            out["deleted"] += got["deleted"]
            out["missing"] += got["missing"]
        return out

    def get_index(self, collection: str) -> dict[str, Any]:
        """The index with its chunker, model entry and counts (3.3, 10.4)."""
        return self._call("GET", f"collections/{_c(collection)}/index")

    def index_documents(
        self, collection: str, states: tuple[str, ...], page: int = 1000
    ) -> Iterator[dict[str, Any]]:
        """`doc_id`, `version`, `state`, `queued`, `n_chunks` of the documents in
        `states`, in `doc_id` order, over as many pages as needed (10.4)."""
        cursor: str | None = None
        while True:
            params: dict[str, Any] = {"state": ",".join(states), "limit": page}
            if cursor:
                params["cursor"] = cursor
            got = self._call(
                "GET",
                f"collections/{_c(collection)}/index/documents",
                params=params,
            )
            yield from got["documents"]
            cursor = got.get("next")
            if not cursor:
                return

    def get_document(self, collection: str, doc_id: str) -> dict[str, Any]:
        """The whole stored document: `text`, `title`, `version` and metadata (10.2)."""
        return self._call("GET", f"collections/{_c(collection)}/documents/{quote(doc_id, safe='')}")

    def post_chunks(self, collection: str, batch: dict[str, Any]) -> dict[str, Any]:
        """One chunk batch of 10.4; returns the document's `state`."""
        return self._call("POST", f"collections/{_c(collection)}/index/chunks", batch)

    def embed(self, collection: str, inputs: list[str]) -> dict[str, Any]:
        """`inputs` embedded as given by the service's endpoint for the index's model:
        `model`, `fingerprint`, `vectors` (14.3)."""
        return self._call("POST", f"collections/{_c(collection)}/index:embed", {"inputs": inputs})

    def _call(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            r = self._http.request(method, path, json=body, params=params)
        except httpx2.HTTPError as exc:
            raise ClientError(0, "unreachable", str(exc) or type(exc).__name__, {}) from exc
        if r.is_success:
            result: dict[str, Any] = r.json()
            return result
        try:
            err = r.json()
        except ValueError:
            err = {}
        if not isinstance(err, dict):
            err = {}
        raise ClientError(
            r.status_code,
            str(err.get("error", "error")),
            str(err.get("message", r.reason_phrase)),
            err.get("detail") or {},
        )


def _c(collection: str) -> str:
    return quote(collection, safe="/")
