# CLAUDE.md — pg-retrieve

Hybrid search service over Markdown documents on PostgreSQL. It replaces qmd for the
DELPHI Knowledge Base (AMALDI) and serves both humans (through the KB UI) and agents
(through MCP).

CERN is the reference deployment, not the only one. Nothing CERN-specific goes into
code: every endpoint, model name, credential and feature flag is configuration. The
service must run anywhere with PostgreSQL 17 plus pgvector and an OpenAI-compatible
model endpoint. CERN-specific facts live in `docs/cern-infrastructure.md`.

This repository is the core only and stays general. Everything else is a separate
package, so that anyone can deploy just the hybrid search:

- **Deployment packages** (separate repositories, planned): `pg-retrieve-delphi`
  (AMALDI, the DELPHI Knowledge Base) and `pg-retrieve-mbi` (the institute information
  system). Each holds the configuration, profiles, lexicons and its own ingestion chain
  for one corpus, and posts through the core's ingest API as an ordinary client. Spec:
  `docs/spec.md` section 8.6. The DELPHI parts now in this repo (`docs/corpus.md`,
  spec appendix A, DELPHI todo items) move there.

- **Core**: the hybrid search service (ingest, indexes, lexical and vector legs, fusion,
  rerank, metadata filters, aliases, read-only MCP). Deployable and complete on its own.
  Spec: `docs/spec.md`. This is the priority.
- **pg-retrieve-mbi** (separate repository, scaffolded 2026-11-28): the institute's
  papers, added by arXiv id and enriched from INSPIRE-HEP on a schedule, where a new
  arXiv version replaces the document and is re-embedded. Own ingestion chain.
- **Source packages** (separate repositories): generic ingestion chains configured by
  deployment packages. `pg-retrieve-web` (planned): websites to Markdown, sitemap and
  conditional requests, sign-in by secret, never around bot protection.
  `pg-retrieve-inspire` (proposed): papers by INSPIRE query or id list. Spec 8.6.1.
- **pg-retrieve-agent** (separate public repository, scaffolded 2026-12-24, spec in its
  own `docs/spec.md`): the general agent loop, using
  the service through MCP and HTTP, with conversation state, context management and a
  rights-aware output guard. Offers the OpenAI Responses API (server-side state and
  tools, typed events) and Chat Completions for compatibility, with a bearer token.
  Passes the caller's token on to the core. Used mainly by pg-retrieve-chat and by the
  evaluation; other users connect their own agents to the core's MCP server.
- **pg-retrieve-chat** (separate repository, planned): the general chat UI on top of
  pg-retrieve-agent: sign-in, conversations, streaming display, citations. Corpus
  specifics of both are configuration from a deployment package. AMALDI is the DELPHI
  deployment: `pg-retrieve-delphi` plus the packages above. Notes:
  `docs/amaldi-agent-design-notes.md`.
- **pg-retrieve-paper** (separate private repository, planned): the publication about
  the system. Not part of the product or the manual. The evaluation stays in its own
  repository.
- **pg-retrieve-wiki** (separate repository, not started): typed links with attributes, document
  elements, embeds, staleness and agent editing tools, for a wiki that quotes its
  sources, with domain plugins such as `pg-retrieve-wiki-hep`. It owns its own schema (`wiki.*`)
  and depends only on the core's public contract (`docs/spec.md` section 8.5); the core
  never imports it. Design notes: `docs/pg-retrieve-wiki-design-notes.md`. Its draft spec,
  `docs/spec-knowledge.md`, is to be carried over to that repository.

## Phases (decided 2026-11-29)

- **v1: retrieval without taxonomy.** The core, `pg-retrieve-web`, `pg-retrieve-agent`
  and `pg-retrieve-chat` (the clean split, built from the start).
  The split also serves the evaluation: it measures answers through the agent's API,
  never through the UI, as it measures retrieval through the core's API. Deployments:
  - MBI: a pure RAG chatbot over the institute's papers and web sources, first deployed
    at CERN for the gateway and local models. Plain metadata and filters only.
  - DELPHI: the documents plus the existing static wiki of delphi-knowledge-base,
    ingested as an ordinary collection (`delphi/wiki`) without wiki features.
- **v2: taxonomy and wiki.** `pg-retrieve-wiki` as a generic package; the DELPHI wiki in a
  new iteration replaces the static one, and MBI gets its taxonomy. Nothing in the core
  anticipates v2 beyond the contract of `docs/spec.md` 8.5.

The core comes first: v1 needs it implemented before anything else can be tested.

## Context

- **Corpus.** 3,277 DELPHI documents (230 MB of Markdown, about 150k chunks of 900
  tokens): internal notes, conference contributions, publications and theses. About 40%
  are scans, and about 200 long documents are not English. They have already been
  converted to Markdown with Docling (plus VLM symbol fixes), with catalog metadata in
  YAML frontmatter and an LLM card per document (topics, detectors, years). Locations
  and formats are in `docs/corpus.md`.
- **Status.** This is a new design, not a port. It takes ideas from qmd, hybrid-rag and
  pg-hybrid-search. See `docs/prior-art.md` for what was verified about qmd.
- **Why.** qmd on lxplus could only run lexical and semantic search. Query expansion and
  reranking had to be switched off. pg-retrieve must provide all four stages with the
  search service itself running without a GPU. Model work goes to an endpoint, or to a
  GPU host at ingest time.
- **Meeting outcomes.** The CERN ML help desk discussion is recorded in
  `docs/cern-ml-helpdesk-discussion-points.md`. Its outcomes section is the reason for
  the pluggable model backends below.
- **Consumers.**
  - The prototype UI: a small JS Markdown viewer with chat. Later `pg-retrieve-chat`
    on top of `pg-retrieve-agent`, a client of the service.
  - Other agents via MCP.
  - The source-code MCP (delphi-pam-mcp) stays a separate service. Do not merge it in.

## Hard constraints

- **Database.** PostgreSQL 17 with pgvector 0.8.2 or newer, the version on the
  reference instance. Filtered vector queries may rely on the iterative HNSW scan
  (`hnsw.iterative_scan`). Use only extensions available on a
  managed service; the reference list is in `docs/cern-infrastructure.md`. ParadeDB is
  ruled out.
- **BM25.** Lexical search sits behind an interface with two backends:
  - `pg_textsearch` (BM25), preferred where installed. It needs
    `shared_preload_libraries` and a restart, so managed services rarely have it.
  - Built-in `tsvector`, the fallback and the default. It ranks with `ts_rank_cd` or
    with BM25 computed in SQL from stored term statistics, switchable per request.
  The backend is chosen by config, with auto-detection from `pg_available_extensions`
  as a convenience. Spec: `docs/spec.md` section 6.
- **Model backends.** Every model stage (embedding, query expansion, rerank) talks to
  OpenAI-compatible endpoints (`/v1/models`, `/embeddings`, `/chat/completions`, plus a
  declared rerank route), chosen by config. At CERN these are the AI gateway, or a model
  served on ml.cern.ch through KServe. Models we run ourselves (a GPU worker at ingest
  time, the cross-encoder, the qmd expansion model) are served by vLLM and configured as
  one more endpoint; `llama-server` is the CPU-only option. There is no in-process model
  backend (decided 2026-12-05, `docs/spec.md` 14.3). Base URL, key, model names and
  embedding dimension all come from config, never from code. Prefer small models for
  expansion and reranking; the gateway is heavily used.
- **Embedding compatibility.** Vectors of one model from the gateway and from a
  self-hosted server must be interchangeable, and the gateway's serving options are
  undocumented. Store a model fingerprint (repository, revision, dimension,
  normalisation, prompt prefixes) with every index, and provide a compatibility check
  that embeds sample texts through both servers and compares them (`pg-retrieve
  embed-check`, run by `fill` first; `docs/spec.md` 14.3). A fingerprint mismatch means
  a rebuild, never mixing.
- **Index.** A collection has exactly one index: a chunker, an embedding model and a
  normaliser over its documents (decided 2026-12-23, replacing several named indexes).
  Changing any of them is a rebuild in place, which redoes only what the change
  invalidates. The evaluation compares settings on a second instance over a restored
  `pg_dump` copy, which is also how a model changes without a gap and how to go back.
  Spec: `docs/spec.md` section 3.
- **Task prompts.** The client adds the per-model query and document prefixes itself
  (for example EmbeddingGemma's `task: search result | query: ...`). They are config per
  model family, not hard-coded. A document prefix may hold `{title}`, filled with the
  document's title (EmbeddingGemma's `title: {title} | text: `).
- **No dedicated reranker on the endpoint.** Reranking is an optional, switchable stage
  with backends: `llm` (yes/no scoring with `top_logprobs` when the endpoint returns
  them, otherwise a parsed numeric score) and `cross-encoder` (Qwen3-Reranker on a
  self-hosted vLLM). Everything must work with it turned off.
- **Access control.** Documents live in named collections, and every right is per
  collection: `read`, `write` or `admin`, granted to principals or groups, with service
  administrators from config. A collection a principal cannot read is invisible, not
  forbidden. Authentication and group membership are plugins: pg-retrieve-issued tokens
  always work, OIDC (CERN SSO, Authentik; several issuers at once) and group sources
  per issuer (token claims, LDAP for CERN e-groups, the Authentik API, static lists) are
  selected by config. Several groups such as different
  experiments share one service. Bulk re-embedding is an admin operation. Spec:
  `docs/spec.md` section 1.
- **Deployment.** A container image with config from env and secrets, and no local
  state: `python:3.14-slim`, published to ghcr.io on release tags (`docs/spec.md` 16).
  The reference target is OpenShift (CERN PaaS). Bulk embedding runs elsewhere (a T4 on
  ml.cern.ch) and posts chunks with vectors through the API; only the service holds
  database credentials. Assume embeddings can be recreated.
- **Licensing.** The corpus includes preprints. Content may only be sent to the
  configured model endpoint, and at CERN that endpoint must be the on-premises gateway
  models only. Never add a second outbound destination. One exception (decided
  2026-12-24): bulk embedding jobs may process any corpus, DELPHI included, on the CLIP
  cluster in Vienna (`deploy/slurm-worker`), with the model running inside the job. The one licence rule in the
  core limits the text of restricted documents by caller (`docs/spec.md` 1.13); quotation
  limits in answers, rights look-up and agent sandboxing are out of scope for this service.

## Retrieval design

1. **Chunking.** Heading-aware, following qmd (about 900 tokens, 15% overlap, break at
   headings, code fences and paragraphs, never inside a code block). Keep a document id,
   heading path, character offsets and page range on every chunk. Page-level provenance
   is mandatory: citations must point to the page in the source PDF. The Markdown has
   no page markers yet; the plan is page markers added upstream at export, with the
   Docling JSON as fallback source (see `docs/corpus.md`). Until then, pages are reported
   as unknown, never guessed. Semantic chunking for long chapters is a later option;
   keep the chunker pluggable.
2. **Lexical leg.** BM25 via `pg_textsearch`, or the tsvector fallback. Both backends
   apply a normaliser plugin to documents and queries, so physics symbol spellings
   (`αs`, `alpha_s`, `e+e-`) map to one token as qmd's `searchnorm` does. Built-ins are
   `none` and `physics`; `physics` is a port of the sibling repo's normaliser with its
   vocabulary in a lexicon: versioned JSON uploaded through the API per collection or
   service-wide, so other domains change data, not code or deployment. An index pins the
   normaliser and the exact lexicon version; a change means a rebuild of
   only the lexical data. Spec: `docs/spec.md` section 2.
3. **Vector leg.** pgvector with an HNSW index, using cosine distance.
4. **Fusion.** Reciprocal Rank Fusion of the two legs, with k configurable (default 60).
   The original query is always sent to both legs in addition to any expanded queries.
5. **Rerank (optional).** Scoring of the fused top-k by the configured rerank backend,
   with a cache and a timeout. On failure, return the fused order.
6. **Query handling.**
   - Human queries: expansion into a lexical and a vector query before search, by one of
     two backends: `prompt` (a small chat model with instructions) or `qmd` (the
     `tobil/qmd-query-expansion-1.7B` model, served by vLLM, emitting typed lines).
     HyDE is a third optional output, off by default until evaluated.
   - Agent queries: the agent supplies separate `lex` and `vec` queries itself, so the
     API must accept them separately and skip expansion.
7. **Filters.** Filter by metadata (topics, detectors, years, document type) before
   ranking. The vector leg uses pgvector's iterative HNSW scan when a filter is active,
   so a selective filter does not starve the result list.

## Interfaces

- **Python library core.** Ingest, search and get_chunk/get_document.
- **HTTP API.** Search with optional lex/vec/filters/rerank flags, plus fetch chunk and
  fetch document, all scoped to the caller's readable collections. Results include
  score components (bm25, vector, rrf, rerank) so they can be debugged. Plus the
  minimal auth endpoints: `/me`, personal tokens, grants. No web page: the general UI is
  `pg-retrieve-chat`, which also manages personal tokens.
- **MCP server.** A thin wrapper over the same core, with the same access checks (token
  from the request over HTTP; stdio is a client of the HTTP service). Supports finding
  and agentic reading: `list_collections`, `search`, `list_documents`, `outline`,
  `get_document` (bounded line, section or page ranges with a `next` selector),
  `get_chunk` (with neighbours), and documents as resources. Read-only in the core. No
  special collection kinds: roles decide. Server instructions tell agents to read
  outlines first, write separate lex and vec queries, and cite with doc id plus lines,
  section or pages. Spec: `docs/spec.md` section 4.
  pg-retrieve-wiki adds the write tools, element and link tools and embed rendering. The core
  provides single-document write and delete with a version check in the library and HTTP
  API (`docs/spec.md` section 8.5), not over MCP.
- **Ingest CLI.** An API client: `pg-retrieve ingest` posts text and the server chunks
  and embeds; `pg-retrieve fill` is the GPU worker, which reads the stored documents,
  chunks with the shared chunker, embeds through a vLLM next to it and posts batches with
  vectors (`docs/spec.md` 10.4). Idempotent and keyed on content hash. Needs `write` on
  the target collection; rebuilding the index for re-embedding needs `admin`.

## Stack (confirmed 2026-11-28)

- Python ≥ 3.12 with `uv`, FastAPI (served by Uvicorn), psycopg 3 (async, with
  `psycopg_pool`), the pgvector Python adapter, the official `mcp` SDK (its built-in
  high-level API, `MCPServer` since mcp 2 where it replaced `FastMCP`, not the separate
  FastMCP 2 package) and Pydantic for schemas.
- OpenTelemetry (API, SDK, OTLP over HTTP) for traces and metrics, with the GenAI
  conventions; ids and numbers only unless content capture is switched on (spec 15).
- OIDC: PyJWT (`PyJWT[crypto]`) for JWT checks; bonsai for the `ldap` group source, only
  in the optional `ldap` extra (confirmed 2026-12-05, `docs/spec.md` 1.12).
- Configuration with Pydantic models and PyYAML (`docs/spec.md` section 14; pydantic-settings
  was tried and dropped, 14.9).
- Self-hosted models run in vLLM (or `llama-server` on CPU) as separate servers, never
  in the service process; no model runtime is a Python dependency.
- SQL migrations as plain numbered `.sql` files, runnable without superuser rights.
- Tests with pytest against a local PostgreSQL 17 + pgvector container. Mock model
  calls in unit tests.

## Development

- `uv` is installed outside the project; `direnv` (`.envrc`) syncs and activates
  `.venv`. Dev tools are the `dev` dependency group: ruff, mypy (strict), pytest,
  pre-commit, commitizen. Settings live in `pyproject.toml`.
- pre-commit runs ruff, mypy, `uv lock` checks and a commitizen `commit-msg` hook, so
  commit messages must be conventional commits (`feat:`, `fix:`, `docs:`, ...). Only
  `feat` and `fix` (and breaking changes) bump the version.
- CI (`.github/workflows/ci.yml`) runs lint, types and tests on every push and builds
  the sdist and wheel as an artifact. Its tests use a pgvector service container.
- Database tests need `PGR_TEST_DSN`; `eval "$(scripts/test-db.sh start)"` starts a
  disposable PostgreSQL 17 + pgvector in podman and prints it (works with lxplus's
  rootless podman). Never point it at DBOD: the shell's `PG*` variables usually do, which
  is why tests ignore them. Without `PGR_TEST_DSN` database tests are skipped.
- Schema: changes are new numbered files; applied files, `0001_core.sql` included, are
  never edited (spec 9.4). `pg-retrieve migrate [--check]`.
- Releases: `scripts/release.sh [--dry-run] [patch|minor|major|<version>]` on a clean,
  pushed `main`. `cz bump` updates every version location (`pyproject.toml`, `uv.lock`
  and the `version_files` list in `[tool.commitizen]`; add new places there), writes
  `CHANGELOG.md`, commits and tags `v<version>`. Pushing the tag triggers
  `.github/workflows/release.yml`, which creates the GitHub release with the built
  packages.

## Working rules

- **Spec first.** Write or update `docs/spec.md` before implementing a component. Ask
  when the spec is ambiguous instead of guessing.
- **Keep it small.** No framework beyond the stack above without asking.
- **Config.** All endpoints, model names, k values and feature flags live in config,
  with sane defaults for local dev. CERN values are defaults in the example env file,
  not in code.
- **Evaluation lives in a separate repo.** It treats pg-retrieve as a black box via
  HTTP/MCP. Do not add benchmark sets or quality metrics here. This repo only provides
  what the eval needs:
  - Per-request switches for each stage (lex-only, vec-only, fused, fused+rerank), so
    the eval can compare them without redeploying.
  - Score components in every result.
  - An `/info` endpoint returning the service version, a config hash and the models in
    use, so every eval run can record exactly what it measured.
  - Stable document and chunk ids across re-ingests.
- **Tests.** Tests here are functional, not quality measurements: a handful of fixture
  documents and queries that check the pipeline returns the right chunks with correct
  provenance.
- **Dependencies.** Do not add one that a managed PostgreSQL or a plain container
  platform cannot support.

## Docs and skills

- `docs/spec.md` — the core spec. Sections 1 (collections and access control),
  2 (lexical normaliser), 3 (the index, backup and restore), 4 (MCP server, read-only), 5 (figures, tables and
  equations in the chunker), 6 (lexical backends, including BM25 in SQL), 7 (metadata,
  profiles and aliases; appendix A is the scientific profile) and 8 (extensions and
  hook points), 9 (documents and chunks), 10 (ingest), 11 (HTTP API), 12
  (chunker), 13 (search pipeline), 14 (configuration), 15 (observability) and 16
  (container image) are written; 9.4 covers the schema and migrations.
- `docs/spec-knowledge.md` — draft spec of the wiki layer (agent writes, elements, typed
  links, embeds, per-reader link status, DELPHI mapping). Moved out of scope on
  2026-11-27: it belongs to the pg-retrieve-wiki repository and is kept here only until carried
  over. Where it says "extension", read pg-retrieve-wiki.
- `docs/cern-infrastructure.md` — verified facts about DBOD, the AI gateway and
  ml.cern.ch, with dates. Update it when re-checked.
- `docs/prior-art.md` — what qmd and its relatives actually do.
- `docs/corpus.md` — where the DELPHI Markdown, metadata and existing qmd indexes live,
  and what they contain.
- `docs/cern-ml-helpdesk-discussion-points.md` — the questions put to the CERN ML help
  desk and the outcomes.
- `docs/ALTERNATIVES.md` — survey of qmd alternatives.
- `docs/amaldi-agent-design-notes.md` — planning notes for the AMALDI chat agent
  (frontend, agent loop, licensing guard, public site), mapped to what lands in the core
  and in `pg-retrieve-delphi`. Not a spec, and mostly outside this repository.
- `docs/pg-retrieve-wiki-design-notes.md` — planning notes for pg-retrieve-wiki, mapped against the draft
  knowledge spec, with open questions. Not a spec.
- `.claude/skills/probe-model-endpoint` — check an OpenAI-compatible endpoint: models,
  embedding dimension, chat latency.
- `.claude/skills/check-postgres-target` — check a PostgreSQL instance: version,
  extensions, limits, and which lexical backend to use.

## Todo

Verified facts go to `docs/cern-infrastructure.md`; decisions go to `docs/spec.md`
(pg-retrieve-wiki decisions go to the pg-retrieve-wiki repository).

- **Small collections crowd the results** (seen 2026-12-31). Fusion takes one list per
  query, leg and collection, on ranks alone (spec 13.6), so the best chunk of a collection
  of 6 documents counts as much as the best of 1,556. In 11 DELPHI searches over all
  collections (limit 10), the 38 documents of `delphi/reviews` and `delphi/other` took 39
  of 110 places, the 1,556 notes 9. The agent searches this way. Proposal: collections with
  the same embedding fingerprint share one vector list, ordered by similarity, and those
  with the same normaliser and lexicon one lexical list, ordered by score; only the rest
  fuses on ranks. `ts_rank_cd` uses no collection statistics, but `bm25` does, so its scores
  need common statistics first. Decide in the spec (13.6), compare in the eval repo.
- **Throttle embedding for the index** (wished for 2026-12-31). Filling an index must not
  block the service, even if it then takes longer: search queries come first. Seen on the
  DELPHI service while 3,277 one-chunk documents were indexed: about 70 calls a minute at
  the gateway, pauses of 5 to 13 s without any answer, searches of 11 to 13 s and one 503
  `search_timeout`, against under 1 s otherwise. The queue workers (spec 10.3,
  `ingest.embed_concurrency`) and the searches share one endpoint and its `max_concurrency`
  (14), without priority. To decide: a limit of calls per time for the queue; workers that
  pause while a query waits or the endpoint answers slowly; chunks of several small
  documents in one call. A smaller `embed_concurrency` is the workaround. Not yet known:
  how much of the delay is other load on the gateway. Spec first (10.3, 14).
- **One index per collection.** Built for v0.4.0 (spec section 3, migration `0002`). Left:
  the backup recipe in the manual, and before a database is upgraded, deleting its extra
  indexes with the old version.
- **`/info`.** The index settings per readable collection (spec 11.6) are not reported yet.
- **Embedding model.** Candidates: `embeddinggemma-300m` on the gateway (multilingual,
  dimension measured, see `docs/cern-infrastructure.md`) and Qwen3-Embedding run by us on
  a T4 at ml.cern.ch.
  `e5-large-v2` is out (English only, 512 tokens). Measure dimensions with the
  `probe-model-endpoint` skill, then compare gateway and self-hosted vectors with the
  compatibility check.
- **Batch embedding.** CERN plans to enable the gateway's LiteLLM batch API; it is not
  usable yet (`docs/cern-infrastructure.md`). When CERN announces it, check whether it accepts `/v1/embeddings` lines for the on-premises embedding
  models, with what limits and turnaround, and whether its vectors match the online
  route. If so, it is an alternative to the T4 worker for bulk loads and re-embedding
  (`docs/spec.md` 1.6, `docs/cern-infrastructure.md`).
- **Reranking.** The reference endpoint returns `top_logprobs` for small chat models, so
  the `llm` backend scores with probabilities; candidates and measurements are in
  `docs/cern-infrastructure.md`. Left: latency for a full top-k under load and ranking
  quality in the eval repo; the self-hosted cross-encoder is the fallback. A decision
  model with probabilities but a non-OpenAI route, also listed there, would need its own
  rerank backend.
- **Query expansion.** Compare the prompt backend on a small gateway model with the qmd
  model served on ml.cern.ch. Evaluate HyDE before enabling it.
- **Chunking.** Evaluate semantic chunking for long chapters against the heading-aware
  default. The eval repo measures this; here only the pluggable interface is needed.
- **Ingest source.** For DELPHI it is the EOS tree described in `docs/corpus.md`
  (Markdown with frontmatter, plus a card JSON per document). Decide how the ingest CLI
  on PaaS reaches it: an EOS mount, a copy, or an upload.
- **Rights state.** Ask the delphi-knowledge-base repository to write a per-document
  `rights` (`cc-by`, `cc0`, `publisher`, `unknown`) into the frontmatter, looked up from
  the INSPIRE record. The service never calls INSPIRE; `pg-retrieve-delphi` passes the
  field through and search returns it with `fields` (`docs/spec.md` 11.3). Check first
  what INSPIRE returns for DELPHI records.
- **Page markers.** The core side is decided (`docs/spec.md` 10.7): a `pages` map, with a
  client-side marker convention. Left: agree the marker (`<!-- page: N -->` or
  `<!-- page-break -->` as the Docling `page_break_placeholder`) with the
  delphi-knowledge-base repository, or implement the Docling JSON fallback in
  `pg-retrieve-delphi` (spec A.3).
- **References** (v2). Ask the delphi-knowledge-base repository to extract reference lists
  (from INSPIRE or the bibliography sections) and resolve them to identifiers, posted
  as payload links for pg-retrieve-wiki (`docs/spec-knowledge.md` section 5, appendix A.3).
- **Telemetry backend.** MONIT takes OTLP metrics and logs (Mimir, OpenSearch, Grafana)
  but no traces (`docs/cern-infrastructure.md`). Request a MONIT tenant by SNOW ticket;
  choose a traces receiver (own Tempo or Jaeger, or Langfuse) or leave traces off. Read
  the MONIT FAQ for rules on personal data.
- **Results and the wiki** (v2). Ask the delphi-knowledge-base repository for a stable
  `variant` on card measurements that share quantity and energy (2,018 of 15,112), and
  to convert wiki pages from copied values to embeds (`![[...]]{.quotes ...}`), checked
  with `/collections/{c}/check` in its CI (`docs/spec-knowledge.md` sections 4, 6,
  appendix A.3). pg-retrieve-wiki; not blocking the core.
